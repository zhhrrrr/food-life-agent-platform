from __future__ import annotations

from time import sleep

from app.core.config import Settings
from langgraph.checkpoint.memory import InMemorySaver

from app.agents.support_agent import support_agent_node
from app.graph.food_graph import build_food_graph, execution_view
from app.memory.long_term_memory import LongTermMemoryService
from app.memory.session_memory import AgentMemoryClient, SessionTurn
from app.orchestration.models import AgentTask, ExecutionPlan, PlanDraft
from app.orchestration.planner import DynamicPlanner
from app.orchestration.registry import CapabilitySpec
from app.orchestration.service import OrchestrationService
from app.orchestration.trade_adapter import TradeWorkflowAdapter
from app.orchestration.validator import PlanValidationError, validate_plan
from app.trade.intent import TradeIntent


def _plan(*tasks: AgentTask, revision: int = 1) -> ExecutionPlan:
    return ExecutionPlan(
        run_id="run-12345678",
        revision=revision,
        goal="test dynamic DAG",
        tasks=list(tasks),
        confidence=0.9,
        reason="test",
        source="rules" if revision == 1 else "replan",
    )


def _execute_read_plan(plan, registry, *, max_replans=0, replanner=None, authorization="", adapter=None):
    """Exercise the same scheduler as HTTP runs, with in-memory checkpoints."""
    class FixedPlanner:
        def plan(self, message, history=None):
            return plan

        def replan(self, current, results):
            return replanner(current, results) if replanner else None

    graph = build_food_graph(
        Settings(long_term_memory_enabled=bool(authorization), orchestration_max_replans=max_replans),
        InMemorySaver(), planner=FixedPlanner(), registry=registry, adapter=adapter,
    )
    state = graph.invoke(
        {"message": plan.goal, "run_id": plan.run_id, "user_id": "1", "session_id": "test"},
        {"configurable": {"thread_id": plan.run_id}},
        context={"authorization": authorization, "lease_check": lambda: None,
                 "paused": lambda: False, "emit": lambda kind, payload: None},
    )
    return execution_view(state)


def test_rules_planner_builds_recommend_then_trade_dag() -> None:
    planner = DynamicPlanner(settings=Settings(llm_router_enabled=False))

    plan = planner.plan("推荐一个双人套餐，再查询实时库存")

    assert [task.agent for task in plan.tasks] == ["recommend", "trade"]
    assert plan.tasks[1].depends_on == ["recommend_candidates"]
    assert plan.source == "rules"


