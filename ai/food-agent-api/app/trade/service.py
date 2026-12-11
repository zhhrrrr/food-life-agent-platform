from __future__ import annotations

import asyncio
import hashlib
from functools import lru_cache
from uuid import uuid4

from fastapi import HTTPException
from langgraph.types import Command

from app.core.async_runtime import method_io, run_async_flow, run_sync_flow
from app.core.config import Settings, get_settings
from app.core.langsmith import finish_trace, observation_scope
from app.core.persistence import RuntimeDatabase
from app.tools.budget import tool_budgeted
from app.trade.actions import REFUND_IN_PROGRESS_MESSAGE, is_legacy_refund_rejection
from app.trade.storage import TradeStorage
from app.trade.workflow import build_trade_graph


class TradeWorkflowService:
    def __init__(self, settings: Settings, *, initialize=True, **graph_options):
        self.settings = settings
        self.database = RuntimeDatabase(settings.runtime_database_url or settings.trade_checkpoint_path)
        self.storage = TradeStorage(self.database.location, database=self.database, initialize=initialize)
        self.graph_options = graph_options
        self.checkpointer = self.database.checkpointer() if initialize else None
        self.graph = build_trade_graph(settings, self.checkpointer, self.storage, **graph_options) if initialize else None
        self.async_graph = None
        self._async_setup_lock = asyncio.Lock()

    def close(self):
        self.database.close()

    async def astart(self):
        async with self._async_setup_lock:
            if self.async_graph is None:
                await self.storage.asetup()
                saver = await self.database.acheckpointer()
                self.async_graph = build_trade_graph(self.settings, saver, self.storage, asynchronous=True,
                                                     **self.graph_options)

    async def aclose(self):
        await self.database.aclose()
        self.async_graph = None

    @staticmethod
    def config(user_id: str, thread_id: str) -> dict:
        # Owner namespace is derived from trusted Gateway identity, not client input.
        owner = hashlib.sha256(user_id.encode()).hexdigest()
        return {"configurable": {"thread_id": f"trade:{owner}:{thread_id}"}, "recursion_limit": 30}

    @staticmethod
    def _snapshot_view(snapshot, thread_id: str) -> dict:
        if not snapshot.values:
            raise HTTPException(404, "交易工作流不存在。")
        state = snapshot.values
        pending = next((item.value for task in snapshot.tasks for item in task.interrupts), None)
        status = ({"parameters": "awaiting_parameters", "confirmation": "awaiting_confirmation",
                   "seckill_wait": "awaiting_result"}.get(pending["type"], "running")
                  if pending else state.get("status", "running"))
        action = state.get("intent", {}).get("action", "unknown")
        result = state.get("result", {})
        response = pending["message"] if pending else state.get("response", "")
        if (status == "failed" and state.get("approved") is True and action == "refund"
                and is_legacy_refund_rejection(result.get("status"), result.get("message"))):
            status = "uncertain"
            response = REFUND_IN_PROGRESS_MESSAGE
            result = {**result, "status": status, "message": response}
        return {"thread_id": thread_id, "session_id": state["session_id"], "status": status,
                "action": action,
                "trade_type": state.get("intent", {}).get("trade_type"),
                "response": response, "interrupt": pending, "result": result}

    def view(self, user_id: str, thread_id: str) -> dict:
        return self._snapshot_view(self.graph.get_state(self.config(user_id, thread_id)), thread_id)

    def snapshot(self, user_id: str, thread_id: str):
        return self.graph.get_state(self.config(user_id, thread_id))

    async def asnapshot(self, user_id: str, thread_id: str):
        await self.astart()
        return await self.async_graph.aget_state(self.config(user_id, thread_id))

    async def aview(self, user_id: str, thread_id: str) -> dict:
        return self._snapshot_view(await self.asnapshot(user_id, thread_id), thread_id)

    @staticmethod
    def _resume_input(pending: dict, *, message: str, approved: bool | None,
                      confirmation_id: str | None, recover: bool) -> dict:
        """校验当前中断允许的输入，并构造恢复载荷。"""
        if pending["type"] == "seckill_wait":
            if approved is not None or confirmation_id is not None:
                raise HTTPException(422, "秒杀等待结果只接受刷新请求。")
            return {"poll": True}
        if recover:
            raise HTTPException(409, "请先完成参数补全和确认。")
        if pending["type"] == "parameters":
            if not message.strip() or approved is not None or confirmation_id is not None:
                raise HTTPException(422, "请补充交易参数。")
            return {"message": message}
        if approved is None or confirmation_id != pending["confirmation_id"]:
            raise HTTPException(409, "请携带当前 confirmation_id 和明确的 approved 决定。")
        return {"approved": approved, "confirmation_id": confirmation_id}

    def _advance(self, graph, snapshot, config: dict, context: dict, *, thread_id: str,
                 session_id: str, message: str, request_id: str,
                 confirmation_id: str | None, approved: bool | None,
                 initial_intent: dict | None) -> None:
        """根据检查点选择启动、回答中断或恢复；所有路径共用一次图调用。"""
        command = None
        if snapshot.values.get("last_request_id") == request_id:
            # 检查点已保存、HTTP 回执未保存：仅继续未完成执行，不再次消费用户输入。
            pending = any(task.interrupts for task in snapshot.tasks)
            if not snapshot.next or pending:
                return
        elif not snapshot.values:
            if confirmation_id is not None or approved is not None or context["recover"]:
                raise HTTPException(404, "交易工作流不存在。")
            if not message.strip():
                raise HTTPException(422, "请提供交易请求。")
            command = {"user_id": context["user_id"], "session_id": session_id, "message": message,
                       "last_request_id": request_id, "initial_intent": initial_intent or {}}
        else:
            if snapshot.values["session_id"] != session_id:
                raise HTTPException(409, "交易工作流与会话不匹配。")
            current = self._snapshot_view(snapshot, thread_id)
            if current["interrupt"]:
                resume = self._resume_input(current["interrupt"], message=message, approved=approved,
                                            confirmation_id=confirmation_id, recover=context["recover"])
                command = Command(resume=resume, update={"last_request_id": request_id})
            elif context["recover"] and (
                (snapshot.values.get("approved") and current["status"] in {"uncertain", "unauthorized", "running"})
                or (snapshot.next and current["status"] == "running")
            ):
                # 已确认但已走到 END 的不确定动作，沿用原参数和 operation_id 回到 execute。
                if not snapshot.next:
                    yield method_io(graph, "update_state", config, {"status": "running", "last_request_id": request_id},
                                    as_node="confirm")
            elif (current["status"] == "completed" and approved is True
                  and confirmation_id == snapshot.values.get("confirmation_id")):
                return
            else:
                raise HTTPException(409, "该工作流已结束或不能恢复，请发起新交易。")
        with observation_scope(self.settings, "trade.turn", inputs={"message": message, "approved": approved},
                metadata={"trade_thread_id": thread_id, "request_id": request_id, "session_id": session_id}) as trace_run:
            state = yield method_io(graph, "invoke", command, config, context=context, durability="sync")
            finish_trace(trace_run, {"status": state.get("status"), "action": state.get("intent", {}).get("action")})

    def _prepare_turn(
        self, *,
        user_id: str,
        authorization: str,
        session_id: str,
        message: str = "",
        thread_id: str | None = None,
        request_id: str | None = None,
        confirmation_id: str | None = None,
        approved: bool | None = None,
        recover: bool = False,
        initial_intent: dict | None = None,
    ):
        if not self.settings.trade_workflow_enabled:
            raise HTTPException(503, "交易工作流已禁用。")
        if not user_id or not authorization.strip():
            raise HTTPException(401, "交易工作流需要经过Gateway鉴权的登录用户。")
        request_id = request_id or uuid4().hex
        thread_id = thread_id or hashlib.sha256(f"{user_id}:{session_id}:{request_id}".encode()).hexdigest()[:32]
        config = self.config(user_id, thread_id)
        key = config["configurable"]["thread_id"]
        context = {"user_id": user_id, "authorization": authorization, "recover": recover}
        payload = {"session_id": session_id, "message": message, "confirmation_id": confirmation_id,
                   "approved": approved, "recover": recover}
        if initial_intent is not None:
            payload["initial_intent"] = initial_intent

        return key, config, context, payload, thread_id, request_id

    def _run_turn(self, graph, lease_check, key, config, context, payload, thread_id, request_id):
        context["lease_check"] = lease_check
        replay = yield method_io(self.storage, "replay", key, request_id, payload)
        if replay:
            return replay
        yield method_io(self.storage, "reserve", key, request_id, payload)
        snapshot = yield method_io(graph, "get_state", config)
        yield from self._advance(graph, snapshot, config, context, thread_id=thread_id, session_id=payload["session_id"],
                                 message=payload["message"], request_id=request_id, confirmation_id=payload["confirmation_id"],
                                 approved=payload["approved"], initial_intent=payload.get("initial_intent"))

        snapshot = yield method_io(graph, "get_state", config)
        response = self._snapshot_view(snapshot, thread_id)
        response["request_id"] = request_id
        yield method_io(self.storage, "remember", key, request_id, payload, response)
        return response

    @tool_budgeted
    def turn(self, **kwargs) -> dict:
        args = self._prepare_turn(**kwargs)
        with self.storage.lease(args[0]) as lease_check:
            return run_sync_flow(self._run_turn(self.graph, lease_check, *args))

    @tool_budgeted
    async def aturn(self, **kwargs) -> dict:
        args = self._prepare_turn(**kwargs)
        await self.astart()
        async with self.storage.alease(args[0], request_id=args[-1], payload=args[3]) as lease_check:
            return await run_async_flow(self._run_turn(self.async_graph, lease_check, *args))


@lru_cache(maxsize=1)
def get_trade_service() -> TradeWorkflowService:
    return TradeWorkflowService(get_settings())


def close_trade_service() -> None:
    if get_trade_service.cache_info().currsize:
        get_trade_service().close()
        get_trade_service.cache_clear()
