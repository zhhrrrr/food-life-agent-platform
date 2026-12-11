from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from threading import Event
from time import monotonic, sleep

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import app
from app.orchestration.models import AgentTask, ExecutionPlan
from app.orchestration.planner import DynamicPlanner
from app.orchestration.registry import CapabilitySpec, controlled_trade_node
from app.orchestration.service import OrchestrationService
from app.trade.actions import ActionResult
from app.trade.gateway_client import GatewayQueryResult
from app.trade.intent import TradeIntent
from app.trade.service import TradeWorkflowService


class FixedPlanner:
    def __init__(self, tasks: list[AgentTask]):
        self.tasks = tasks

    def plan(self, message: str, history=None) -> ExecutionPlan:
        return ExecutionPlan(
            run_id="planner-run",
            goal=message,
            tasks=self.tasks,
            confidence=1,
            reason="test plan",
            source="rules",
        )

    def replan(self, plan, results):
        return None


class Reads:
    def get_package_snapshot(self, package_id):
        return GatewayQueryResult(
            capability="package_snapshot",
            status="success",
            data={"packageId": package_id, "packageName": "双人餐", "packageStatus": 1, "price": 1800, "stock": 20},
        )

    def get_order(self, order_id, authorization):
        return GatewayQueryResult(
            capability="order_query",
            status="success",
            data={"order": {"id": order_id, "orderStatus": "WAIT_PAY", "payAmount": 3600}},
        )

    def preview_normal_order(self, package_id, quantity, authorization, user_coupon_id=None, auto_coupon=False):
        return GatewayQueryResult(capability="normal_order_preview", status="success", data={
            "totalAmount": 1800 * quantity, "discountAmount": 200,
            "payAmount": 1800 * quantity - 200, "userCouponId": user_coupon_id,
        })

    def list_orders(self, authorization):
        return GatewayQueryResult(capability="order_query", status="success", data={"orders": []})


class Actions:
    def __init__(self):
        self.calls: list[tuple] = []

    def create(self, args, context):
        self.calls.append(("create", args, context))
        return ActionResult(status="success", data={"orderId": 42, "orderStatus": "WAIT_PAY"})

    def pay(self, args, context):
        self.calls.append(("pay", args, context))
        return ActionResult(status="success", data={"payOrderNo": "P42"})

    def cancel(self, args, context):
        self.calls.append(("cancel", args, context))
        return ActionResult(status="success", data={"orderId": args.order_id, "orderStatus": "CANCELED"})

    def refund(self, args, context):
        self.calls.append(("refund", args, context))
        return ActionResult(status="success", data={"orderId": args.order_id, "refundStatus": "APPLIED"})


def settings(tmp_path: Path) -> Settings:
    return Settings(
        llm_router_enabled=False,
        long_term_memory_enabled=False,
        orchestration_checkpoint_path=str(tmp_path / "agent.sqlite"),
        trade_checkpoint_path=str(tmp_path / "trade.sqlite"),
    )


def workflow_task(*, trade_type="NORMAL", package_id=1, depends_on=None) -> AgentTask:
    return AgentTask(
        id="trade_transaction",
        agent="trade",
        capability="trade.workflow",
        objective="完成购买",
        depends_on=depends_on or [],
        trade_intent=TradeIntent(
            action="create",
            trade_type=trade_type,
            package_id=package_id,
            quantity=2 if trade_type == "NORMAL" else 1,
        ),
    )


def services(tmp_path: Path, tasks: list[AgentTask], registry: dict[str, CapabilitySpec] | None = None):
    config = settings(tmp_path)
    reads, actions = Reads(), Actions()
    child = TradeWorkflowService(config, read_client=reads, action_client=actions)
    capabilities = registry or {
        "trade.workflow": CapabilitySpec("trade", controlled_trade_node, execution="workflow"),
    }
    parent = OrchestrationService(config, planner=FixedPlanner(tasks), registry=capabilities, trade_service=child)
    return parent, child, reads, actions