def test_planning_reads_profile_once_and_same_agent_tasks_recall_separate_events(monkeypatch) -> None:
    calls = []
    message = "Compare two-person Sichuan and Cantonese dinner options under 120 yuan."
    objectives = {
        "sichuan": "Find Sichuan dinner options for two under 120 yuan",
        "cantonese": "Find Cantonese dinner options for two under 120 yuan",
    }

    def load_profile(self, authorization):
        calls.append("profile")
        return [
            {"memoryKey": "allergy", "valueJson": '{"values":["peanuts"]}'},
            {"memoryKey": "budget", "valueJson": '{"max_yuan":80,"budget_type":"total"}'},
        ]

    def draft(*, messages, **kwargs):
        calls.append("plan")
        context = "\n".join(content for _, content in messages[:-1])
        has_context = "peanuts" in context and "Dinner for two" in context
        return PlanDraft.model_validate({"tasks": [
            {"id": key, "agent": "recommend", "capability": "recommend.run",
             "objective": objective + (" excluding peanuts" if has_context else "")}
            for key, objective in objectives.items()
        ]})

    def events(self, authorization, *, query="", ids=None):
        calls.append(query)
        return [{"eventId": key, "eventType": "visit", "content": objective}
                for key, objective in objectives.items() if query.startswith(objective)]

    def recommend(state):
        context = state["memory_context"]
        return {"response": state["message"], "memory_ids": [item["event_id"] for item in context["events"]],
                "allergy": context["profile"]["allergy"], "split_recommendations": state["split_recommendations"]}

    monkeypatch.setattr(AgentMemoryClient, "load_profile", load_profile)
    monkeypatch.setattr(AgentMemoryClient, "events", events)
    monkeypatch.setattr("app.orchestration.planner.invoke_structured_output", draft)
    monkeypatch.setattr("app.memory.long_term_memory.RagEmbeddingService.embed_query", lambda self, text: [1.0])
    monkeypatch.setattr("app.memory.long_term_memory.UserMemoryVectorStore.search", lambda *args, **kwargs: [])
    settings = Settings(long_term_memory_enabled=True, llm_router_enabled=True)
    graph = build_food_graph(settings, InMemorySaver(), planner=DynamicPlanner(settings),
                            registry={"recommend.run": CapabilitySpec("recommend", recommend)}, adapter=None)
    state = graph.invoke(
        {"message": message, "run_id": "run-memory", "user_id": "7", "session_id": "test",
         "session_history": [SessionTurn(user="Dinner for two", assistant="Any cuisines?").model_dump()]},
        {"configurable": {"thread_id": "run-memory"}},
        context={"authorization": "Bearer token", "lease_check": lambda: None,
                 "paused": lambda: False, "emit": lambda kind, payload: None},
    )
    assert calls == ["profile", "plan", *(objective + " excluding peanuts" for objective in objectives.values())]
    assert state["plan"]["goal"] == message
    for key, objective in objectives.items():
        payload = state["results"][key]["payload"]
        assert payload["response"] == objective + " excluding peanuts"
        assert payload["memory_ids"] == [key]
        assert payload["allergy"] == ["peanuts"]
        assert payload["split_recommendations"] is True


def test_rules_planner_builds_trade_then_support_dag() -> None:
    planner = DynamicPlanner(settings=Settings(llm_router_enabled=False))

    plan = planner.plan("订单123为什么不能退款，退款规则是什么")

    assert [task.agent for task in plan.tasks] == ["support", "trade"] or [
        task.agent for task in plan.tasks
    ] == ["trade", "support"]
    task_by_agent = {task.agent: task for task in plan.tasks}
    assert task_by_agent["support"].depends_on == ["trade_facts"]


def test_rules_planner_does_not_query_trade_for_generic_status_meaning() -> None:
    planner = DynamicPlanner(settings=Settings(llm_router_enabled=False))

    plan = planner.plan("待使用订单状态是什么意思")

    assert [task.agent for task in plan.tasks] == ["support"]


def test_rules_planner_routes_current_order_query_to_trade() -> None:
    planner = DynamicPlanner(settings=Settings(llm_router_enabled=False))

    plan = planner.plan("查询我的订单进度")

    assert [task.agent for task in plan.tasks] == ["trade"]


def test_llm_planner_normalizes_draft_before_strict_validation() -> None:
    class StructuredModel:
        def invoke(self, messages: list[tuple[str, str]]) -> dict[str, object]:
            assert messages[-1][0] == "human"
            return {
                "confidence": 0.91,
                "reason": "recommendation requires real-time verification",
                "tasks": [
                    {
                        "id": "1",
                        "agent": "recommend",
                        "capability": "retrieve",
                        "dependencies": [],
                        "required": ["budget"],
                    },
                    {
                        "id": "2",
                        "agent": "trade",
                        "capability": "query",
                        "dependencies": ["1"],
                        "required": ["package_id"],
                    },
                ],
            }

    class ChatModel:
        def with_structured_output(
            self, schema: object, **kwargs: object
        ) -> StructuredModel:
            return StructuredModel()

    planner = DynamicPlanner(
        settings=Settings(llm_router_enabled=True),
        chat_model=ChatModel(),
    )

    plan = planner.plan("推荐一个双人套餐，再查询实时库存")

    assert plan.source == "llm"
    assert [task.id for task in plan.tasks] == ["recommend_1", "trade_2"]
    assert [task.capability for task in plan.tasks] == [
        "recommend.run",
        "trade.query",
    ]
    assert plan.tasks[1].depends_on == ["recommend_1"]
    assert all(task.required is True for task in plan.tasks)


