from concurrent.futures import Future, ThreadPoolExecutor
from threading import Event, Lock
from time import monotonic

import httpx
import pytest
from fastapi import HTTPException
from langgraph.checkpoint.memory import InMemorySaver

from app.core.config import Settings
from app.graph.food_graph import build_food_graph
from app.orchestration.executor import ReadTaskExecutor
from app.orchestration.models import AgentTask, ExecutionPlan
from app.orchestration.registry import CapabilitySpec
from app.orchestration.service import OrchestrationService
from app.trade.intent import TradeIntent
from app.tools.runtime import close_tool_pools, get_tool_pool


@pytest.fixture(autouse=True)
def isolated_worker_pools():
    close_tool_pools()
    yield
    close_tool_pools()


def execute(executor, task):
    return executor.execute_wave([task], {}, authorization="", session_history=[], memory_context_by_task={})[task.id]


def task(**updates):
    return AgentTask(id="read", agent="recommend", capability="recommend.run", objective="read", **updates)


def test_transient_read_failure_retries_three_times_with_exponential_backoff(monkeypatch):
    calls, delays = [], []

    def flaky(_):
        calls.append("read")
        if len(calls) < 3:
            raise ConnectionError("temporary connection failure")
        return {"response": "recovered"}

    monkeypatch.setattr("app.orchestration.executor.sleep", delays.append)
    result = execute(ReadTaskExecutor(registry={"recommend.run": CapabilitySpec("recommend", flaky)}), task())

    assert result.status == "succeeded" and result.attempts == 3
    assert len(delays) == 2 and delays[0] > 0 and delays[1] == 2 * delays[0]


@pytest.mark.parametrize("error", [ValueError("invalid arguments"), HTTPException(403), RuntimeError("bug")])
def test_permanent_read_failure_is_not_retried(error):
    def invalid(_):
        raise error

    result = execute(ReadTaskExecutor(registry={"recommend.run": CapabilitySpec("recommend", invalid)}),
                     task(max_attempts=3))

    assert result.status == "failed" and result.attempts == 1


@pytest.mark.parametrize("final_status", [200, 503])
def test_registered_trade_read_retries_when_gateway_returns_no_usable_facts(monkeypatch, final_status):
    timeouts = []
    responses = iter([503, 503, final_status])

    def gateway_get(url, *, timeout, **kwargs):
        timeouts.append(timeout)
        return httpx.Response(next(responses), json={"code": "0000", "data": {"orderId": 42}})

    monkeypatch.setattr("app.trade.gateway_client.httpx.get", gateway_get)
    monkeypatch.setattr("app.agents.trade_agent.get_settings", lambda: Settings(tool_read_max_attempts=1))
    monkeypatch.setattr("app.orchestration.executor.sleep", lambda _: None)
    order = AgentTask(id="lookup", agent="trade", capability="trade.query", objective="查询订单42",
                      trade_intent=TradeIntent(action="query", order_id=42), timeout_seconds=2)
    result = ReadTaskExecutor().execute_wave([order], {}, authorization="Bearer token",
                                              session_history=[], memory_context_by_task={})[order.id]

    assert result.attempts == 3 and len(timeouts) == 3
    assert all(0 < timeout <= 2 for timeout in timeouts)
    assert result.status == ("succeeded" if final_status == 200 else "failed")
    assert result.artifact.order_ids == ([42] if final_status == 200 else [])


def test_trade_advice_retries_essential_snapshot_despite_other_available_facts(monkeypatch):
    snapshot_calls = []

    def gateway_get(url, **kwargs):
        if "/trade-snapshot/" in url:
            snapshot_calls.append(url)
            if len(snapshot_calls) == 1:
                return httpx.Response(408)
            data = {"packageId": 42, "packageStatus": 1, "stock": 10, "price": 1500}
        elif "/normal/preview" in url:
            data = {"totalAmount": 1500, "discountAmount": 0, "payAmount": 1500}
        else:
            data = {"canBuy": False, "activities": [], "teams": []}
        return httpx.Response(200, json={"code": "0000", "data": data})

    monkeypatch.setattr("app.trade.gateway_client.httpx.get", gateway_get)
    monkeypatch.setattr("app.agents.trade_agent.get_settings", lambda: Settings(tool_read_max_attempts=1))
    monkeypatch.setattr("app.orchestration.executor.sleep", lambda _: None)
    advice = AgentTask(id="advice", agent="trade", capability="trade.advise", objective="比较套餐42怎么买",
                       trade_intent=TradeIntent(action="advise", package_id=42))
    result = ReadTaskExecutor().execute_wave([advice], {}, authorization="Bearer token",
                                              session_history=[], memory_context_by_task={})[advice.id]

    assert result.status == "succeeded" and result.attempts == len(snapshot_calls) == 2
    assert result.artifact.purchase_options[0]["trade_type"] == "NORMAL"


def test_backoff_cannot_start_retry_past_the_total_deadline(monkeypatch):
    def unavailable(_):
        raise TimeoutError("transport timed out")

    monkeypatch.setattr("app.orchestration.executor.monotonic", lambda: 0.0)
    result = execute(ReadTaskExecutor(registry={"recommend.run": CapabilitySpec("recommend", unavailable)}),
                     task(max_attempts=3, timeout_seconds=0.05))

    assert result.status == "failed" and result.attempts == 1
    assert "task timed out" in result.error


