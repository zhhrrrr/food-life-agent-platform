import asyncio
import logging
from threading import Event
from time import monotonic

import httpx
import pytest

from app.agents import general_agent
from app.core.config import Settings
from app.graph.route_examples import ROUTE_EXAMPLES
from app.graph.semantic_router import SemanticRouter
from app.orchestration.planner import DynamicPlanner
from app.rag import chain_models
from app.rag.embedding import RagEmbeddingService
from app.rag.reranker import RagReranker
from app.rag.retriever import RagRetriever
from app.recommend.chain import RecommendChain
from app.search.schemas import SearchHit
from app.support.chain import SupportChain
from app.tools.budget import ToolBudgetExceeded, tool_deadline
from app.tools.models import ToolCall, ToolContext
from app.tools.trade_tools import build_trade_tool_registry
from app.trade import intent, tool_selector
from app.trade.gateway_client import GatewayQueryResult


class AsyncModel:
    def __init__(self, replies):
        self.replies = iter(replies)

    def with_structured_output(self, schema, **kwargs):
        return self

    async def ainvoke(self, messages):
        await asyncio.sleep(0)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_async_grounded_answer_rejects_unknown_references():
    result = asyncio.run(chain_models.ainvoke_grounded_answer(
        settings=Settings(llm_router_enabled=True),
        messages=[("human", "What is the refund window?")],
        fallback_answer="Refunds must be requested within 7 days.",
        reference_ids=["rule-1"], operation="test", logger=logging.getLogger(__name__),
        chat_model=AsyncModel([{"answer": "Unknown rule", "used_reference_ids": ["rule-9"]}]),
    ))
    assert result.used_fallback
    assert result.answer.used_reference_ids == ["rule-1"]


def test_async_support_rewrites_retrieves_reranks_and_grounds_answer():
    class Search:
        def search_many(self, indices, query, **kwargs):
            assert query == "refund window"
            assert len(indices) == 1
            return [SearchHit(id="rule-1", title="Refunds", source="rules", content="7 days", score=1)]

    class Milvus:
        def search_many(self, collections, query_vector, **kwargs):
            assert query_vector == [1.0, 0.0]
            return []

    class Embeddings:
        async def aembed_query(self, query):
            assert query == "refund window\nRefunds?"
            return [1.0, 0.0]

    async def handler(request):
        assert request.url.path.endswith("/rerank")
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.9}]})

    settings = Settings(
        llm_router_enabled=True, rag_embedding_dimensions=2, rag_rerank_enabled=True,
        rag_rerank_api_key="test",
    )

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            retriever = RagRetriever(
                settings, search_service=Search(), vector_service=Milvus(),
                embedding_service=RagEmbeddingService(settings, model=Embeddings()),
                reranker=RagReranker(settings, async_http_client=client),
            )
            return await SupportChain(settings, retriever=retriever, chat_model=AsyncModel([
                {"search_query": "refund window", "capabilities": ["refund_rule"], "reason": "refunds"},
                {"answer": "You have 7 days to request a refund.", "used_reference_ids": ["rule-1"]},
            ])).arun("Refunds?")

    result = asyncio.run(run())
    assert result.rag_mode == "support_agent_bm25_rerank_llm"
    assert result.response == "You have 7 days to request a refund."
    assert [reference["id"] for reference in result.references] == ["rule-1"]


def test_async_trade_intent_preserves_explicit_ids():
    result = asyncio.run(intent.aparse_intent(
        "查询订单 42", {}, Settings(llm_router_enabled=True),
        chat_model=AsyncModel([{"action": "refund", "order_id": 99}]),
    ))
    assert result.order_id == 42
    assert result.action == "query"


def test_async_planner_retries_invalid_draft_and_preserves_plan_ids():
    model = AsyncModel([ValueError("bad first draft"), {
        "tasks": [{"id": "explain", "agent": "support", "capability": "support.run", "objective": "Explain refunds"}],
        "confidence": 0.9, "reason": "rule question",
    }])
    planner = DynamicPlanner(Settings(llm_router_enabled=True, semantic_router_enabled=False), chat_model=model)
    result = asyncio.run(planner.aplan("请说明退款规则"))
    assert result.source == "llm"
    assert [task.id for task in result.tasks] == ["explain"]


