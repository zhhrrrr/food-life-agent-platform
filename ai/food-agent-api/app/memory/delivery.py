"""Durable, token-free delivery. Uses the same SQL and leases as Agent runs."""

import asyncio
import json
import logging
import threading
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from functools import lru_cache

from app.core.config import get_settings
from app.core.metrics import MEMORY_OPERATIONS
from app.core.persistence import RuntimeDatabase
from app.memory.long_term_memory import LongTermMemoryService
from app.memory.session_memory import (
    AgentMemoryClient,
    SessionMemoryService,
    memory_turn_id,
)
from app.trade.storage import TradeStorage

logger = logging.getLogger("food_agent.memory.delivery")


_SCHEMA = """
    CREATE TABLE IF NOT EXISTS memory_jobs (
      job_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, session_id TEXT NOT NULL,
      kind TEXT NOT NULL, payload TEXT NOT NULL, created REAL NOT NULL,
      status TEXT NOT NULL DEFAULT 'PENDING', attempts INTEGER NOT NULL DEFAULT 0,
      next_retry REAL NOT NULL DEFAULT 0);
    CREATE INDEX IF NOT EXISTS idx_memory_jobs_pending ON memory_jobs(status,next_retry,created);
    CREATE INDEX IF NOT EXISTS idx_memory_jobs_user ON memory_jobs(user_id,kind,status,created,job_id);
"""
_ENQUEUE = "INSERT INTO memory_jobs(job_id,user_id,session_id,kind,payload,created) VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING"
_PENDING_JOBS = """
    SELECT job_id,user_id,session_id,kind,payload FROM memory_jobs j
    WHERE status='PENDING' AND next_retry<=? AND NOT EXISTS (
      SELECT 1 FROM memory_jobs old WHERE old.user_id=j.user_id AND old.kind='turn'
      AND j.kind='turn' AND old.status='PENDING'
      AND (old.created<j.created OR (old.created=j.created AND old.job_id<j.job_id)))
    ORDER BY created LIMIT ?
"""
_ENQUEUE_SUMMARY = """INSERT INTO memory_jobs(job_id,user_id,session_id,kind,payload,created)
   VALUES(?,?,?,'summary','{}',?) ON CONFLICT(job_id) DO UPDATE SET
   status='PENDING',next_retry=0,created=excluded.created"""
_COMPLETE_JOB = "UPDATE memory_jobs SET status='DONE',payload='{}' WHERE job_id=?"
_CONTINUE_SUMMARY = "UPDATE memory_jobs SET status='PENDING',next_retry=0 WHERE job_id=?"
_RETRY_JOB = "UPDATE memory_jobs SET attempts=attempts+1,next_retry=?,status=? WHERE job_id=? AND status='PENDING'"