def start(parent: OrchestrationService, request_id="start"):
    return parent.turn(
        user_id="7",
        authorization="Bearer token",
        session_id="session",
        request_id=request_id,
        message="请完成购买",
    )


def confirm(parent: OrchestrationService, current: dict, request_id="confirm"):
    return parent.turn(
        user_id="7",
        authorization="Bearer token",
        session_id="session",
        run_id=current["run_id"],
        task_id=current["interrupt"]["task_id"],
        request_id=request_id,
        message="确认",
        confirmation_id=current["trade"]["interrupt"]["confirmation_id"],
        approved=True,
    )


@pytest.mark.parametrize("terminal_failure", [False, True])
def test_async_double_graph_resumes_original_checkpoint_and_replays_receipt(tmp_path, terminal_failure):
    async def scenario():
        parent, child, _, actions = services(tmp_path, [workflow_task()])
        try:
            common = {"user_id": "7", "authorization": "Bearer token", "session_id": "session"}
            preview = await parent.aturn(**common, message="请完成购买", request_id="start")
            assert preview["execution_status"] == "waiting_input"
            assert preview["trade"]["status"] == "awaiting_confirmation"
            assert not actions.calls
            confirmation = preview["trade"]["interrupt"]["confirmation_id"]
            assert parent.view("7", preview["run_id"])["trade"]["interrupt"]["confirmation_id"] == confirmation
            resume = {**common, "run_id": preview["run_id"], "message": "确认", "approved": True,
                      "confirmation_id": confirmation, "task_id": "trade_transaction", "request_id": "confirm"}
            await parent.aclose()
            restarted = OrchestrationService(parent.settings, trade_service=child, initialize=False)
            try:
                if terminal_failure:
                    await restarted.astart()
                    async with restarted.database.aconnect() as db:
                        await db.executescript("""
                            CREATE TRIGGER fail_terminal BEFORE INSERT ON agent_run_events
                            WHEN NEW.kind='turn_finished' BEGIN SELECT RAISE(ABORT,'simulated delivery failure'); END;
                        """)
                    with pytest.raises(sqlite3.IntegrityError, match="simulated delivery failure"):
                        await restarted.aturn(**resume)
                    assert len(actions.calls) == 1
                    events = await restarted.aevents("7", preview["run_id"])
                    assert not any(event["event"] in {"snapshot", "turn_finished"} and event["data"]["request_id"] == "confirm"
                                   for event in events)
                    async with restarted.database.aconnect() as db:
                        await db.execute("DROP TRIGGER fail_terminal")
                result = await restarted.aturn(**resume)
                assert result["trade"]["result"]["data"]["orderId"] == 42
                assert await restarted.aturn(**resume) == result
                assert len(actions.calls) == 1
                events = await restarted.aevents("7", preview["run_id"])
                assert [event["data"]["request_id"] for event in events if event["event"] == "turn_finished"] == ["start", "confirm"]
                if terminal_failure:
                    event_id = events[-1]["id"]
                    async with restarted.database.aconnect() as db:
                        await db.execute("DELETE FROM agent_run_events WHERE id=?", (event_id,))
                    assert await restarted.aturn(**resume) == result
                    repaired = await restarted.aevents("7", preview["run_id"], after=event_id)
                    assert repaired[-1]["event"] == "turn_finished"
                    assert len(actions.calls) == 1
            finally:
                await restarted.aclose()
        finally:
            await parent.aclose()
            parent.close()
            await child.aclose()
            child.close()

    asyncio.run(scenario())