def test_unrelated_request_routes_to_general_agent() -> None:
    planner = DynamicPlanner(settings=Settings(llm_router_enabled=False))

    plan = planner.plan("你好，你能做什么")

    assert len(plan.tasks) == 1
    assert plan.tasks[0].agent == "general"
    assert plan.tasks[0].capability == "general.respond"


def test_plan_validator_rejects_cycles_and_cross_agent_capabilities() -> None:
    cyclic = _plan(
        AgentTask(
            id="first",
            agent="recommend",
            capability="recommend.run",
            objective="first",
            depends_on=["second"],
        ),
        AgentTask(
            id="second",
            agent="support",
            capability="support.run",
            objective="second",
            depends_on=["first"],
        ),
    )
    try:
        validate_plan(cyclic)
    except PlanValidationError as exc:
        assert "cycle" in str(exc)
    else:
        raise AssertionError("cyclic plan must be rejected")

    mismatched = _plan(
        AgentTask(
            id="wrong",
            agent="trade",
            capability="recommend.run",
            objective="wrong capability",
        )
    )
    try:
        validate_plan(mismatched)
    except PlanValidationError as exc:
        assert "does not belong" in str(exc)
    else:
        raise AssertionError("cross-agent capability must be rejected")


def test_executor_passes_upstream_artifact_to_dependent_agent() -> None:
    received_messages: list[str] = []
    received_artifacts: list[dict[str, object]] = []

    def recommend_worker(state: dict[str, object]) -> dict[str, object]:
        return {
            "response": "candidate",
            "references": [
                {"id": "package-42", "source": "food_package_index"}
            ],
        }

    def trade_worker(state: dict[str, object]) -> dict[str, object]:
        received_messages.append(str(state["message"]))
        received_artifacts.append(dict(state["upstream_artifacts"]))
        return {"response": "stock=8", "references": []}

    registry = {
        "recommend.run": CapabilitySpec("recommend", recommend_worker),
        "trade.query": CapabilitySpec("trade", trade_worker),
    }
    plan = _plan(
        AgentTask(
            id="recommend",
            agent="recommend",
            capability="recommend.run",
            objective="recommend a package",
        ),
        AgentTask(
            id="trade",
            agent="trade",
            capability="trade.query",
            objective="verify stock",
            depends_on=["recommend"],
        ),
    )

    result = _execute_read_plan(plan, registry)

    assert result["execution_status"] == "completed"
    assert received_messages == ["verify stock"]
    assert received_artifacts[0]["recommend"]["package_ids"] == [42]
    assert result["task_results"][0]["artifact"]["package_ids"] == [42]
    assert [item["status"] for item in result["task_results"]] == [
        "succeeded",
        "succeeded",
    ]


def test_executor_skips_dependents_after_required_failure() -> None:
    downstream_calls = 0

    def broken_worker(state: dict[str, object]) -> dict[str, object]:
        raise RuntimeError("unavailable")

    def downstream_worker(state: dict[str, object]) -> dict[str, object]:
        nonlocal downstream_calls
        downstream_calls += 1
        return {"response": "must not run"}

    registry = {
        "recommend.run": CapabilitySpec("recommend", broken_worker),
        "trade.query": CapabilitySpec("trade", downstream_worker),
    }
    plan = _plan(
        AgentTask(
            id="recommend",
            agent="recommend",
            capability="recommend.run",
            objective="recommend",
        ),
        AgentTask(
            id="trade",
            agent="trade",
            capability="trade.query",
            objective="query",
            depends_on=["recommend"],
        ),
    )

    result = _execute_read_plan(plan, registry)

    assert result["execution_status"] == "failed"
    assert downstream_calls == 0
    assert [item["status"] for item in result["task_results"]] == ["failed", "skipped"]