def test_late_second_attempt_reports_two_attempts_and_discards_result(monkeypatch):
    release, entered, finished = Event(), Event(), Event()
    calls = []
    started = monotonic()
    monkeypatch.setattr("app.orchestration.executor.monotonic",
                        lambda: 1.0 if entered.is_set() or monotonic() - started >= 3 else 0.0)
    monkeypatch.setattr("app.orchestration.executor.sleep", lambda _: None)

    def blocked(_):
        calls.append("read")
        if len(calls) == 1:
            raise ConnectionError("try again")
        entered.set()
        try:
            assert release.wait(5)
            return {"response": "late"}
        finally:
            finished.set()

    try:
        result = execute(ReadTaskExecutor(registry={"recommend.run": CapabilitySpec("recommend", blocked)}),
                         task(max_attempts=3, timeout_seconds=0.2))
        assert entered.is_set()
        assert result.status == "failed" and result.attempts == 2 and result.payload == {}
    finally:
        release.set()
        assert finished.wait(5)


def test_late_read_cannot_overlap_the_same_replanned_task_with_a_free_slot(monkeypatch):
    release, entered, finished = Event(), Event(), Event()
    calls = []
    monkeypatch.setattr("app.orchestration.executor.monotonic", lambda: 1.0 if entered.is_set() else 0.0)

    def worker(state):
        calls.append(state["message"])
        if state["message"] == "read":
            entered.set()
            try:
                assert release.wait(5)
            finally:
                finished.set()
        return {"response": "ok"}

    executor = ReadTaskExecutor(registry={"recommend.run": CapabilitySpec("recommend", worker)}, max_parallel_tasks=2)
    options = dict(authorization="", session_history=[], memory_context_by_task={}, run_id="same-run")
    original = task(timeout_seconds=0.2)
    try:
        assert executor.execute_wave([original], {}, **options)["read"].status == "failed"
        changed = original.model_copy(update={"objective": "revised"})
        same_task = executor.execute_wave([changed], {}, **options)["read"]
        assert same_task.status == "failed" and same_task.attempts == 0
        separate_task = changed.model_copy(update={"id": "other"})
        assert executor.execute_wave([separate_task], {}, **options)["other"].status == "succeeded"
        assert calls == ["read", "revised"]
    finally:
        release.set()
        assert finished.wait(5)


def test_read_executor_never_submits_a_trade_workflow():
    def write(_):
        pytest.fail("trade workflow entered the read executor")

    workflow = AgentTask(id="buy", agent="trade", capability="trade.workflow", objective="purchase",
                         trade_intent=TradeIntent(action="create"))
    # The protected capability does not become retryable through an injected registry.
    executor = ReadTaskExecutor(registry={"trade.workflow": CapabilitySpec("trade", write)})
    result = execute(executor, workflow)

    assert workflow.max_attempts == 1
    assert result.status == "failed" and result.attempts == 0


def test_timeout_keeps_capacity_occupied_across_executor_instances(monkeypatch):
    release, entered, finished = Event(), Event(), Event()
    calls = []
    started = monotonic()
    # Test expiration after the handler starts, independently of thread startup latency.
    monkeypatch.setattr("app.orchestration.executor.monotonic",
                        lambda: 1.0 if entered.is_set() or monotonic() - started >= 3 else 0.0)

    def blocked(_):
        calls.append("started")
        entered.set()
        try:
            assert release.wait(5)
            return {"response": "late"}
        finally:
            finished.set()

    registry = {"recommend.run": CapabilitySpec("recommend", blocked)}
    try:
        first = execute(ReadTaskExecutor(registry=registry, max_parallel_tasks=1), task(timeout_seconds=0.05))
        assert entered.is_set() and first.status == "failed"
        second = execute(ReadTaskExecutor(registry=registry, max_parallel_tasks=1), task(timeout_seconds=0.05))
        assert second.status == "failed" and "capacity" in second.error
        assert second.attempts == 0 and calls == ["started"]
    finally:
        release.set()
        assert finished.wait(5)


def test_timed_out_attempt_cannot_start_another_retry(monkeypatch):
    release, entered, finished = Event(), Event(), Event()
    calls = []
    started = monotonic()
    monkeypatch.setattr("app.orchestration.executor.monotonic",
                        lambda: 1.0 if entered.is_set() or monotonic() - started >= 3 else 0.0)

    def broken(_):
        calls.append("attempt")
        entered.set()
        assert release.wait(5)
        raise RuntimeError("late error")

    executor = ReadTaskExecutor(registry={"recommend.run": CapabilitySpec("recommend", broken)}, max_parallel_tasks=1)
    original = executor._execute_task

    def observe(*args):
        try:
            return original(*args)
        finally:
            finished.set()

    executor._execute_task = observe
    try:
        assert execute(executor, task(timeout_seconds=0.05, max_attempts=3)).status == "failed"
    finally:
        release.set()
        assert finished.wait(5)
    assert calls == ["attempt"]


