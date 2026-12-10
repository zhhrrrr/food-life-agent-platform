from collections import Counter
from dataclasses import replace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.graph.route_examples import (
    MIN_EXAMPLES_PER_CAPABILITY,
    MIN_EXAMPLES_PER_INTENT,
    ROUTE_EXAMPLES,
    validate_route_examples,
)
from app.graph.semantic_router import SemanticRouteMatch, SemanticRouter
from app.llm.chat_model import ZHIPU_OPENAI_COMPATIBLE_BASE_URL, build_chat_model
from app.llm.embedding_model import (
    SILICONFLOW_OPENAI_COMPATIBLE_BASE_URL,
    build_embedding_model,
    resolve_embedding_model_options,
)
from app.main import app
from app.memory.session_memory import SessionContext, SessionMemoryService, SessionTurn
from app.orchestration.models import PlanDraft
from app.orchestration.plan_templates import PLAN_TEMPLATES, TaskTemplate
from app.orchestration.planner import DynamicPlanner
from app.orchestration.registry import CapabilitySpec
from app.orchestration.service import OrchestrationService
from evaluation.semantic_route_cases import SEMANTIC_ROUTE_EVALUATION_CASES


def test_semantic_route_corpus_has_production_coverage() -> None:
    validate_route_examples()
    intent_counts = Counter(example.intent for example in ROUTE_EXAMPLES)
    capability_counts = Counter(
        (example.intent, example.capability) for example in ROUTE_EXAMPLES
    )

    assert len(ROUTE_EXAMPLES) == 138
    assert intent_counts == {"recommend": 50, "trade": 49, "support": 39}
    assert all(count >= MIN_EXAMPLES_PER_INTENT for count in intent_counts.values())
    assert all(
        count >= MIN_EXAMPLES_PER_CAPABILITY for count in capability_counts.values()
    )
    assert {example.boundary for example in ROUTE_EXAMPLES if example.boundary} >= {
        "recommend_vs_trade",
        "trade_vs_support",
        "trade_action_vs_support_rule",
    }


def test_semantic_route_evaluation_set_is_balanced_and_independent() -> None:
    evaluation_counts = Counter(case.intent for case in SEMANTIC_ROUTE_EVALUATION_CASES)
    route_texts = {example.text.casefold() for example in ROUTE_EXAMPLES}
    evaluation_texts = [
        case.message.casefold() for case in SEMANTIC_ROUTE_EVALUATION_CASES
    ]

    assert len(SEMANTIC_ROUTE_EVALUATION_CASES) == 60
    assert evaluation_counts == {"recommend": 20, "trade": 20, "support": 20}
    assert len(evaluation_texts) == len(set(evaluation_texts))
    assert route_texts.isdisjoint(evaluation_texts)
    assert sum(bool(case.previous_user) for case in SEMANTIC_ROUTE_EVALUATION_CASES) >= 12


def test_zhipu_embedding_options_use_separate_key_and_compatible_url() -> None:
    options = resolve_embedding_model_options(
        Settings(
            semantic_router_enabled=True,
            embedding_provider="zhipu",
            embedding_model="embedding-3",
            embedding_api_key="embedding-test-key",
        )
    )

    assert options["model"] == "embedding-3"
    assert options["api_key"] == "embedding-test-key"
    assert options["base_url"] == ZHIPU_OPENAI_COMPATIBLE_BASE_URL
    assert options["check_embedding_ctx_length"] is False


def test_siliconflow_embedding_options_use_official_compatible_url() -> None:
    options = resolve_embedding_model_options(
        Settings(
            semantic_router_enabled=True,
            embedding_provider="siliconflow",
            embedding_model="BAAI/bge-m3",
            embedding_api_key="embedding-test-key",
        )
    )

    assert options["model"] == "BAAI/bge-m3"
    assert options["base_url"] == SILICONFLOW_OPENAI_COMPATIBLE_BASE_URL
    assert options["check_embedding_ctx_length"] is False


def test_llm_clients_are_reused_for_identical_configuration() -> None:
    chat_settings = Settings(
        llm_router_enabled=True,
        llm_model="cache-test-chat",
        llm_api_key="cache-test-key",
    )
    embedding_settings = Settings(
        embedding_model="cache-test-embedding",
        embedding_api_key="cache-test-key",
    )

    assert build_chat_model(chat_settings) is build_chat_model(chat_settings)
    assert build_embedding_model(embedding_settings) is build_embedding_model(
        embedding_settings
    )