def test_executor_applies_each_task_timeout_independently() -> None:
    def short_timeout_worker(state: dict[str, object]) -> dict[str, object]:
        sleep(0.05)
        return {"response": "too late"}

    def healthy_worker(state: dict[str, object]) -> dict[str, object]:
        sleep(0.06)
        return {"response": "completed"}

    registry = {
        "recommend.run": CapabilitySpec("recommend", short_timeout_worker),
        "trade.query": CapabilitySpec("trade", healthy_worker),
    }
    plan = _plan(
        AgentTask(
            id="short",
            agent="recommend",
            capability="recommend.run",
            objective="must time out",
            timeout_seconds=0.01,
        ),
        AgentTask(
            id="healthy",
            agent="trade",
            capability="trade.query",
            objective="must complete",
            timeout_seconds=0.2,
        ),
    )

    result = _execute_read_plan(plan, registry)

    assert [item["status"] for item in result["task_results"]] == ["failed", "succeeded"]
    assert "timed out" in result["task_results"][0]["error"]
    assert result["execution_status"] == "partial"


def test_executor_applies_one_bounded_replan() -> None:
    calls = {"broken": 0, "replacement": 0}

    def broken_worker(state: dict[str, object]) -> dict[str, object]:
        calls["broken"] += 1
        raise RuntimeError("failed")

    def replacement_worker(state: dict[str, object]) -> dict[str, object]:
        calls["replacement"] += 1
        return {"response": "recovered"}

    registry = {
        "recommend.run": CapabilitySpec("recommend", broken_worker),
        "general.respond": CapabilitySpec("general", replacement_worker),
    }
    initial = _plan(
        AgentTask(
            id="broken",
            agent="recommend",
            capability="recommend.run",
            objective="broken",
        )
    )

    def replan(plan: ExecutionPlan, results: list[object]) -> ExecutionPlan:
        return _plan(
            AgentTask(
                id="replacement",
                agent="general",
                capability="general.respond",
                objective="recover",
            ),
            revision=2,
        )

    result = _execute_read_plan(initial, registry, max_replans=1, replanner=replan)

    assert result["execution_status"] == "completed"
    assert result["plan_revision"] == 2
    assert result["replan_count"] == 1
    assert calls == {"broken": 1, "replacement": 1}


def test_skipped_required_descendants_do_not_trigger_replan_for_optional_failure():
    optional = AgentTask(id="source", agent="recommend", capability="recommend.run", objective="optional", required=False)
    middle = AgentTask(id="middle", agent="support", capability="support.run", objective="policy", depends_on=["source"])
    downstream = AgentTask(id="last", agent="trade", capability="trade.query", objective="facts", depends_on=["middle"])
    replan_calls = []

    def fail(_):
        raise ValueError("invalid lookup")

    def unexpected(*_):
        raise AssertionError("a skipped branch must not be executed or trigger Replan")

    def replan(plan, _):
        replan_calls.append(plan.revision)
        return None

    result = _execute_read_plan(_plan(downstream, middle, optional), {
        "recommend.run": CapabilitySpec("recommend", fail),
        "support.run": CapabilitySpec("support", unexpected),
        "trade.query": CapabilitySpec("trade", unexpected),
    }, max_replans=1, replanner=replan)

    assert replan_calls == []
    assert [(entry["status"], entry["attempts"]) for entry in result["task_results"]] == [
        ("skipped", 0), ("skipped", 0), ("failed", 1),
    ]