class MemoryDelivery:
    def __init__(self, settings, *, database=None, initialize=True, http_client=None, async_redis_client=None):
        self.settings = settings
        self._owns_database = database is None
        self.database = database or RuntimeDatabase(
            settings.runtime_database_url or settings.orchestration_checkpoint_path
        )
        self.storage = TradeStorage(self.database.location, database=self.database, initialize=initialize)
        self.http_client = http_client
        self.async_redis_client = async_redis_client
        self.stopping = threading.Event()
        self.thread = None
        self.task = None
        if initialize:
            with self.database.connect() as db:
                db.executescript(_SCHEMA)

    async def asetup(self):
        await self.storage.asetup()
        async with self.database.aconnect() as db:
            await db.executescript(_SCHEMA)

    def enqueue(self, user_id, session_id, turn_id, *, db=None, **payload):
        if not user_id or not self.settings.session_memory_enabled:
            return
        args = self._enqueue_args(user_id, session_id, turn_id, payload)
        with self.database.connect() if db is None else nullcontext(db) as connection:
            connection.execute(_ENQUEUE, (*args, self.storage.now(connection)))

    async def aenqueue(self, user_id, session_id, turn_id, *, db=None, **payload):
        if not user_id or not self.settings.session_memory_enabled:
            return
        args = self._enqueue_args(user_id, session_id, turn_id, payload)
        async with self.database.aconnect() if db is None else nullcontext(db) as connection:
            await connection.execute(_ENQUEUE, (*args, await self.storage.anow(connection)))

    @staticmethod
    def _enqueue_args(user_id, session_id, turn_id, payload):
        return (turn_id, str(user_id), session_id, "turn", json.dumps(payload, ensure_ascii=False))

    def enqueue_result(self, user_id, session_id, request_id, message, result, *, db):
        if message.strip():
            turn_id, payload = self._result_job(user_id, session_id, request_id, message, result)
            self.enqueue(user_id, session_id, turn_id, db=db, **payload)

    async def aenqueue_result(self, user_id, session_id, request_id, message, result, *, db):
        if message.strip():
            turn_id, payload = self._result_job(user_id, session_id, request_id, message, result)
            await self.aenqueue(user_id, session_id, turn_id, db=db, **payload)

    @staticmethod
    def _result_job(user_id, session_id, request_id, message, result):
        turn_id = memory_turn_id(user_id, session_id, request_id, message)
        experience = None
        trade = result.get("trade") or {}
        if trade.get("status") == "completed" and (trade.get("result") or {}).get("status") == "success":
            data = (trade.get("result") or {}).get("data") or {}
            now = datetime.now(UTC).replace(tzinfo=None)
            action = {
                "create": "创建订单",
                "pay": "发起支付",
                "cancel": "取消订单",
                "refund": "申请退款",
                "sync_payment": "核对支付结果",
            }.get(trade.get("action"), "执行交易操作")
            content = (
                "历史操作记录：" + action
                + (f"，订单 {data['orderId']}" if data.get("orderId") else "")
                + "。该记录仅代表当时的操作结果。"
            )
            experience = {
                "eventId": memory_turn_id(user_id, session_id, request_id, "experience"),
                "eventType": "trade_completed",
                "content": content,
                "entityType": "order",
                "entityId": str(data.get("orderId") or ""),
                "sourceTurnId": turn_id,
                "occurredAt": now.isoformat(),
                "expiresAt": (now + timedelta(days=180)).isoformat(),
            }
        return turn_id, dict(
            user=message[:4000], assistant=result["response"][:4000], intent=result["intent"], run_id=result["run_id"],
            experience=experience, entity_groups=result.get("entity_groups", []),
            session_constraints=result.get("session_constraints", {}),
        )

    def drain(self, limit=25):
        with self.database.connect() as db:
            jobs = db.execute(_PENDING_JOBS, (self.storage.now(db), limit)).fetchall()
        for job_id, user_id, session_id, kind, raw in jobs:
            try:
                with self.storage.lease("memory-delivery:" + user_id) as owned:
                    with self.database.connect() as db:
                        if (
                            db.execute(
                                "SELECT status FROM memory_jobs WHERE job_id=?",
                                (job_id,),
                            ).fetchone()[0]
                            != "PENDING"
                        ):
                            continue
                    client = AgentMemoryClient(self.settings, user_id=user_id)
                    if kind == "turn":
                        payload = json.loads(raw)
                        experience = payload.pop("experience", None)
                        client.append(session_id, "", turn_id=job_id, **payload)
                        # Refresh after async /runs too, not only the synchronous
                        # chat path; versioned Redis writes reject older snapshots.
                        memory = SessionMemoryService(self.settings, java_client=client)
                        memory._cache_set(client.load(session_id, ""), user_id)
                        LongTermMemoryService(
                            self.settings, java_client=client
                        ).remember_explicit(
                            payload["user"], user_id, "internal", job_id
                        )
                        if experience:
                            client.save_event("", experience)
                    else:
                        memory = SessionMemoryService(self.settings, java_client=client)
                        context = client.load_pending(session_id)
                        previous_seq = context.summary_through_seq
                        if memory.summary_service.should_summarize(context):
                            updated = memory._maybe_summarize(context, "")
                            if updated.summary_through_seq == previous_seq:
                                raise RuntimeError("summary deferred")
                            memory._cache_set(client.load(session_id, ""), user_id)
                    owned()
                    with self.database.connect() as db:
                        db.execute(
                            _COMPLETE_JOB,
                            (job_id,),
                        )
                        if kind == "summary" and len(context.turns) >= 50:
                            db.execute(
                                _CONTINUE_SUMMARY,
                                (job_id,),
                            )
                        if kind == "turn" and self.settings.session_summary_enabled:
                            summary_id = "summary:" + memory_turn_id(
                                user_id, session_id, "summary"
                            )
                            db.execute(
                                _ENQUEUE_SUMMARY,
                                (summary_id, user_id, session_id, self.storage.now(db)),
                            )
                    MEMORY_OPERATIONS.labels(kind, "delivered").inc()
            except Exception as exc:  # noqa: BLE001 - delivery must survive dependency outages
                # 409 is normal lease contention; dependency outages retain the original job.
                with self.database.connect() as db:
                    attempts = db.execute(
                        "SELECT attempts FROM memory_jobs WHERE job_id=?", (job_id,)
                    ).fetchone()[0]
                    permanent = getattr(
                        exc, "response", None
                    ) is not None and exc.response.status_code in {400, 422}
                    db.execute(
                        _RETRY_JOB,
                        (
                        self.storage.now(db) + min(300, 2 ** min(attempts + 1, 8)),
                            "FAILED" if permanent else "PENDING",
                            job_id,
                        ),
                    )
                MEMORY_OPERATIONS.labels(kind, "failed" if permanent else "retry").inc()
                logger.warning(
                    "memory_delivery_deferred kind=%s error=%s",
                    kind,
                    type(exc).__name__,
                )

    async def adrain(self, limit=25):
        async with self.database.aconnect() as db:
            cursor = await db.execute(_PENDING_JOBS, (await self.storage.anow(db), limit))
            jobs = await cursor.fetchall()
        for job_id, user_id, session_id, kind, raw in jobs:
            try:
                async with self.storage.alease("memory-delivery:" + user_id) as owned:
                    async with self.database.aconnect() as db:
                        cursor = await db.execute("SELECT status FROM memory_jobs WHERE job_id=?", (job_id,))
                        if (await cursor.fetchone())[0] != "PENDING":
                            continue
                    repeat = await self._adeliver(job_id, user_id, session_id, kind, raw)
                    await owned()
                    async with self.database.aconnect() as db:
                        await db.execute(_COMPLETE_JOB, (job_id,))
                        if repeat:
                            await db.execute(_CONTINUE_SUMMARY, (job_id,))
                        if kind == "turn" and self.settings.session_summary_enabled:
                            summary_id = "summary:" + memory_turn_id(user_id, session_id, "summary")
                            await db.execute(_ENQUEUE_SUMMARY, (summary_id, user_id, session_id, await self.storage.anow(db)))
                    MEMORY_OPERATIONS.labels(kind, "delivered").inc()
            except Exception as exc:  # noqa: BLE001 - delivery must survive dependency outages
                await self._adefer(job_id, kind, exc)

    async def _adeliver(self, job_id, user_id, session_id, kind, raw):
        client = AgentMemoryClient(self.settings, user_id=user_id, async_client=self.http_client)
        memory = SessionMemoryService(self.settings, java_client=client, async_redis_client=self.async_redis_client)
        if kind == "turn":
            payload = json.loads(raw)
            experience = payload.pop("experience", None)
            await client.aappend(session_id, "", turn_id=job_id, **payload)
            await memory._acache_set(await client.aload(session_id, ""), user_id)
            await LongTermMemoryService(self.settings, java_client=client).aremember_explicit(
                payload["user"], user_id, "internal", job_id,
            )
            if experience:
                await client.asave_event("", experience)
            return False

        context = await client.aload_pending(session_id)
        previous_seq = context.summary_through_seq
        if memory.summary_service.should_summarize(context):
            updated = await memory._amaybe_summarize(context, "")
            if updated.summary_through_seq == previous_seq:
                raise RuntimeError("summary deferred")
            await memory._acache_set(await client.aload(session_id, ""), user_id)
        return len(context.turns) >= 50

    async def _adefer(self, job_id, kind, exc):
        response = getattr(exc, "response", None)
        permanent = response is not None and response.status_code in {400, 422}
        async with self.database.aconnect() as db:
            cursor = await db.execute("SELECT attempts FROM memory_jobs WHERE job_id=?", (job_id,))
            attempts = (await cursor.fetchone())[0]
            retry_at = await self.storage.anow(db) + min(300, 2 ** min(attempts + 1, 8))
            await db.execute(_RETRY_JOB, (retry_at, "FAILED" if permanent else "PENDING", job_id))
        MEMORY_OPERATIONS.labels(kind, "failed" if permanent else "retry").inc()
        logger.warning("memory_delivery_deferred kind=%s error=%s", kind, type(exc).__name__)

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stopping.clear()

        def run():
            while not self.stopping.is_set():
                try:
                    self.drain()
                except Exception as exc:  # noqa: BLE001 - delivery must survive dependency outages
                    logger.warning(
                        "memory_delivery_unavailable error=%s", type(exc).__name__
                    )
                self.stopping.wait(2)

        self.thread = threading.Thread(target=run, name="memory-delivery", daemon=True)
        self.thread.start()

    def close(self):
        self.stopping.set()
        if self.thread:
            self.thread.join(timeout=35)
        self.database.close()

    def astart(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._arun(), name="memory-delivery")

    async def _arun(self):
        while True:
            try:
                await self.adrain()
            except Exception as exc:  # noqa: BLE001 - keep the delivery task alive
                logger.warning("memory_delivery_unavailable error=%s", type(exc).__name__)
            await asyncio.sleep(2)

    async def aclose(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        if self._owns_database:
            await self.database.aclose()


@lru_cache(maxsize=1)
def get_memory_delivery():
    return MemoryDelivery(get_settings())