class FakeEmbeddingModel:
    def __init__(self, query_vector: list[float]) -> None:
        self.query_vector = query_vector
        self.document_calls = 0
        self.queries: list[str] = []

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.document_calls += 1
        assert texts == [example.text for example in ROUTE_EXAMPLES]
        vectors = {
            "recommend": [1.0, 0.0, 0.0],
            "trade": [0.0, 1.0, 0.0],
            "support": [0.0, 0.0, 1.0],
        }
        return [vectors[example.intent] for example in ROUTE_EXAMPLES]

    def embed_query(self, text: str) -> list[float]:
        self.queries.append(text)
        return self.query_vector


def test_high_confidence_semantic_route_bypasses_llm_and_uses_session_context(monkeypatch):
    embeddings = FakeEmbeddingModel([0.0, 1.0, 0.0])
    monkeypatch.setattr("app.graph.semantic_router.build_embedding_model", lambda settings: embeddings)
    llm_calls = []

    def llm(**kwargs):
        llm_calls.append(kwargs)
        raise RuntimeError("LLM is unavailable")

    monkeypatch.setattr("app.orchestration.planner.invoke_structured_output", llm)
    planner = DynamicPlanner(Settings(semantic_router_enabled=True, llm_router_enabled=True))
    history = [SessionTurn(user="查询套餐12的价格", intent="trade")]
    first = planner.plan("那库存呢", history=history)
    second = planner.plan("还有优惠券吗", history=history)

    assert first.source == second.source == "semantic"
    assert "trade plan template" in first.reason
    assert first.confidence == 1.0
    assert [task.capability for task in first.tasks] == ["trade.query"]
    assert "查询套餐12的价格" in embeddings.queries[0]
    assert embeddings.document_calls == 1 and llm_calls == []


def test_semantic_planner_instantiates_predefined_nodes_and_dependencies(monkeypatch):
    embeddings = FakeEmbeddingModel([1.0, 0.0, 0.0])
    monkeypatch.setattr("app.graph.semantic_router.build_embedding_model", lambda settings: embeddings)
    template = replace(PLAN_TEMPLATES["recommend"], tasks=(
        TaskTemplate("candidates", "recommend", "recommend.run"),
        TaskTemplate("review", "recommend", "recommend.run", ("candidates",)),
    ))
    monkeypatch.setitem(PLAN_TEMPLATES, "recommend", template)
    planner = DynamicPlanner(Settings(semantic_router_enabled=True))

    first = planner.plan("推荐人均80元以内的双人餐")
    assert first.source == "semantic"
    assert [task.id for task in first.tasks] == ["candidates", "review"]
    assert first.tasks[1].depends_on == ["candidates"]
    assert all(task.objective == "推荐人均80元以内的双人餐" for task in first.tasks)

    first.tasks[1].depends_on.clear()
    second = planner.plan("推荐人均100元以内的双人餐")
    assert second.run_id != first.run_id
    assert second.tasks[1].objective == "推荐人均100元以内的双人餐"
    assert second.tasks[1].depends_on == ["candidates"]


@pytest.mark.parametrize("template_tasks", [
    None,
    (TaskTemplate("first", "recommend", "recommend.run", ("second",)),
     TaskTemplate("second", "recommend", "recommend.run", ("first",))),
    (TaskTemplate("unapproved", "trade", "trade.workflow"),),
])
def test_missing_or_unsafe_template_falls_back_to_llm(monkeypatch, template_tasks):
    embeddings = FakeEmbeddingModel([1.0, 0.0, 0.0])
    monkeypatch.setattr("app.graph.semantic_router.build_embedding_model", lambda settings: embeddings)
    if template_tasks is None:
        monkeypatch.delitem(PLAN_TEMPLATES, "recommend")
    else:
        template = replace(PLAN_TEMPLATES["recommend"], tasks=template_tasks)
        monkeypatch.setitem(PLAN_TEMPLATES, "recommend", template)

    def llm(**kwargs):
        return PlanDraft.model_validate({"tasks": [
            {"id": "fallback", "agent": "recommend", "capability": "recommend.run"},
        ]})

    monkeypatch.setattr("app.orchestration.planner.invoke_structured_output", llm)
    plan = DynamicPlanner(Settings(semantic_router_enabled=True, llm_router_enabled=True)).plan("推荐一家川菜馆")

    assert plan.source == "llm"
    assert [task.id for task in plan.tasks] == ["fallback"]