def test_replan_waits_for_later_read_wave_and_persists_successful_artifact(tmp_path, monkeypatch):
    broken = AgentTask(id="broken", agent="support", capability="support.run", objective="unavailable")
    successful = AgentTask(id="candidate", agent="recommend", capability="recommend.run", objective="find package")
    calls = []

    class Planner:
        def plan(self, message, history=None):
            return _plan(broken, successful)

        def replan(self, plan, results):
            calls.append("replan")
            assert {result.task_id: result.attempts for result in results} == {"broken": 3, "candidate": 1}
            repaired = broken.model_copy(update={"objective": "recover", "depends_on": [successful.id]})
            return plan.model_copy(update={"revision": 2, "tasks": [successful, repaired]})

    def support(state):
        calls.append(state["message"])
        if state["message"] == "unavailable":
            raise ConnectionError("temporarily unavailable")
        assert state["upstream_artifacts"]["candidate"]["package_ids"] == [42]
        return {"response": "recovered"}

    def recommend(_):
        calls.append("recommend")
        return {"response": "candidate", "references": [{"id": "package-42"}]}

    monkeypatch.setattr("app.orchestration.executor.sleep", lambda _: None)
    settings = Settings(orchestration_checkpoint_path=str(tmp_path / "runtime.sqlite"),
                        orchestration_max_parallel_tasks=1)
    registry = {"support.run": CapabilitySpec("support", support),
                "recommend.run": CapabilitySpec("recommend", recommend)}
    service = OrchestrationService(settings, planner=Planner(), registry=registry)
    try:
        result = service.turn(user_id="7", session_id="s", authorization="", request_id="r", message="test")
        assert result["execution_status"] == "completed"
    finally:
        service.close()

    restored = OrchestrationService(settings, planner=Planner(), registry=registry)
    try:
        config = restored.config("7", result["run_id"], "s")
        snapshot = restored.graph.get_state(config).values
        assert snapshot["plan"]["revision"] == 2
        assert snapshot["results"]["candidate"]["artifact"]["package_ids"] == [42]
        assert snapshot["replan_attempts"] == 1
        assert calls == ["unavailable", "unavailable", "unavailable", "recommend", "replan", "recover"]
    finally:
        restored.close()


def test_dag_with_trade_write_is_excluded_from_replan():
    read = AgentTask(id="read", agent="support", capability="support.run", objective="policy")
    write = AgentTask(id="buy", agent="trade", capability="trade.workflow", objective="purchase",
                      trade_intent=TradeIntent(action="create"), depends_on=["read"])
    replan_calls = []

    def failed(_):
        raise ValueError("invalid policy target")

    def forbidden(_):
        raise AssertionError("trade writes cannot enter the worker")

    def replan(plan, _):
        replan_calls.append(plan.revision)
        return None

    result = _execute_read_plan(_plan(read, write), {
        "support.run": CapabilitySpec("support", failed),
        "trade.workflow": CapabilitySpec("trade", forbidden, execution="workflow"),
    }, max_replans=1, replanner=replan, authorization="Bearer token")

    assert replan_calls == []
    assert [item["status"] for item in result["task_results"]] == ["failed", "skipped"]
    assert result["replan_count"] == 0


def test_replan_rejects_trade_write_proposed_for_a_failed_read():
    read = AgentTask(id="read", agent="support", capability="support.run", objective="policy")
    write = AgentTask(id="buy", agent="trade", capability="trade.workflow", objective="purchase",
                      trade_intent=TradeIntent(action="create"))
    revisions = []

    def propose_write(plan, _):
        revisions.append(plan.revision)
        return plan.model_copy(update={"revision": 2, "tasks": [write]})

    def failed(_):
        raise ValueError("invalid policy target")

    def forbidden(_):
        raise AssertionError("trade write entered the generic worker")

    result = _execute_read_plan(_plan(read), {
        "support.run": CapabilitySpec("support", failed),
        "trade.workflow": CapabilitySpec("trade", forbidden, execution="workflow"),
    }, max_replans=1, replanner=propose_write, authorization="Bearer token")

    assert revisions == [1]
    assert result["plan_revision"] == 1 and result["execution_status"] == "failed"
    assert [item["task_id"] for item in result["task_results"]] == ["read"]