def test_native_run_api_uses_lifespan_tasks_pause_and_replays_sse(tmp_path, monkeypatch):
    import app.main as main

    release = Event()
    entered = Event()

    async def worker(_):
        entered.set()
        while not release.is_set():
            await asyncio.sleep(0.01)
        return {"response": "并发查询完成", "rag_mode": "native-test"}

    def legacy_worker(_):
        pytest.fail("lifespan run used the synchronous worker")

    config = settings(tmp_path).model_copy(update={"session_memory_enabled": False, "gateway_trusted_secret": "test-gateway"})
    task = AgentTask(id="read", agent="general", capability="general.respond", objective="read")
    service = OrchestrationService
    monkeypatch.setattr(main, "settings", config)
    monkeypatch.setattr("app.api.trade.get_settings", lambda: config)
    monkeypatch.setattr(main, "OrchestrationService", lambda settings, **kwargs: service(
        settings, planner=FixedPlanner([task]), registry={"general.respond": CapabilitySpec(
            "general", legacy_worker, ahandler=worker)}, **kwargs))
    headers = {"authorization": "Bearer local-test", "x-user-id": "7", "x-internal-secret": "test-gateway"}
    try:
        with TestClient(main.app, headers=headers) as client:
            payload = {"message": "你好", "session_id": "session", "request_id": "start-async"}
            accepted = client.post("/api/agent/runs", json=payload)
            assert accepted.status_code == 202, accepted.text
            assert entered.wait(3)
            run_id = accepted.json()["run_id"]
            assert client.post("/api/agent/runs", json=payload).json()["run_id"] == run_id
            assert client.post(f"/api/agent/runs/{run_id}/pause").json()["execution_status"] == "pausing"
            release.set()
            stream = client.get(f"/api/agent/runs/{run_id}/events?request_id=start-async")
            assert "event: turn_finished" in stream.text
            assert "paused" in stream.text
            ids = [int(line.split(": ", 1)[1]) for line in stream.text.splitlines() if line.startswith("id: ")]
            replay = client.get(f"/api/agent/runs/{run_id}/events?request_id=start-async", headers={"last-event-id": str(ids[0])})
            assert f"id: {ids[0]}\n" not in replay.text
            assert len(ids) == len(set(ids)) and ids == sorted(ids)
            resumed = client.post(f"/api/agent/runs/{run_id}/resume", json={"session_id": "session", "request_id": "resume-async", "recover": True})
            assert resumed.status_code == 202, resumed.text
            finished = client.get(f"/api/agent/runs/{run_id}/events?request_id=resume-async")
            assert "event: turn_finished" in finished.text
            assert client.get(f"/api/agent/runs/{run_id}").json()["execution_status"] == "completed"
            runtime = main.app.state.orchestration
        assert not runtime.run_tasks.tasks
        assert runtime.database._async_saver is None
        assert main.app.state.orchestration is None
    finally:
        release.set()


def test_async_duplicate_on_another_worker_cannot_terminate_the_original_stream(tmp_path):
    async def scenario():
        task = AgentTask(id="read", agent="general", capability="general.respond", objective="read")
        registry = {"general.respond": CapabilitySpec("general", lambda _: {"response": "ok"})}
        first = OrchestrationService(settings(tmp_path), planner=FixedPlanner([task]), registry=registry, initialize=False)
        second = OrchestrationService(settings(tmp_path), planner=FixedPlanner([task]), registry=registry, initialize=False)
        request = {"user_id": "7", "session_id": "session", "request_id": "same", "authorization": "", "message": "one"}
        args, payload, _ = first._prepare_turn(**request)
        try:
            run_id, key = await first.aensure(**args)
            async with first.storage.alease(key, request_id="same", payload=payload):
                accepted = await second.asubmit(**request)
                assert accepted["run_id"] == run_id
                with pytest.raises(HTTPException) as conflict:
                    await second.asubmit(**{**request, "message": "different"})
                assert conflict.value.status_code == 409
                with pytest.raises(HTTPException) as busy:
                    await second.asubmit(**{**request, "run_id": run_id, "request_id": "busy", "recover": True})
                assert busy.value.status_code == 409
                assert await second.aevents("7", run_id) == []
                admission = asyncio.create_task(second.asubmit(**{
                    **request, "run_id": run_id, "request_id": "resume", "recover": True,
                }))
                await asyncio.sleep(0.03)
                assert not admission.done()
            await asyncio.wait_for(admission, 2)
            if entry := second.run_tasks.tasks.get(key):
                await asyncio.wait_for(entry.task, 2)
            events = await second.aevents("7", run_id)
            assert any(event["event"] == "turn_finished" and event["data"]["request_id"] == "resume" for event in events)
        finally:
            await second.aclose()
            await first.aclose()

    asyncio.run(scenario())