def test_agent_and_nested_tool_have_independent_worker_capacity():
    def nested(_):
        return get_tool_pool(1).submit(lambda: {"response": "nested completed"}).result(timeout=1)

    executor = ReadTaskExecutor(registry={"recommend.run": CapabilitySpec("recommend", nested)}, max_parallel_tasks=1)
    assert execute(executor, task(timeout_seconds=2)).payload["response"] == "nested completed"
    assert executor.execute_wave([], {}, authorization="", session_history=[], memory_context_by_task={}) == {}


def test_wave_finishes_only_after_worker_capacity_is_released(monkeypatch):
    pool = get_tool_pool(1, namespace="agent")
    releasing, release, returned = Event(), Event(), Event()
    submitted, finish_handler = Event(), Event()
    original = pool._release
    original_submit = pool.submit

    def submit(handler):
        future = original_submit(handler)
        submitted.set()
        return future

    def delayed_release(operation_id):
        releasing.set()
        assert release.wait(5)
        original(operation_id)

    monkeypatch.setattr(pool, "_release", delayed_release)
    monkeypatch.setattr(pool, "submit", submit)

    def handler(_):
        assert finish_handler.wait(5)
        return {"response": "ok"}

    executor = ReadTaskExecutor(registry={"recommend.run": CapabilitySpec("recommend", handler)}, max_parallel_tasks=1)

    def wave():
        result = execute(executor, task(timeout_seconds=2))
        returned.set()
        return result

    with ThreadPoolExecutor(max_workers=1) as caller:
        first = caller.submit(wave)
        try:
            assert submitted.wait(1)
            finish_handler.set()
            assert releasing.wait(1)
            assert not returned.wait(0.05)
        finally:
            finish_handler.set()
            release.set()
        assert first.result(timeout=2).status == "succeeded"
        assert execute(executor, task(timeout_seconds=2)).status == "succeeded"


def make_service(tmp_path):
    return OrchestrationService(Settings(long_term_memory_enabled=False,
        orchestration_checkpoint_path=str(tmp_path / "parent.sqlite")))


def test_async_submissions_are_bounded_and_finished_futures_are_released(tmp_path):
    parent = make_service(tmp_path)
    entered, release = Event(), Event()
    calls, lock = [], Lock()

    def blocked(**kwargs):
        with lock:
            calls.append(kwargs["request_id"])
            if len(calls) == 4:
                entered.set()
        assert release.wait(5)
        return {"response": "done"}

    parent.turn = blocked
    kwargs = dict(user_id="7", session_id="s", authorization="", message="hello")
    try:
        for index in range(4):
            parent.submit(**kwargs, request_id=f"r{index}")
        assert entered.wait(5)
        # Identical in-flight requests still reuse the original run under load.
        assert parent.submit(**kwargs, request_id="r0")["execution_status"] == "running"
        with pytest.raises(HTTPException) as raised:
            parent.submit(**kwargs, request_id="overflow")
        assert raised.value.status_code == 503
        assert len(parent.futures) == 4 and len(parent.future_requests) == 4
    finally:
        release.set()
        parent.close()
    assert not parent.futures and not parent.future_requests


def test_immediately_completed_submission_is_cleaned_up(tmp_path, monkeypatch):
    parent = make_service(tmp_path)

    def complete(handler):
        future = Future()
        future.set_result({"response": "already finished"})
        return future

    monkeypatch.setattr(parent.pool, "submit", complete)
    try:
        parent.submit(user_id="7", session_id="s", authorization="", request_id="r", message="hello")
        assert not parent.futures and not parent.future_requests
    finally:
        parent.close()


@pytest.mark.parametrize("limit", [{"orchestration_max_tasks": 1}, {"orchestration_max_depth": 1}])
def test_replanned_graph_respects_configured_limits(limit):
    first = task()
    second = AgentTask(id="support", agent="support", capability="support.run", objective="rules", depends_on=[first.id])

    class Planner:
        def plan(self, message, history=None):
            return ExecutionPlan(run_id="run-12345678", goal="test", tasks=[first], confidence=1, reason="test", source="rules")

        def replan(self, plan, results):
            return plan.model_copy(update={"revision": 2, "tasks": [first, second], "source": "replan"})

    def broken(_):
        raise RuntimeError("unavailable")

    graph = build_food_graph(Settings(long_term_memory_enabled=False, orchestration_max_replans=1, **limit),
        InMemorySaver(), planner=Planner(), registry={"recommend.run": CapabilitySpec("recommend", broken),
        "support.run": CapabilitySpec("support", lambda _: {"response": "ok"})}, adapter=None)
    state = graph.invoke({"message": "test", "run_id": "run-12345678", "user_id": "1", "session_id": "s"},
        {"configurable": {"thread_id": "limit"}}, context={"authorization": "", "lease_check": lambda: None,
        "paused": lambda: False, "emit": lambda *args: None})
    assert state["output"]["execution_status"] == "failed"
    assert state["plan"]["revision"] == 1
    assert state["replan_attempts"] == 1
    assert list(state["results"]) == [first.id]