def test_semantic_capability_without_a_registered_template_falls_back_to_llm(monkeypatch):
    def match(*args, **kwargs):
        return SemanticRouteMatch(intent="recommend", score=0.95, margin=0.30,
                                  matched_example="推荐一家店", matched_capability="unregistered_read",
                                  accepted=True)

    def llm(**kwargs):
        return PlanDraft.model_validate({"tasks": [
            {"id": "fallback", "agent": "recommend", "capability": "recommend.run"},
        ]})

    monkeypatch.setattr(SemanticRouter, "match", match)
    monkeypatch.setattr("app.orchestration.planner.invoke_structured_output", llm)
    plan = DynamicPlanner(Settings(semantic_router_enabled=True, llm_router_enabled=True)).plan("推荐一家川菜馆")

    assert plan.source == "llm"
    assert [task.id for task in plan.tasks] == ["fallback"]


@pytest.mark.parametrize("query_vector", [[1.0, 1.0, 1.0], [1.0, 1.0, 0.0]])
def test_semantic_threshold_or_margin_miss_routes_to_llm(monkeypatch, query_vector):
    embeddings = FakeEmbeddingModel(query_vector)
    monkeypatch.setattr("app.graph.semantic_router.build_embedding_model", lambda settings: embeddings)
    message = "帮我找一家适合约会的餐厅"

    def llm(*, messages, **kwargs):
        assert embeddings.queries == [message]
        assert messages[-1] == ("human", message)
        return PlanDraft.model_validate({
            "tasks": [{"id": "recommend", "agent": "recommend", "capability": "recommend.run"}],
            "confidence": 0.93,
        })

    monkeypatch.setattr("app.orchestration.planner.invoke_structured_output", llm)
    plan = DynamicPlanner(Settings(semantic_router_enabled=True, llm_router_enabled=True,
                                   semantic_router_high_threshold=0.70)).plan(message)

    assert plan.source == "llm" and plan.confidence == 0.93


def test_embedding_and_llm_failures_fall_back_to_rules(monkeypatch):
    calls = []

    def embedding_unavailable(settings):
        calls.append("semantic")
        raise ConnectionError("embedding provider unavailable")

    def llm_unavailable(**kwargs):
        calls.append("llm")
        raise TimeoutError("LLM provider unavailable")

    monkeypatch.setattr("app.graph.semantic_router.build_embedding_model", embedding_unavailable)
    monkeypatch.setattr("app.orchestration.planner.invoke_structured_output", llm_unavailable)
    plan = DynamicPlanner(Settings(semantic_router_enabled=True, llm_router_enabled=True)).plan("推荐一家川菜馆")

    assert calls == ["semantic", "llm"]
    assert plan.source == "rules" and plan.tasks[0].agent == "recommend"


@pytest.mark.parametrize(("message", "trade_objective"), [
    ("先推荐一个双人套餐，再查库存", "查询候选套餐库存"),
    ("推荐一个双人套餐，可以用券吗？", "查询候选套餐可用优惠券"),
    ("推荐双人套餐并查一下还有货吗", "查询候选套餐库存"),
])
def test_single_intent_semantic_match_does_not_drop_other_requested_domains(monkeypatch, message, trade_objective):
    embeddings = FakeEmbeddingModel([1.0, 0.0, 0.0])
    monkeypatch.setattr("app.graph.semantic_router.build_embedding_model", lambda settings: embeddings)

    def llm(**kwargs):
        return PlanDraft.model_validate({"tasks": [
            {"id": "find", "agent": "recommend", "capability": "recommend.run", "objective": "推荐双人套餐"},
            {"id": "stock", "agent": "trade", "capability": "trade.query",
             "objective": trade_objective, "depends_on": ["find"]},
        ]})

    monkeypatch.setattr("app.orchestration.planner.invoke_structured_output", llm)
    plan = DynamicPlanner(Settings(semantic_router_enabled=True, llm_router_enabled=True)).plan(message)

    assert plan.source == "llm"
    assert [task.agent for task in plan.tasks] == ["recommend", "trade"]
    assert plan.tasks[1].depends_on == ["find"]