def test_parent_checkpoint_resumes_confirmed_child_once(tmp_path):
    parent, child, _, actions = services(tmp_path, [workflow_task()])
    try:
        pending = start(parent)
        assert pending["execution_status"] == "waiting_input"
        assert pending["interrupt"]["type"] == "trade"
        completed = confirm(parent, pending)
        assert completed["execution_status"] == "completed"
        assert completed["trade"]["status"] == "completed"
        assert len(actions.calls) == 1
        assert confirm(parent, pending) == completed
        assert len(actions.calls) == 1
        assert {event["event"] for event in parent.events("7", pending["run_id"])} >= {
            "plan_ready", "trade_state", "snapshot", "turn_finished"
        }
    finally:
        parent.close()
        child.close()


def test_parent_and_child_interrupt_survive_process_restart(tmp_path):
    config = settings(tmp_path)
    parent, child, reads, actions = services(tmp_path, [workflow_task()])
    pending = start(parent)
    parent.close()
    child.close()

    restarted_child = TradeWorkflowService(config, read_client=reads, action_client=actions)
    restarted_parent = OrchestrationService(
        config,
        planner=FixedPlanner([workflow_task()]),
        registry={"trade.workflow": CapabilitySpec("trade", controlled_trade_node, execution="workflow")},
        trade_service=restarted_child,
    )
    try:
        restored = restarted_parent.view("7", pending["run_id"], "session")
        assert restored["trade"]["interrupt"] == pending["trade"]["interrupt"]
        assert confirm(restarted_parent, restored)["trade"]["status"] == "completed"
        assert len(actions.calls) == 1
    finally:
        restarted_parent.close()
        restarted_child.close()


def test_composite_dag_reads_before_controlled_transaction(tmp_path):
    calls: list[str] = []

    def recommend(_):
        calls.append("recommend")
        return {"response": "候选套餐1", "references": [{"id": "package-1", "source": "test"}]}

    def support(_):
        calls.append("support")
        return {"response": "拼团要等待成团", "references": []}

    tasks = [
        AgentTask(id="recommend_candidates", agent="recommend", capability="recommend.run", objective="推荐"),
        AgentTask(id="support_policy", agent="support", capability="support.run", objective="规则"),
        workflow_task(package_id=None, depends_on=["recommend_candidates", "support_policy"]),
    ]
    registry = {
        "recommend.run": CapabilitySpec("recommend", recommend),
        "support.run": CapabilitySpec("support", support),
        "trade.workflow": CapabilitySpec("trade", controlled_trade_node, execution="workflow"),
    }
    parent, child, _, actions = services(tmp_path, tasks, registry)
    try:
        pending = start(parent)
        assert sorted(calls) == ["recommend", "support"]
        assert pending["agents"] == ["recommend", "support", "trade"]
        assert pending["trade"]["interrupt"]["preview"]["package_id"] == 1
        assert confirm(parent, pending)["execution_status"] == "completed"
        assert len(actions.calls) == 1
    finally:
        parent.close()
        child.close()