def test_semantic_async_router_shares_cached_examples_across_matches():
    class Model:
        calls = 0

        async def aembed_documents(self, texts):
            self.calls += 1
            await asyncio.sleep(0)
            assert texts == [example.text for example in ROUTE_EXAMPLES]
            return [{"support": [1, 0, 0], "trade": [0, 1, 0], "recommend": [0, 0, 1]}[example.intent]
                    for example in ROUTE_EXAMPLES]

        async def aembed_query(self, query):
            return [1, 0, 0]

    model = Model()
    router = SemanticRouter(Settings(semantic_router_enabled=True), embedding_model=model)

    async def run():
        return await asyncio.gather(router.amatch("退款规则"), router.amatch("支付规则"))

    results = asyncio.run(run())
    assert all(match.accepted and match.intent == "support" for match in results)
    assert model.calls == 1


def test_async_structured_recommendation_uses_business_gateway():
    class Gateway:
        async def aget_discovery(self, params):
            assert params["entity"] == "shop"
            assert params["sort"] == "rating"
            return GatewayQueryResult(capability="discovery", status="success", data={"total": 1, "items": [{
                "id": "shop-7", "title": "Garden Cafe", "content": "Cafe", "source": "shops",
                "metadata": {"shopId": 7, "score": 48},
            }]})

    result = asyncio.run(RecommendChain(
        Settings(llm_router_enabled=False), gateway_client=Gateway(),
    ).arun("评分最高的商家"))
    assert result.structured_page["total"] == 1
    assert [fact["id"] for fact in result.facts] == ["shop-7"]


def test_async_general_agent_uses_model_for_non_greeting(monkeypatch):
    settings = Settings(llm_router_enabled=True)
    model = AsyncModel([{"response_type": "capability_guide", "response": "I can explain restaurant rules."}])
    monkeypatch.setattr(general_agent, "get_settings", lambda: settings)
    monkeypatch.setattr("app.llm.structured_output.build_chat_model", lambda _: model)
    result = asyncio.run(general_agent.ageneral_agent_node({"message": "What can you tell me?"}))
    assert result["response"] == "I can explain restaurant rules."


def test_async_read_tool_selection_honors_known_ids():
    class BoundModel:
        def bind_tools(self, tools):
            return self

        async def ainvoke(self, messages):
            from types import SimpleNamespace

            return SimpleNamespace(tool_calls=[{
                "name": "trade_list_seckill_activities", "args": {"package_id": 7, "limit": 1},
            }])

    registry = build_trade_tool_registry(object())
    name = "trade_list_seckill_activities"
    calls = asyncio.run(tool_selector.aselect_trade_tool_calls(
        settings=Settings(llm_router_enabled=True), registry=registry, message="Only one activity",
        capabilities={"seckill_query"}, fallback_calls=[ToolCall(name=name, arguments={"package_id": 7})],
        context=ToolContext(authorization="token", allowed_tool_names=frozenset({name}),
                            argument_constraints={name: {"package_id": 7}}),
        chat_model=BoundModel(),
    ))
    assert calls[0].arguments == {"package_id": 7, "limit": 1}


def test_scoped_async_retrieval_times_out_while_blocking_search_finishes():
    started = Event()
    finish = Event()

    class Search:
        def search_many(self, indices, query, **kwargs):
            started.set()
            finish.wait(3)
            return []

    async def run():
        retriever = RagRetriever(Settings(), search_service=Search())
        try:
            async with asyncio.timeout(1):
                with tool_deadline(monotonic() + 0.2), pytest.raises(ToolBudgetExceeded):
                    await retriever.aretrieve_scoped("recommend", "restaurants", shop_ids=[7], scopes=["shops"])
                assert started.is_set()
        finally:
            finish.set()

    asyncio.run(run())
