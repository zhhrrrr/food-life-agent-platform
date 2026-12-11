"""Durable action receipts and cross-process thread leases beside graph checkpoints."""
from __future__ import annotations

import asyncio
import hashlib
import json
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from uuid import uuid4

from fastapi import HTTPException

from app.core.persistence import RuntimeDatabase
from app.trade.actions import ACTION_TOOLS, ActionResult, is_legacy_refund_rejection


_SCHEMA = """
    CREATE TABLE IF NOT EXISTS trade_leases (thread_id TEXT PRIMARY KEY, token TEXT NOT NULL, expires REAL NOT NULL);
    CREATE TABLE IF NOT EXISTS trade_receipts (operation_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT);
    CREATE TABLE IF NOT EXISTS trade_requests (thread_id TEXT NOT NULL, request_id TEXT NOT NULL, fingerprint TEXT NOT NULL, response TEXT NOT NULL, PRIMARY KEY(thread_id, request_id));
"""
_LEASE_DURATION = 45
_LEASE_RENEWAL_INTERVAL = 10
_POSTGRES_TIME = "SELECT EXTRACT(EPOCH FROM clock_timestamp())"
_LEASE_BUSY = "交易工作流正在执行，请稍后重试。"
_LEASE_LOST = "交易工作流锁已失效，请恢复同一工作流。"
_DELETE_EXPIRED_LEASE = "DELETE FROM trade_leases WHERE thread_id=? AND expires<?"
_ACQUIRE_LEASE = "INSERT INTO trade_leases VALUES (?,?,?) ON CONFLICT DO NOTHING"
_READ_LEASE = "SELECT token,expires FROM trade_leases WHERE thread_id=?"
_RELEASE_LEASE = "DELETE FROM trade_leases WHERE thread_id=? AND token=?"
_READ_REQUEST = "SELECT fingerprint,response FROM trade_requests WHERE thread_id=? AND request_id=?"
_RESERVE_REQUEST = "INSERT INTO trade_requests VALUES (?,?,?,?) ON CONFLICT DO NOTHING"
_COMPLETE_REQUEST = "UPDATE trade_requests SET response=? WHERE thread_id=? AND request_id=?"
_RESERVE_OPERATION = "INSERT INTO trade_receipts VALUES (?,?,NULL) ON CONFLICT DO NOTHING"
_READ_OPERATION = "SELECT fingerprint,result FROM trade_receipts WHERE operation_id=?"
_COMPLETE_OPERATION = "UPDATE trade_receipts SET result=? WHERE operation_id=?"


class LeaseBusy(HTTPException):
    def __init__(self, thread_id: str):
        super().__init__(409, _LEASE_BUSY)
        self.thread_id = thread_id