def test_purchase_option_selection_precedes_trade_confirmation(tmp_path):
    options = [
        {"trade_type": "NORMAL", "price_cents": 1600, "message": "普通下单套餐1，数量1，使用优惠券54", "conditions": "实时价"},
        {"trade_type": "GROUP_BUY", "price_cents": 1500, "message": "开团套餐1，数量1", "conditions": "等待成团"},
    ]

    def advise(_):
        return {"response": "已比较购买方式", "purchase_options": options, "facts": []}

    tasks = [
        AgentTask(
            id="trade_options",
            agent="trade",
            capability="trade.advise",
            objective="比较方案",
            trade_intent=TradeIntent(action="advise", package_id=1, quantity=1),
        ),
        workflow_task(trade_type=None, package_id=1, depends_on=["trade_options"]),
    ]
    registry = {
        "trade.advise": CapabilitySpec("trade", advise),
        "trade.workflow": CapabilitySpec("trade", controlled_trade_node, execution="workflow"),
    }
    parent, child, _, actions = services(tmp_path, tasks, registry)
    try:
        selection = start(parent)
        assert selection["interrupt"]["type"] == "selection"
        assert [choice["message"] for choice in selection["interrupt"]["choices"]] == ["方案1", "方案2"]
        pending = parent.turn(
            user_id="7", authorization="Bearer token", session_id="session", run_id=selection["run_id"],
            task_id="trade_transaction", request_id="select", message="方案1",
        )
        assert pending["execution_status"] == "waiting_input"
        assert pending["trade"]["interrupt"]["type"] == "confirmation"
        assert pending["trade"]["interrupt"]["preview"]["trade_type"] == "NORMAL"
        assert pending["trade"]["interrupt"]["preview"]["payable_amount_cents"] == 1600
        assert confirm(parent, pending)["execution_status"] == "completed"
        assert len(actions.calls) == 1
        assert actions.calls[0][1].user_coupon_id == 54
    finally:
        parent.close()
        child.close()


def test_rules_planner_preserves_multi_agent_purchase_dag():
    planner = DynamicPlanner(settings=Settings(llm_router_enabled=False))
    plan = planner.plan("推荐适合两人的套餐，说明秒杀和拼团规则，比较普通、拼团和秒杀，合适就帮我买")
    capabilities = [task.capability for task in plan.tasks]
    assert "recommend.run" in capabilities
    assert "support.run" in capabilities
    assert "trade.advise" in capabilities
    assert capabilities[-1] == "trade.workflow"
    assert set(plan.tasks[-1].depends_on) == {task.id for task in plan.tasks[:-1]}


def test_rules_question_does_not_trigger_transaction():
    plan = DynamicPlanner(settings=Settings(llm_router_enabled=False)).plan("秒杀有什么规则")
    assert all(task.capability != "trade.workflow" for task in plan.tasks)
    assert any(task.capability == "support.run" for task in plan.tasks)


@pytest.mark.parametrize("llm_enabled", [False, True])
def test_negated_purchase_preserves_explicit_read_request(llm_enabled):
    message = "不要帮我下单，只查询套餐1当前库存和价格"
    plan = DynamicPlanner(Settings(llm_router_enabled=llm_enabled)).plan(message)
    assert plan.goal == message
    assert [task.capability for task in plan.tasks] == ["trade.query"]
    assert "套餐1" in plan.tasks[0].objective and "下单" not in plan.tasks[0].objective


def test_comparing_to_join_a_group_is_only_purchase_advice():
    plan = DynamicPlanner(Settings(llm_router_enabled=False)).plan("套餐42参加拼团还是普通买，哪个划算？不超过两百元")
    assert [task.capability for task in plan.tasks] == ["trade.advise"]
    assert plan.tasks[0].trade_intent.package_id == 42
    assert plan.tasks[0].trade_intent.budget_cents == 20000


def test_recommendation_uses_current_user_constraints_when_planner_summarizes(tmp_path, monkeypatch):
    from app.rag.retriever import RetrievalResult
    from app.recommend.chain import RecommendChain

    class EmptyRetriever:
        def retrieve(self, agent, query, **kwargs):
            assert kwargs["filters"].max_avg_price_cents == 8000
            return RetrievalResult(agent=agent, query=query)

    config = settings(tmp_path)
    monkeypatch.setattr("app.agents.recommend_agent.RecommendChain",
                        lambda: RecommendChain(config, retriever=EmptyRetriever()))
    tasks = [AgentTask(id="candidates", agent="recommend", capability="recommend.run", objective="推荐双人微辣套餐")]
    parent = OrchestrationService(config, planner=FixedPlanner(tasks))
    try:
        result = parent.turn(user_id="7", authorization="Bearer token", session_id="session",
                             message="推荐三人套餐，人均八十，不吃辣")
    finally:
        parent.close()
    assert result["execution_status"] == "completed"
    constraints = result["session_constraints"]
    assert constraints["party_size"] == 3
    assert constraints["dietary_requirements"] == ["不辣"]


