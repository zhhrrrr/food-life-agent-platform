"""Durable parent runs, authenticated resume, checkpoint-boundary pause and replayable SSE."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
from functools import lru_cache
from uuid import uuid4

from fastapi import HTTPException
from langgraph.types import Command

from app.core.async_runtime import RunTasks, io_call, method_io, run_async_flow, run_sync_flow
from app.core.config import get_settings
from app.core.langsmith import finish_trace, observation_scope
from app.core.persistence import RuntimeDatabase
from app.graph.food_graph import build_food_graph, execution_view
from app.orchestration.executor import ReadTaskExecutor
from app.orchestration.models import AgentTask
from app.orchestration.planner import DynamicPlanner
from app.orchestration.registry import CAPABILITY_REGISTRY
from app.orchestration.trade_adapter import TradeWorkflowAdapter
from app.trade.actions import is_legacy_refund_rejection
from app.trade.storage import LeaseBusy, TradeStorage
from app.tools.runtime import ToolCapacityExceeded, ToolPool

logger = logging.getLogger("food_agent.orchestration.service")

_RUN_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_runs (
  run_key TEXT PRIMARY KEY, run_id TEXT NOT NULL, user_id TEXT NOT NULL,
  session_id TEXT NOT NULL, input_json TEXT NOT NULL, paused INTEGER NOT NULL DEFAULT 0,
  error TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS agent_run_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run_key TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_agent_run_events ON agent_run_events(run_key,id);
"""
_FIND_RUN = "SELECT run_id,user_id,session_id,input_json,paused,error FROM agent_runs WHERE run_key=?"
_INSERT_RUN = "INSERT INTO agent_runs(run_key,run_id,user_id,session_id,input_json) VALUES (?,?,?,?,?) ON CONFLICT DO NOTHING"
_INSERT_EVENT = "INSERT INTO agent_run_events(run_key,kind,payload) VALUES (?,?,?)"
_FIND_EVENTS = "SELECT id,kind,payload FROM agent_run_events WHERE run_key=? AND id>? ORDER BY id LIMIT 100"
_LOCK_EVENT_ORDER = "SELECT run_key FROM agent_runs WHERE run_key=? FOR UPDATE"