def test_read_plan_input_error_is_settled_before_replan():
    producer = AgentTask(id="candidate", agent="recommend", capability="recommend.run", objective="find package")
    advice = AgentTask(id="advise", agent="trade", capability="trade.advise", objective="compare options",
                       trade_intent=TradeIntent(action="advise", package_id=7),
                       depends_on=["candidate"], input_refs={"package_id": "candidate.package_ids"})
    attempts_at_replan = []

    def inspect_failure(plan, results):
        attempts_at_replan.extend(result.attempts for result in results if result.task_id == "advise")
        return None

    def forbidden(_):
        raise AssertionError("conflicting input reached the handler")

    result = _execute_read_plan(_plan(producer, advice), {
        "recommend.run": CapabilitySpec("recommend", lambda _: {
            "response": "candidate", "references": [{"id": "package-42"}]}),
        "trade.advise": CapabilitySpec("trade", forbidden),
    }, max_replans=1, replanner=inspect_failure, adapter=TradeWorkflowAdapter(Settings()))

    assert attempts_at_replan == [0]
    assert [item["status"] for item in result["task_results"]] == ["succeeded", "failed"]


def test_waiting_for_read_input_does_not_block_an_independent_ready_task():
    advice = AgentTask(id="advise", agent="trade", capability="trade.advise", objective="compare options",
                       trade_intent=TradeIntent(action="advise"))
    recommendation = AgentTask(id="candidate", agent="recommend", capability="recommend.run", objective="find package")

    class Planner:
        def plan(self, message, history=None):
            return _plan(advice, recommendation)

    def forbidden(_):
        raise AssertionError("the advice task still needs a package ID")

    settings = Settings(orchestration_max_parallel_tasks=1)
    graph = build_food_graph(settings, InMemorySaver(), planner=Planner(), adapter=TradeWorkflowAdapter(settings),
                            registry={"trade.advise": CapabilitySpec("trade", forbidden),
                                      "recommend.run": CapabilitySpec("recommend", lambda _: {"response": "ok"})})
    state = graph.invoke(
        {"message": "test", "run_id": "wait-test", "user_id": "7", "session_id": "s"},
        {"configurable": {"thread_id": "wait-test"}},
        context={"authorization": "", "lease_check": lambda: None,
                 "paused": lambda: False, "emit": lambda *args: None},
    )

    assert state["waiting"]["task_id"] == "advise"
    assert state["results"]["candidate"]["status"] == "succeeded"


def test_replan_retrieves_memory_for_changed_task_objective(monkeypatch) -> None:
    task = AgentTask(id="recommend", agent="recommend", capability="recommend.run", objective="Find a shop")
    initial = _plan(task)

    def event_context(self, message, user_id, authorization):
        return [{"content": f"memory for {message}"}]

    def worker(state):
        if state["message"] == "Find a shop":
            raise RuntimeError("search unavailable")
        return {"response": state["memory_context"]["events"][0]["content"]}

    def replan(plan, results):
        return _plan(task.model_copy(update={"objective": "Find a package"}), revision=2)

    monkeypatch.setattr(AgentMemoryClient, "load_profile", lambda *args: [])
    monkeypatch.setattr(LongTermMemoryService, "_event_context", event_context)
    result = _execute_read_plan(
        initial, {"recommend.run": CapabilitySpec("recommend", worker)},
        max_replans=1, replanner=replan, authorization="Bearer token",
    )

    assert result["execution_status"] == "completed"
    assert result["response"] == "memory for Find a package"


def test_support_task_recalls_history_when_planner_paraphrases_request(monkeypatch) -> None:
    task = AgentTask(id="recall", agent="support", capability="support.run", objective="回顾已保存的饮食限制")
    plan = _plan(task).model_copy(update={"goal": "还记得我的忌口吗？"})

    def event_context(self, query, user_id, authorization, *, include_preferences=False):
        return [{"content": "用户不吃香菜"}] if query == task.objective and include_preferences else []

    monkeypatch.setattr(AgentMemoryClient, "load_profile", lambda *args: [])
    monkeypatch.setattr(LongTermMemoryService, "_event_context", event_context)
    result = _execute_read_plan(plan, {"support.run": CapabilitySpec("support", support_agent_node)},
                                authorization="Bearer token")

    assert result["rag_mode"] == "support_memory"
    assert "用户不吃香菜" in result["response"]