def test_async_run_pauses_at_checkpoint_and_resumes_without_repeating_task(tmp_path):
    entered, release = Event(), Event()
    calls: list[str] = []

    def first(_):
        calls.append("first")
        entered.set()
        assert release.wait(5)
        return {"response": "first complete"}

    def second(_):
        calls.append("second")
        return {"response": "second complete"}

    tasks = [
        AgentTask(id="first", agent="recommend", capability="recommend.run", objective="first"),
        AgentTask(id="second", agent="support", capability="support.run", objective="second", depends_on=["first"]),
    ]
    parent = OrchestrationService(settings(tmp_path), planner=FixedPlanner(tasks), registry={
        "recommend.run": CapabilitySpec("recommend", first),
        "support.run": CapabilitySpec("support", second),
    })
    try:
        accepted = parent.submit(user_id="7", authorization="Bearer token", session_id="session",
                                 request_id="async-start", message="long task")
        assert entered.wait(5)
        running = next(iter(parent.futures.values()))
        requested = parent.pause("7", accepted["run_id"])
        assert requested["execution_status"] in {"pausing", "paused"}
        release.set()
        deadline = monotonic() + 5
        while monotonic() < deadline:
            current = parent.view("7", accepted["run_id"], "session")
            if current["execution_status"] == "paused":
                break
            sleep(0.02)
        assert current["execution_status"] == "paused"
        assert calls == ["first"]
        # The paused checkpoint is visible before the async turn releases its database lease.
        running.result(timeout=5)
        completed = parent.turn(user_id="7", authorization="Bearer token", session_id="session",
                                run_id=accepted["run_id"], request_id="resume", recover=True)
        assert completed["execution_status"] == "completed"
        assert calls == ["first", "second"]
    finally:
        release.set()
        parent.close()


def test_sse_endpoint_replays_durable_events_and_checks_owner(tmp_path, monkeypatch):
    task = AgentTask(id="general", agent="general", capability="general.respond", objective="hello")
    parent = OrchestrationService(settings(tmp_path), planner=FixedPlanner([task]), registry={
        "general.respond": CapabilitySpec("general", lambda _: {"response": "done"}),
    })
    try:
        monkeypatch.setattr("app.api.runs.get_orchestration_service", lambda: parent)
        class Memory:
            settings = Settings(session_memory_max_turns=8)

            def load(self, *args, **kwargs):
                return type("Context", (), {"history": lambda self, limit: []})(), "test"

            def append(self, *args, **kwargs):
                return "test"

        monkeypatch.setattr("app.api.runs.session_memory", Memory())
        client = TestClient(app)
        headers = {"x-user-id": "7", "x-internal-secret": "test-gateway-secret", "Authorization": "Bearer token"}
        accepted = client.post("/api/agent/runs", json={"session_id": "session", "request_id": "event-request", "message": "hello"}, headers=headers)
        assert accepted.status_code == 202
        run_id = accepted.json()["run_id"]
        response = client.get(f"/api/agent/runs/{run_id}/events?request_id=event-request", headers=headers)
        assert response.status_code == 200
        assert "event: plan_ready" in response.text
        assert "event: turn_finished" in response.text
        assert client.get(f"/api/agent/runs/{run_id}", headers=headers).json()["execution_status"] == "completed"
        with pytest.raises(HTTPException) as exc:
            parent.events("8", run_id)
        assert exc.value.status_code == 404
    finally:
        parent.close()