class TradeStorage:
    def __init__(self, path: str, *, database=None, initialize=True):
        self.path = path
        self.database = database or RuntimeDatabase(path)
        if initialize:
            with self.connect() as db:
                db.executescript(_SCHEMA)

    def connect(self):
        return self.database.connect()

    def now(self, db):
        return float(db.execute(_POSTGRES_TIME).fetchone()[0]) if self.database.postgres else time.time()

    @contextmanager
    def lease(self, thread_id: str):
        token = uuid4().hex
        with self.connect() as db:
            now = self.now(db)
            db.execute(_DELETE_EXPIRED_LEASE, (thread_id, now))
            inserted = db.execute(_ACQUIRE_LEASE, (thread_id, token, now + _LEASE_DURATION)).rowcount
        if not inserted:
            raise HTTPException(409, _LEASE_BUSY)
        stopping, lost = threading.Event(), threading.Event()

        def renew():
            while not stopping.wait(_LEASE_RENEWAL_INTERVAL):
                try:
                    with self.connect() as db:
                        updated = db.execute("UPDATE trade_leases SET expires=? WHERE thread_id=? AND token=?", (self.now(db) + _LEASE_DURATION, thread_id, token)).rowcount
                    if not updated:
                        lost.set()
                        return
                except Exception:  # noqa: BLE001 - any renewal failure invalidates the lease
                    lost.set()
                    return

        def ensure_owned():
            with self.connect() as db:
                current = db.execute(_READ_LEASE, (thread_id,)).fetchone()
                now = self.now(db)
            if lost.is_set() or not current or current[0] != token or current[1] <= now:
                raise HTTPException(409, _LEASE_LOST)

        renewal = threading.Thread(target=renew, name="trade-thread-lease", daemon=True)
        renewal.start()
        try:
            yield ensure_owned
        finally:
            stopping.set()
            renewal.join(timeout=1)
            with self.connect() as db:
                db.execute(_RELEASE_LEASE, (thread_id, token))

    @staticmethod
    def fingerprint(value) -> str:
        return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()

    def replay(self, thread_id: str, request_id: str, payload: dict) -> dict | None:
        with self.connect() as db:
            row = db.execute(_READ_REQUEST, (thread_id, request_id)).fetchone()
        return self._request_response(row, payload)

    def _request_response(self, row, payload):
        if not row:
            return None
        if row[0] != self.fingerprint(payload):
            raise HTTPException(409, "同一 request_id 不能用于不同请求。")
        return json.loads(row[1]) if row[1] else None

    def reserve(self, thread_id: str, request_id: str, payload: dict):
        with self.connect() as db:
            db.execute(_RESERVE_REQUEST, (thread_id, request_id, self.fingerprint(payload), ""))

    def remember(self, thread_id: str, request_id: str, payload: dict, response: dict):
        with self.connect() as db:
            db.execute(_COMPLETE_REQUEST, (json.dumps(response, ensure_ascii=False), thread_id, request_id))

    def execute(self, operation_id: str, identity: dict, handler, *, recover: bool = False) -> ActionResult:
        fingerprint = self.fingerprint(identity)
        with self.connect() as db:
            inserted = db.execute(_RESERVE_OPERATION, (operation_id, fingerprint)).rowcount
            row = db.execute(_READ_OPERATION, (operation_id,)).fetchone()
        result = self._operation_response(identity, fingerprint, row, inserted, recover)
        if result is not None:
            return result
        result = handler()
        with self.connect() as db:
            db.execute(_COMPLETE_OPERATION, (result.model_dump_json(), operation_id))
        return result

    @staticmethod
    def _operation_response(identity, fingerprint, row, inserted, recover):
        if row[0] != fingerprint:
            raise HTTPException(409, "交易幂等键与已确认参数不一致。")
        if row[1]:
            result = ActionResult.model_validate_json(row[1])
            legacy_refund = (identity.get("name") == ACTION_TOOLS["refund"]
                             and is_legacy_refund_rejection(result.status, result.message))
            if not recover or (result.status not in {"uncertain", "unauthorized"} and not legacy_refund):
                return result
        elif not inserted and not recover:
            return ActionResult(status="uncertain", message="此前操作可能已提交，请恢复同一工作流核对结果。")

    async def asetup(self):
        async with self.database.aconnect() as db:
            await db.executescript(_SCHEMA)

    async def anow(self, db):
        if self.database.postgres:
            cursor = await db.execute(_POSTGRES_TIME)
            return float((await cursor.fetchone())[0])
        return time.time()

    @asynccontextmanager
    async def alease(self, thread_id: str, *, request_id: str | None = None, payload: dict | None = None):
        token = uuid4().hex
        inserted = False
        try:
            async with self.database.aconnect() as db:
                now = await self.anow(db)
                await db.execute(_DELETE_EXPIRED_LEASE, (thread_id, now))
                cursor = await db.execute(_ACQUIRE_LEASE, (thread_id, token, now + _LEASE_DURATION))
                inserted = bool(cursor.rowcount)
                if inserted and request_id is not None:
                    await db.execute(_RESERVE_REQUEST, (thread_id, request_id, self.fingerprint(payload), ""))
            if not inserted:
                raise LeaseBusy(thread_id)

            lost = asyncio.Event()

            async def ensure_owned():
                async with self.database.aconnect() as db:
                    cursor = await db.execute(_READ_LEASE, (thread_id,))
                    current = await cursor.fetchone()
                    now = await self.anow(db)
                if lost.is_set() or not current or current[0] != token or current[1] <= now:
                    raise HTTPException(409, _LEASE_LOST)

            renewal = asyncio.create_task(self._arenew_lease(thread_id, token, lost), name="trade-thread-lease")
            try:
                yield ensure_owned
            finally:
                renewal.cancel()
                await asyncio.gather(renewal, return_exceptions=True)
        finally:
            if inserted:
                async with self.database.aconnect() as db:
                    await db.execute(_RELEASE_LEASE, (thread_id, token))

    async def _arenew_lease(self, thread_id, token, lost):
        while True:
            await asyncio.sleep(_LEASE_RENEWAL_INTERVAL)
            try:
                async with self.database.aconnect() as db:
                    now = await self.anow(db)
                    cursor = await db.execute(
                        "UPDATE trade_leases SET expires=? WHERE thread_id=? AND token=? AND expires>?",
                        (now + _LEASE_DURATION, thread_id, token, now),
                    )
                    updated = cursor.rowcount
                if updated:
                    continue
            except Exception:  # noqa: BLE001 - any renewal failure invalidates the lease
                pass
            lost.set()
            return

    async def areplay(self, thread_id: str, request_id: str, payload: dict) -> dict | None:
        async with self.database.aconnect() as db:
            cursor = await db.execute(_READ_REQUEST, (thread_id, request_id))
            row = await cursor.fetchone()
        return self._request_response(row, payload)

    async def amatching_request(self, thread_id: str, request_id: str, payload: dict) -> bool:
        async with self.database.aconnect() as db:
            row = await (await db.execute(_READ_REQUEST, (thread_id, request_id))).fetchone()
        self._request_response(row, payload)  # An existing ID cannot be used with a different payload.
        return row is not None

    async def areserve(self, thread_id: str, request_id: str, payload: dict):
        async with self.database.aconnect() as db:
            await db.execute(_RESERVE_REQUEST, (thread_id, request_id, self.fingerprint(payload), ""))

    async def aremember(self, thread_id: str, request_id: str, payload: dict, response: dict, *, db=None):
        parameters = (json.dumps(response, ensure_ascii=False), thread_id, request_id)
        if db is not None:
            await db.execute(_COMPLETE_REQUEST, parameters)
            return
        async with self.database.aconnect() as db:
            await db.execute(_COMPLETE_REQUEST, parameters)

    async def aexecute(self, operation_id: str, identity: dict, handler, *, recover: bool = False) -> ActionResult:
        fingerprint = self.fingerprint(identity)
        async with self.database.aconnect() as db:
            cursor = await db.execute(_RESERVE_OPERATION, (operation_id, fingerprint))
            inserted = cursor.rowcount
            cursor = await db.execute(_READ_OPERATION, (operation_id,))
            row = await cursor.fetchone()
        result = self._operation_response(identity, fingerprint, row, inserted, recover)
        if result is not None:
            return result

        # The committed reservation represents an uncertain action until a
        # receipt is recorded. Cancellation can leave it available for recovery.
        result = await handler()
        async with self.database.aconnect() as db:
            await db.execute(_COMPLETE_OPERATION, (result.model_dump_json(), operation_id))
        return result