class OrchestrationService:
    def __init__(self, settings, *, planner=None, registry=None, trade_service=None, initialize=True):
        self.settings = settings
        self.database = RuntimeDatabase(settings.runtime_database_url or settings.orchestration_checkpoint_path)
        self.path = self.database.location
        self.storage = TradeStorage(self.path, database=self.database, initialize=initialize)
        from app.memory.delivery import MemoryDelivery
        self.memory_delivery = MemoryDelivery(settings, database=self.database, initialize=initialize)
        self.planner = planner or DynamicPlanner(settings)
        self.registry = registry if registry is not None else CAPABILITY_REGISTRY
        self.adapter = TradeWorkflowAdapter(settings, trade_service)
        self._async_executor = ReadTaskExecutor(registry=self.registry,
                                                max_parallel_tasks=settings.orchestration_max_parallel_tasks)
        self.graph = None
        self.async_graph = None
        self.pool = None
        if initialize:
            with self.db() as db:
                db.executescript(_RUN_SCHEMA)
            self.graph = self._build_graph(self.database.checkpointer())
            self.pool = ToolPool(4, thread_name_prefix="agent-run")
        self.futures = {}
        self.future_requests = {}
        self.future_lock = threading.Lock()
        self.run_tasks = RunTasks()
        self._async_setup_lock = asyncio.Lock()
        self._event_condition = asyncio.Condition()
        self.event_revision = 0

    def _build_graph(self, checkpointer, *, asynchronous=False):
        return build_food_graph(self.settings, checkpointer, planner=self.planner, registry=self.registry,
                                adapter=self.adapter, asynchronous=asynchronous,
                                executor=self._async_executor if asynchronous else None)

    async def astart(self):
        async with self._async_setup_lock:
            if self.async_graph is None:
                await self.storage.asetup()
                await self.memory_delivery.asetup()
                async with self.database.aconnect() as db:
                    await db.executescript(_RUN_SCHEMA)
                self.async_graph = self._build_graph(await self.database.acheckpointer(), asynchronous=True)

    def db(self):
        return self.database.connect()

    def _remember(self, key, request_id, payload, response):
        meta = self._meta(key)
        with self.db() as db:
            if self.database.postgres:
                db.execute(_LOCK_EVENT_ORDER, (key,))
            db.execute("UPDATE trade_requests SET response=? WHERE thread_id=? AND request_id=?",
                       (json.dumps(response, ensure_ascii=False), key, request_id))
            message = self._memory_message(payload)
            self.memory_delivery.enqueue_result(meta[1], meta[2], request_id, message, response, db=db)
            for params in self._terminal_events(key, request_id, response):
                db.execute(_INSERT_EVENT, params)

    @staticmethod
    def _memory_message(payload):
        return payload.get("message", "") or ("确认交易" if payload.get("approved") is True else
            "拒绝交易" if payload.get("approved") is False else "恢复原任务" if payload.get("recover") else "")

    async def a_remember(self, key, request_id, payload, response):
        meta = await self.a_meta(key)
        async with self.database.aconnect() as db:
            if self.database.postgres:
                await db.execute(_LOCK_EVENT_ORDER, (key,))
            await self.storage.aremember(key, request_id, payload, response, db=db)
            await self.memory_delivery.aenqueue_result(meta[1], meta[2], request_id, self._memory_message(payload),
                                                       response, db=db)
            for params in self._terminal_events(key, request_id, response):
                await db.execute(_INSERT_EVENT, params)
        await self._notify_streams()

    @staticmethod
    def _terminal_events(key, request_id, response):
        return (
            (key, "snapshot", json.dumps(response, ensure_ascii=False)),
            (key, "turn_finished", json.dumps({"status": response["execution_status"], "request_id": request_id},
                                              ensure_ascii=False)),
        )

    @staticmethod
    def config(user_id: str, run_id: str, session_id: str = "") -> dict:
        owner = user_id or "anonymous:" + session_id
        return {"configurable": {"thread_id": "agent:" + hashlib.sha256(owner.encode()).hexdigest() + ":" + run_id}, "recursion_limit": 100}

    def _meta(self, key):
        with self.db() as db:
            row = db.execute(_FIND_RUN, (key,)).fetchone()
        return self._require_run(row)

    async def a_meta(self, key):
        async with self.database.aconnect() as db:
            row = await (await db.execute(_FIND_RUN, (key,))).fetchone()
        return self._require_run(row)

    @staticmethod
    def _require_run(row):
        if not row:
            raise HTTPException(404, "协作运行不存在。")
        return row

    def ensure(self, *, user_id, session_id, request_id, message="", session_history=None, run_id=None, **unused):
        if run_id is None:
            run_id = hashlib.sha256(f"{user_id}:{session_id}:{request_id}".encode()).hexdigest()[:32]
            initial = {"message": message, "session_history": [t.model_dump() if hasattr(t, "model_dump") else t for t in session_history or []]}
            key = self.config(user_id, run_id, session_id)["configurable"]["thread_id"]
            with self.db() as db:
                db.execute(_INSERT_RUN, (key, run_id, user_id, session_id, json.dumps(initial, ensure_ascii=False)))
        key = self.config(user_id, run_id, session_id)["configurable"]["thread_id"]
        meta = self._meta(key)
        if meta[2] != session_id:
            raise HTTPException(409, "协作运行与会话不匹配。")
        return run_id, key

    async def aensure(self, *, user_id, session_id, request_id, message="", session_history=None, run_id=None, **unused):
        await self.astart()
        if run_id is None:
            run_id = hashlib.sha256(f"{user_id}:{session_id}:{request_id}".encode()).hexdigest()[:32]
            initial = {"message": message, "session_history": [t.model_dump() if hasattr(t, "model_dump") else t
                                                               for t in session_history or []]}
            key = self.config(user_id, run_id, session_id)["configurable"]["thread_id"]
            async with self.database.aconnect() as db:
                await db.execute(_INSERT_RUN, (key, run_id, user_id, session_id, json.dumps(initial, ensure_ascii=False)))
        key = self.config(user_id, run_id, session_id)["configurable"]["thread_id"]
        if (await self.a_meta(key))[2] != session_id:
            raise HTTPException(409, "协作运行与会话不匹配。")
        return run_id, key

    def emit(self, key, kind, payload):
        with self.db() as db:
            if self.database.postgres:
                db.execute(_LOCK_EVENT_ORDER, (key,))
            db.execute(_INSERT_EVENT, (key, kind, json.dumps(payload, ensure_ascii=False)))

    async def aemit(self, key, kind, payload):
        async with self.database.aconnect() as db:
            if self.database.postgres:
                # Allocate sequence IDs in commit order for this run so SSE never skips a late commit.
                await db.execute(_LOCK_EVENT_ORDER, (key,))
            await db.execute(_INSERT_EVENT, (key, kind, json.dumps(payload, ensure_ascii=False)))
        await self._notify_streams()

    async def _notify_streams(self):
        async with self._event_condition:
            self.event_revision += 1
            self._event_condition.notify_all()

    async def _aensure_replayed_terminal(self, key, request_id, response):
        request_column = "payload::jsonb ->> 'request_id'" if self.database.postgres else "json_extract(payload, '$.request_id')"
        async with self.database.aconnect() as db:
            if self.database.postgres:
                await db.execute(_LOCK_EVENT_ORDER, (key,))
            cursor = await db.execute(
                "SELECT id FROM agent_run_events WHERE run_key=? AND kind='turn_finished' AND "
                + request_column + " = ? LIMIT 1", (key, request_id),
            )
            if await cursor.fetchone() is not None:
                return
            for params in self._terminal_events(key, request_id, {**response, "request_id": request_id}):
                await db.execute(_INSERT_EVENT, params)
        await self._notify_streams()

    def events(self, user_id, run_id, after=0):
        key = self.config(user_id, run_id)["configurable"]["thread_id"]
        self._meta(key)
        with self.db() as db:
            rows = db.execute(_FIND_EVENTS, (key, after)).fetchall()
        return [{"id": row[0], "event": row[1], "data": json.loads(row[2])} for row in rows]

    async def aevents(self, user_id, run_id, after=0):
        key = self.config(user_id, run_id)["configurable"]["thread_id"]
        await self.a_meta(key)
        async with self.database.aconnect() as db:
            rows = await (await db.execute(_FIND_EVENTS, (key, after))).fetchall()
        return [{"id": row[0], "event": row[1], "data": json.loads(row[2])} for row in rows]

    async def await_events(self, revision, timeout=0.2):
        async with self._event_condition:
            try:
                async with asyncio.timeout(timeout):
                    await self._event_condition.wait_for(lambda: self.event_revision != revision)
            except TimeoutError:
                pass  # Changes committed by another ASGI process have no in-process notification.

    def _legacy_refund(self, state: dict, user_id: str):
        # Older versions completed the parent DAG for either of two transient Java refund responses.
        for task in state.get("plan", {}).get("tasks", []):
            previous = state.get("results", {}).get(task["id"], {})
            child = previous.get("payload", {}).get("trade") or {}
            result = child.get("result", {})
            if (task["capability"] != "trade.workflow" or previous.get("status") != "failed"
                    or child.get("action") != "refund"
                    or not is_legacy_refund_rejection(result.get("status"), result.get("message"))):
                continue
            child_id = self.adapter.thread_id(user_id, state["run_id"], task["id"])
            if child.get("thread_id") != child_id:
                continue
            try:
                current = yield method_io(self.adapter.service, "view", user_id, child_id)
            except HTTPException as exc:
                if exc.status_code != 404:
                    raise
                continue
            if current["action"] != "refund" or current["session_id"] != state["session_id"]:
                continue
            current_result = current["result"]
            if current["status"] == "failed" and is_legacy_refund_rejection(current_result.get("status"), current_result.get("message")):
                continue
            return AgentTask.model_validate(task), current
        return None

    def _recover_legacy_refund(self, graph, legacy: tuple[AgentTask, dict], state: dict, config: dict, ctx: dict):
        task, current = legacy
        yield self._context_io(ctx, "lease_check")
        child = yield method_io(self.adapter, "resume", current, user_id=state["user_id"], authorization=ctx["authorization"],
                                session_id=state["session_id"], request_id=ctx["request_id"], reply={"recover": True})
        task_result = self.adapter.result(task, child)
        yield self._context_io(ctx, "emit", "trade_state", {"task_id": task.id, "status": child["status"]})
        if task_result.status == "waiting_external":
            return state
        # Preserve every other task, including skipped dependents. The graph stays at its completed checkpoint.
        yield self._context_io(ctx, "lease_check")
        results = dict(state["results"])
        results.pop(task.id)
        results[task.id] = task_result.model_dump()
        updated = {**state, "results": results, "last_request_id": ctx["request_id"]}
        yield method_io(graph, "update_state", config, {"results": results, "last_request_id": ctx["request_id"],
                                                        "output": execution_view(updated)}, as_node="compose_response")
        return updated

    def view(self, user_id, run_id, session_id=""):
        return run_sync_flow(self._view(self.graph, user_id, run_id, session_id))

    async def aview(self, user_id, run_id, session_id=""):
        await self.astart()
        return await run_async_flow(self._view(self.async_graph, user_id, run_id, session_id))

    def _view(self, graph, user_id, run_id, session_id):
        config = self.config(user_id, run_id, session_id)
        key = config["configurable"]["thread_id"]
        meta = yield method_io(self, "_meta", key)
        snapshot = yield method_io(graph, "get_state", config)
        state = snapshot.values
        pending = next((i.value for task in snapshot.tasks for i in task.interrupts), None)
        legacy = (yield from self._legacy_refund(state, user_id)) if not snapshot.next else None
        if legacy:
            task, child = legacy
            # The child may already have finished if the parent paused between writing the two checkpoints.
            if child["status"] not in {"uncertain", "unauthorized", "running"}:
                child = {**child, "status": "uncertain", "response": "请恢复原运行，同步已核对的退款结果。"}
            task_result = self.adapter.result(task, child).model_dump()
            state = {**state, "results": {**state["results"], task.id: task_result}}
            pending = {"type": "trade", "task_id": task.id, "trade": child, "message": child["response"]}
        result = execution_view(state) if state.get("plan") else {
            "run_id": run_id, "plan_revision": 1, "workflow": "persistent_dag", "execution_status": "running",
            "intent": "general", "agent": "general", "agents": [], "response": "正在分析和执行请求。", "references": [], "task_results": [], "rag_mode": ""}
        result.update(session_id=meta[2], router_source=state.get("plan", {}).get("source", "pending"),
                      router_confidence=state.get("plan", {}).get("confidence", 0.0),
                      router_reason=state.get("plan", {}).get("reason", ""), memory_status="checkpoint")
        if pending and not legacy and pending.get("type") == "trade" and pending.get("trade"):
            try:
                current_trade = yield method_io(self.adapter.service, "view", user_id, pending["trade"]["thread_id"])
                pending = {**pending, "trade": current_trade, "message": current_trade["response"]}
            except HTTPException:
                pass
        result["interrupt"] = pending
        if pending:
            result["response"] = pending["message"] if pending["type"] == "reference" else (result["response"] + "\n\n" + pending["message"]).strip()
            result["execution_status"] = "waiting_external" if pending.get("trade", {}).get("status") in {"awaiting_result", "uncertain", "unauthorized", "running"} else "waiting_input"
        elif snapshot.next:
            result["execution_status"] = "running"
        if meta[4]:
            result["execution_status"] = "paused" if pending else "pausing"
        if meta[5]:
            result["execution_status"] = "interrupted"
            result["response"] = "运行暂未完成，请恢复同一运行核对结果。"
        trades = [item["payload"]["trade"] for item in state.get("results", {}).values() if item.get("payload", {}).get("trade")]
        result["purchase_options"] = [option for item in state.get("results", {}).values() for option in item.get("artifact", {}).get("purchase_options", [])]
        result["trade"] = pending.get("trade") if pending and pending.get("trade") else trades[-1] if trades else None
        result["task_statuses"] = [{"task_id": item["task_id"], "agent": item["agent"], "status": item["status"], "attempts": item["attempts"]} for item in result.get("task_results", [])]
        return result

    @staticmethod
    def _context_io(ctx, name, *args):
        callback = ctx[name]
        return io_call(callback, callback if ctx["async_execution"] else None, *args)

    def _set_run_error(self, key, error):
        with self.db() as db:
            db.execute("UPDATE agent_runs SET error=? WHERE run_key=?", (error, key))

    async def a_set_run_error(self, key, error):
        async with self.database.aconnect() as db:
            await db.execute("UPDATE agent_runs SET error=? WHERE run_key=?", (error, key))

    def _set_paused(self, key, paused):
        with self.db() as db:
            db.execute("UPDATE agent_runs SET paused=? WHERE run_key=?", (int(paused), key))

    async def a_set_paused(self, key, paused):
        async with self.database.aconnect() as db:
            await db.execute("UPDATE agent_runs SET paused=? WHERE run_key=?", (int(paused), key))

    async def _apaused(self, key):
        return bool((await self.a_meta(key))[4])

    @staticmethod
    def _prepare_turn(*, user_id, authorization, session_id, request_id=None, message="",
                      session_history=None, run_id=None, task_id=None, approved=None, confirmation_id=None, recover=False):
        request_id = request_id or uuid4().hex
        args = {"user_id": user_id, "session_id": session_id, "request_id": request_id,
                "message": message, "session_history": session_history, "run_id": run_id}
        payload = {"message": message, "session_id": session_id, "task_id": task_id, "approved": approved,
                   "confirmation_id": confirmation_id, "recover": recover}
        return args, payload, authorization

    def turn(self, **kwargs):
        args, payload, authorization = self._prepare_turn(**kwargs)
        run_id, key = self.ensure(**args)
        with self.storage.lease(key) as lease_check:
            return run_sync_flow(self._turn_flow(self.graph, lease_check, run_id, key, args,
                                                 payload, authorization, asynchronous=False))

    async def aturn(self, *, on_admitted=None, **kwargs):
        args, payload, authorization = self._prepare_turn(**kwargs)
        run_id, key = await self.aensure(**args)
        async with self.storage.alease(key, request_id=args["request_id"], payload=payload) as lease_check:
            return await run_async_flow(self._turn_flow(self.async_graph, lease_check, run_id, key, args,
                                                       payload, authorization, asynchronous=True, on_admitted=on_admitted))

    def _turn_flow(self, graph, lease_check, run_id, key, args, payload, authorization, *,
                   asynchronous, on_admitted=None):
        user_id, session_id, request_id = args["user_id"], args["session_id"], args["request_id"]
        message, task_id, approved = payload["message"], payload["task_id"], payload["approved"]
        confirmation_id, recover = payload["confirmation_id"], payload["recover"]
        config = self.config(user_id, run_id, session_id)

        def settled():
            response = yield from self._view(graph, user_id, run_id, session_id)
            response["request_id"] = request_id
            yield method_io(self, "_remember", key, request_id, payload, response)
            return response

        replay = yield method_io(self.storage, "replay", key, request_id, payload)
        if on_admitted is not None:
            on_admitted()
        if replay:
            if asynchronous:
                yield io_call(None, self._aensure_replayed_terminal, key, request_id, replay)
            return replay
        if not asynchronous:
            yield method_io(self.storage, "reserve", key, request_id, payload)
        snapshot = yield method_io(graph, "get_state", config)
        meta = yield method_io(self, "_meta", key)
        pending = next((i.value for task in snapshot.tasks for i in task.interrupts), None)
        emitter = self.aemit if asynchronous else self.emit
        ctx = {"authorization": authorization, "request_id": request_id, "lease_check": lease_check,
               "async_execution": asynchronous,
               "paused": lambda: self._apaused(key) if asynchronous else bool(self._meta(key)[4]),
               "emit": lambda kind, data: emitter(key, kind, {**data, "request_id": request_id})}
        yield method_io(self, "_set_run_error", key, "")
        if recover:
            yield method_io(self, "_set_paused", key, False)
        elif meta[4]:
            raise HTTPException(409, "运行已暂停，请先恢复。")
        command = None
        legacy = None
        if snapshot.values.get("last_request_id") == request_id:
            if not snapshot.next or pending:
                return (yield from settled())
        elif not snapshot.values.get("plan") and not snapshot.values:
            if approved is not None or confirmation_id is not None:
                raise HTTPException(409, "没有可确认的交易预览。")
            initial = json.loads(meta[3])
            if not initial["message"].strip():
                raise HTTPException(422, "请提供请求。")
            command = {**initial, "user_id": user_id, "session_id": session_id, "run_id": run_id, "last_request_id": request_id}
        elif pending:
            if task_id and task_id != pending.get("task_id"):
                raise HTTPException(409, "回复与等待任务不匹配。")
            if pending["type"] == "paused":
                if not recover or approved is not None:
                    raise HTTPException(409, "请恢复暂停的运行。")
            elif pending["type"] == "reference":
                if recover and not message:
                    return (yield from settled())
                if not message.strip() or approved is not None or confirmation_id is not None:
                    raise HTTPException(422, "请明确要查询或操作的对象，补充对象不能代替交易确认。")
            elif pending["type"] == "selection":
                if recover and not message:
                    return (yield from settled())
                if approved is not None or confirmation_id is not None:
                    raise HTTPException(422, "选择对象不能代替交易确认。")
                self.adapter.select(pending, message)  # validate before persisting Command
            else:
                child = pending["trade"]
                current_child = yield method_io(self.adapter.service, "view", user_id, child["thread_id"])
                already_finished = current_child["status"] in {"completed", "failed", "rejected", "expired", "stale", "clarification"}
                interrupt_type = (current_child.get("interrupt") or {}).get("type")
                if recover and not already_finished and current_child["status"] in {"awaiting_parameters", "awaiting_confirmation"}:
                    return (yield from settled())
                if not (recover and already_finished) and interrupt_type == "confirmation" and (approved is None or confirmation_id != current_child["interrupt"]["confirmation_id"]):
                    raise HTTPException(409, "请携带当前确认标识和明确决定。")
                if interrupt_type == "parameters" and (not message.strip() or approved is not None):
                    raise HTTPException(422, "请补充交易参数。")
                if current_child["status"] in {"uncertain", "unauthorized", "running", "awaiting_result"} and (not recover or approved is not None):
                    raise HTTPException(409, "请恢复并核对原交易结果。")
            command = Command(resume={"message": message, "approved": approved, "confirmation_id": confirmation_id,
                                      "recover": recover})
        elif not snapshot.next:
            legacy = yield from self._legacy_refund(snapshot.values, user_id)
            if legacy:
                if not authorization.strip():
                    raise HTTPException(401, "恢复退款操作需要登录。")
                if (not recover or approved is not None or confirmation_id is not None or message.strip()
                        or (task_id and task_id != legacy[0].id)):
                    raise HTTPException(409, "请恢复并核对原退款结果。")
            else:
                response = yield from self._view(graph, user_id, run_id, session_id)
                if approved is not None and (not response.get("trade") or confirmation_id != (response["trade"].get("interrupt") or {}).get("confirmation_id")):
                    # Completed children have no interrupt; consult their checkpoint's original confirmation.
                    child = response.get("trade")
                    original = (yield method_io(self.adapter.service, "snapshot", user_id, child["thread_id"])) if child else None
                    if not original or confirmation_id != original.values.get("confirmation_id"):
                        raise HTTPException(409, "运行已经结束。")
                response["request_id"] = request_id
                yield method_io(self, "_remember", key, request_id, payload, response)
                return response
        elif not recover and snapshot.values.get("last_request_id") != request_id:
            raise HTTPException(409, "请恢复原运行。")
        try:
            with observation_scope(self.settings, "food_agent.turn", inputs={"message": message, "recover": recover},
                    metadata={"business_run_id": run_id, "request_id": request_id,
                              "thread_id": key, "session_id": session_id}) as trace_run:
                if legacy:
                    state = yield from self._recover_legacy_refund(graph, legacy, snapshot.values, config, ctx)
                else:
                    state = yield method_io(graph, "invoke", command, config, context=ctx, durability="sync")
                finish_trace(trace_run, {"phase": state.get("phase"), "plan_source": state.get("plan", {}).get("source"),
                                         "replan_count": state.get("replan_count", 0)})
        except (Exception, asyncio.CancelledError) as exc:
            yield method_io(self, "_set_run_error", key, type(exc).__name__)
            if on_admitted is None or isinstance(exc, asyncio.CancelledError):
                yield self._context_io(ctx, "emit", "error", {"run_id": run_id, "message": "运行中断，可恢复原运行。"})
            raise
        return (yield from settled())

    def submit(self, **kwargs):
        kwargs["request_id"] = kwargs.get("request_id") or uuid4().hex
        if not kwargs.get("run_id") and (kwargs.get("approved") is not None or kwargs.get("confirmation_id") is not None):
            raise HTTPException(409, "没有可确认的交易预览。")
        run_id, key = self.ensure(**{k: v for k, v in kwargs.items() if k != "authorization"})
        with self.future_lock:
            current = self.futures.get(key)
            identity = self.storage.fingerprint({k: v for k, v in kwargs.items() if k not in {"authorization", "session_history"}})
            if current and not current.done():
                if self.future_requests.get(key) != identity:
                    raise HTTPException(409, "运行正在执行，请订阅进度或稍后恢复。")
                return {"run_id": run_id, "session_id": kwargs["session_id"], "request_id": kwargs["request_id"], "execution_status": "running"}
            def run():
                try:
                    result = self.turn(**kwargs)
                    return result
                except Exception as exc:  # noqa: BLE001 - persist an execution error before propagating
                    self.emit(key, "error", {"run_id": run_id, "request_id": kwargs["request_id"],
                        "message": str(exc.detail) if isinstance(exc, HTTPException) else "运行中断，请恢复同一运行。"})
                    return None
            try:
                future = self.pool.submit(run)
            except ToolCapacityExceeded:
                raise HTTPException(503, "运行容量已满，请稍后重试。") from None
            self.futures[key] = future
            self.future_requests[key] = identity
        def forget(done):
            with self.future_lock:
                if self.futures.get(key) is done:
                    self.futures.pop(key, None)
                    self.future_requests.pop(key, None)
        # A completed Future can invoke its callback immediately; never hold future_lock here.
        future.add_done_callback(forget)
        return {"run_id": run_id, "session_id": kwargs["session_id"], "request_id": kwargs["request_id"], "execution_status": "running"}

    async def asubmit(self, **kwargs):
        kwargs["request_id"] = kwargs.get("request_id") or uuid4().hex
        if not kwargs.get("run_id") and (kwargs.get("approved") is not None or kwargs.get("confirmation_id") is not None):
            raise HTTPException(409, "没有可确认的交易预览。")
        run_id, key = await self.aensure(**{k: v for k, v in kwargs.items() if k != "authorization"})
        args, payload, _ = self._prepare_turn(**kwargs)
        request_id = args["request_id"]
        await self.storage.amatching_request(key, request_id, payload)
        fingerprint = self.storage.fingerprint({k: v for k, v in kwargs.items()
                                                if k not in {"authorization", "session_history"}})
        admission = asyncio.get_running_loop().create_future()
        admission.add_done_callback(lambda future: future.exception() if not future.cancelled() else None)

        def admitted():
            if not admission.done():
                admission.set_result(None)

        async def work():
            try:
                for delay in (0.05, 0.1, 0.2, None):
                    try:
                        return await self.aturn(on_admitted=admitted, **kwargs)
                    except LeaseBusy as exc:
                        if exc.thread_id != key:
                            raise
                        if await self.storage.amatching_request(key, request_id, payload):
                            admitted()
                            return None  # The lease holder publishes the matching request's events.
                        if delay is None:
                            raise
                        # A different request may arrive just as a paused turn settles and releases its lease.
                        await asyncio.sleep(delay)
            except HTTPException as exc:
                if not admission.done():
                    admission.set_exception(exc)
                else:
                    await self.aemit(key, "error", {"run_id": run_id, "request_id": request_id,
                                                   "message": str(exc.detail)})
            except asyncio.CancelledError:
                if not admission.done():
                    admission.cancel()
                raise
            except Exception:
                logger.exception("agent_run_failed run_id=%s request_id=%s", run_id, request_id)
                if not admission.done():
                    admission.set_exception(HTTPException(503, "运行暂不可用，请稍后重试。"))
                else:
                    await self.aemit(key, "error", {"run_id": run_id, "request_id": request_id,
                                                   "message": "运行中断，请恢复同一运行。"})

        entry = await self.run_tasks.submit(key, fingerprint, work, admission=admission)
        await asyncio.shield(entry.admission)
        return {"run_id": run_id, "session_id": kwargs["session_id"], "request_id": kwargs["request_id"],
                "execution_status": "running"}

    def pause(self, user_id, run_id):
        key = self.config(user_id, run_id)["configurable"]["thread_id"]
        current = self.view(user_id, run_id)
        if current["execution_status"] in {"completed", "partial", "failed"}:
            raise HTTPException(409, "运行已结束。")
        with self.db() as db:
            db.execute("UPDATE agent_runs SET paused=1 WHERE run_key=?", (key,))
        self.emit(key, "pause_requested", {"run_id": run_id})
        return self.view(user_id, run_id)

    async def apause(self, user_id, run_id):
        key = self.config(user_id, run_id)["configurable"]["thread_id"]
        current = await self.aview(user_id, run_id)
        if current["execution_status"] in {"completed", "partial", "failed"}:
            raise HTTPException(409, "运行已结束。")
        await self.a_set_paused(key, True)
        await self.aemit(key, "pause_requested", {"run_id": run_id})
        return await self.aview(user_id, run_id)

    def close(self):
        if self.pool is not None:
            self.pool.close(wait=True)
        self.database.close()

    async def aclose(self):
        await self.run_tasks.aclose()
        await self._async_executor.aclose()
        await self.memory_delivery.aclose()
        await self.database.aclose()
        self.async_graph = None


@lru_cache(maxsize=1)
def get_orchestration_service():
    return OrchestrationService(get_settings())


def close_orchestration_service():
    if get_orchestration_service.cache_info().currsize:
        get_orchestration_service().close()
        get_orchestration_service.cache_clear()