def test_high_semantic_trade_similarity_cannot_turn_purchase_into_read(monkeypatch):
    embeddings = FakeEmbeddingModel([0.0, 1.0, 0.0])
    monkeypatch.setattr("app.graph.semantic_router.build_embedding_model", lambda settings: embeddings)
    plan = DynamicPlanner(Settings(semantic_router_enabled=True, llm_router_enabled=False)).plan(
        "帮我下单套餐42，数量1")

    assert plan.source == "rules"
    assert [task.capability for task in plan.tasks] == ["trade.workflow"]
    assert plan.tasks[0].trade_intent.package_id == 42


def test_semantic_match_reaches_dag_with_grounded_trade_parameters(tmp_path, monkeypatch):
    embeddings = FakeEmbeddingModel([0.0, 1.0, 0.0])
    monkeypatch.setattr("app.graph.semantic_router.build_embedding_model", lambda settings: embeddings)
    settings = Settings(semantic_router_enabled=True, orchestration_checkpoint_path=str(tmp_path / "routing.sqlite"))

    def trade_query(state):
        assert state["trade_intent"]["query_kind"] == "payment"
        assert state["trade_intent"]["pay_order_no"] == "PAY7"
        return {"response": "已查询支付状态"}

    service = OrchestrationService(settings, registry={"trade.query": CapabilitySpec("trade", trade_query)})
    try:
        result = service.turn(user_id="7", session_id="s", authorization="Bearer token",
                              request_id="r", message="查询支付单PAY7")
        assert result["router_source"] == "semantic"
        assert result["execution_status"] == "completed"
        assert result["response"] == "已查询支付状态"
        snapshot = service.graph.get_state(service.config("7", result["run_id"], "s"))
        assert "trade plan template" in snapshot.values["plan"]["reason"]
    finally:
        service.close()


def test_semantic_recommendation_uses_template_with_resolved_reference_and_current_budget(tmp_path, monkeypatch):
    embeddings = FakeEmbeddingModel([1.0, 0.0, 0.0])
    monkeypatch.setattr("app.graph.semantic_router.build_embedding_model", lambda settings: embeddings)
    settings = Settings(semantic_router_enabled=True, orchestration_checkpoint_path=str(tmp_path / "template.sqlite"))
    message = "推荐这家店人均80元以内的双人套餐"
    history = [SessionTurn(user="推荐一家餐厅", assistant="餐厅A，商家ID：7", intent="recommend")]

    def recommend(state):
        assert state["message"].startswith(message)
        assert "商家ID：7" in state["message"]
        return {"response": "已处理推荐"}

    service = OrchestrationService(settings, registry={"recommend.run": CapabilitySpec("recommend", recommend)})
    try:
        result = service.turn(user_id="7", session_id="s", authorization="", request_id="r",
                              message=message, session_history=history)
        assert result["router_source"] == "semantic"
        assert result["execution_status"] == "completed"
        snapshot = service.graph.get_state(service.config("7", result["run_id"], "s"))
        assert snapshot.values["resolved_entities"] == {"shop": "7"}
        assert "recommend plan template" in snapshot.values["plan"]["reason"]
    finally:
        service.close()


def test_semantic_router_scores_margin_uses_memory_and_caches_examples() -> None:
    embeddings = FakeEmbeddingModel([0.0, 0.99, 0.1])
    router = SemanticRouter(
        settings=Settings(
            semantic_router_enabled=True,
            semantic_router_high_threshold=0.8,
            semantic_router_min_margin=0.05,
        ),
        embedding_model=embeddings,
    )
    history = [
        SessionTurn(
            user="\u67e5\u8be2\u5957\u9910 12 \u7684\u4ef7\u683c",
            intent="trade",
        )
    ]

    first = router.match("\u90a3\u5e93\u5b58\u5462", history)
    second = router.match("\u8fd8\u6709\u4f18\u60e0\u5238\u5417", history)

    assert first is not None
    assert first.intent == "trade"
    assert first.accepted is True
    assert first.margin > 0.8
    assert second is not None
    assert embeddings.document_calls == 1
    assert "\u67e5\u8be2\u5957\u9910 12 \u7684\u4ef7\u683c" in embeddings.queries[0]
    assert "\u90a3\u5e93\u5b58\u5462" in embeddings.queries[0]


def test_semantic_router_rejects_ambiguous_margin() -> None:
    router = SemanticRouter(
        settings=Settings(
            semantic_router_enabled=True,
            semantic_router_high_threshold=0.7,
            semantic_router_min_margin=0.05,
        ),
        embedding_model=FakeEmbeddingModel([1.0, 1.0, 0.0]),
    )

    result = router.match("\u8fd9\u4e2a\u600e\u4e48\u6837", [])

    assert result is not None
    assert result.score > 0.7
    assert result.margin == 0.0
    assert result.accepted is False


def test_semantic_router_failure_enters_cooldown() -> None:
    class BrokenEmbeddings:
        def __init__(self) -> None:
            self.calls = 0

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            raise RuntimeError("embedding unavailable")

    embeddings = BrokenEmbeddings()
    router = SemanticRouter(
        settings=Settings(
            semantic_router_enabled=True,
            semantic_router_failure_cooldown_seconds=30,
        ),
        embedding_model=embeddings,
    )

    assert router.match("\u63a8\u8350\u5ddd\u83dc", []) is None
    assert router.match("\u67e5\u8be2\u8ba2\u5355", []) is None
    assert embeddings.calls == 1


class FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.expirations: dict[str, int] = {}

    def get(self, key: str) -> str | None:
        return self.values.get(key)

    def setex(self, key: str, ttl: int, value: str) -> None:
        self.values[key] = value
        self.expirations[key] = ttl


def test_session_memory_cache_is_bounded_and_expiring() -> None:
    redis_client = FakeRedis()
    memory = SessionMemoryService(
        settings=Settings(
            session_memory_enabled=True,
            session_memory_max_turns=2,
            session_memory_ttl_seconds=120,
        ),
        redis_client=redis_client,
    )

    for index in range(3):
        memory.append(
            "session-1",
            user=f"question-{index}",
            assistant=f"answer-{index}",
            intent="trade",
            run_id=f"run-{index}",
        )

    context, status = memory.load("session-1")

    assert status == "cache"
    assert [turn.user for turn in context.turns] == ["question-1", "question-2"]
    assert redis_client.expirations["food-agent-api:session:anonymous:session-1"] == 120


def test_redis_memory_failure_skips_follow_up_calls_during_cooldown() -> None:
    class BrokenRedis:
        def __init__(self) -> None:
            self.calls = 0

        def get(self, key: str) -> str | None:
            self.calls += 1
            raise RuntimeError("redis unavailable")

    redis_client = BrokenRedis()
    memory = SessionMemoryService(
        settings=Settings(session_memory_enabled=True),
        redis_client=redis_client,
    )

    assert memory.load("session-1")[1] == "empty"
    assert memory.load("session-1")[1] == "empty"
    assert redis_client.calls == 1


def test_chat_api_loads_and_appends_session_memory(monkeypatch) -> None:
    class TrackingMemory:
        def __init__(self) -> None:
            self.appended: list[tuple[str, str, str, str]] = []

        settings = Settings(session_memory_max_turns=8)

        def load(self, session_id: str, **kwargs: Any) -> tuple[SessionContext, str]:
            assert session_id == "session-1"
            return SessionContext(session_id=session_id, turns=[SessionTurn(user="\u67e5\u8be2\u8ba2\u5355 12345", assistant="订单ID：12345，查询成功", intent="trade")]), "cache"

        def append(
            self,
            session_id: str,
            *,
            user: str,
            assistant: str,
            intent: str,
            run_id: str,
            **kwargs: Any,
        ) -> str:
            self.appended.append((session_id, user, assistant, intent))
            return "durable"

    memory = TrackingMemory()
    monkeypatch.setattr("app.api.chat.session_memory", memory)

    response = TestClient(app).post(
        "/api/agent/chat",
        json={"message": "\u90a3\u8fd9\u4e2a\u5462", "session_id": "session-1"},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["session_id"] == "session-1"
    assert payload["intent"] == "trade"
    assert payload["router_source"] == "rules"
    assert memory.appended[0][0:2] == ("session-1", "\u90a3\u8fd9\u4e2a\u5462")
    assert memory.appended[0][3] == "trade"


def test_rule_fallback_does_not_let_old_topic_override_explicit_new_query() -> None:
    plan = DynamicPlanner(settings=Settings(llm_router_enabled=False)).plan(
        "\u63a8\u8350\u4e00\u5bb6\u5ddd\u83dc\u9986",
        history=[
            SessionTurn(
                user="\u9000\u6b3e\u89c4\u5219\u662f\u4ec0\u4e48",
                intent="support",
            )
        ],
    )

    assert plan.tasks[0].agent == "recommend"
    assert plan.source == "rules"
