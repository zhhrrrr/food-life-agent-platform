import pytest

from app.core.config import Settings
from app.orchestration.models import TaskArtifact
from app.orchestration.planner import DynamicPlanner
from app.rag.retriever import RetrievalResult
from app.recommend.chain import RecommendChain
from app.search.schemas import SearchHit
from app.trade.gateway_client import GatewayQueryResult, TradeGatewayClient


class NoRag:
    def retrieve(self, *args, **kwargs):
        raise AssertionError("global ranking reached the RAG candidate path")


def document(package_id, *, sold=100):
    return {
        "id": f"package-{package_id}", "title": f"套餐{package_id}",
        "content": "商家公开的套餐说明", "source": "food_package_index",
        "metadata": {"packageId": package_id, "shopId": 7, "price": 6800, "sold": sold, "score": 45},
    }


def test_global_ranking_uses_sql_order_and_propagates_entities(monkeypatch):
    calls = []

    def discovery(self, params):
        calls.append(params)
        return GatewayQueryResult(capability="discovery", status="success", data={
            "items": [document(900, sold=109), document(12, sold=102)], "total": 8,
        })

    monkeypatch.setattr(TradeGatewayClient, "get_discovery", discovery, raising=False)
    chain = RecommendChain(Settings(llm_router_enabled=False), retriever=NoRag())
    result = chain.run("全平台销量最高的套餐，第2页每页2条")

    assert calls[0]["sort"] == "sales_desc"
    assert calls[0]["entity"] == "package"
    assert (calls[0]["page"], calls[0]["pageSize"]) == (2, 2)
    assert result.structured_page["total"] == 8
    assert [item["id"] for item in result.context] == ["package-900", "package-12"]
    assert [item["rank"] for item in result.context] == [3, 4]
    assert all("score" not in item for item in result.context)
    assert TaskArtifact.from_payload(result.model_dump()).package_ids == [900, 12]


@pytest.mark.parametrize(("request_text", "expected_sort"), [
    ("筛选在徐汇区评分4.5分以上、100元以内的套餐，价格从低到高", "price_asc"),
    ("筛选在徐汇区评分4.5分以上、100元以内的套餐，评分最高", "rating"),
    ("筛选在徐汇区评分4.5分以上、100元以内的套餐，价格从高到低", "price_desc"),
])
def test_structured_filters_bind_typed_region_price_rating_and_sort(monkeypatch, request_text, expected_sort):
    def discovery(self, params):
        assert params["entity"] == "package"
        assert params["sort"] == expected_sort
        assert params["areas"] == ["徐汇区"]
        assert params["minRating"] == 4.5
        assert params["maxPriceCents"] == 10000
        return GatewayQueryResult(capability="discovery", status="success", data={
            "total": 1, "items": [document(1)],
        })

    monkeypatch.setattr(TradeGatewayClient, "get_discovery", discovery)
    result = RecommendChain(Settings(llm_router_enabled=False), retriever=NoRag()).run(request_text)
    assert result.structured_page["sort"] == expected_sort
    assert result.context[0]["id"] == "package-1"


def test_unavailable_structured_sort_does_not_substitute_rag(monkeypatch):
    monkeypatch.setattr(TradeGatewayClient, "get_discovery", lambda *_: GatewayQueryResult(
        capability="discovery", status="unavailable"))
    result = RecommendChain(Settings(llm_router_enabled=False), retriever=NoRag()).run("全平台评分最高的餐厅前10家")

    assert result.rag_mode == "recommend_agent_structured_unavailable"
    assert not result.context


def test_total_package_budget_does_not_filter_on_shop_average(monkeypatch):
    def discovery(self, params):
        assert params["entity"] == "package"
        assert params["maxPriceCents"] == 10000
        assert "maxAvgPriceCents" not in params
        return GatewayQueryResult(capability="discovery", status="success", data={
            "total": 1, "items": [document(1)],
        })

    monkeypatch.setattr(TradeGatewayClient, "get_discovery", discovery)
    result = RecommendChain(Settings(llm_router_enabled=False), retriever=NoRag()).run(
        "两个人用餐，筛选总预算100元以内的套餐，价格升序")

    assert result.context[0]["id"] == "package-1"


def test_exact_decimal_price_and_count_use_database_bounds(monkeypatch):
    def discovery(self, params):
        assert params["entity"] == "package"
        assert (params["minPriceCents"], params["maxPriceCents"]) == (9990, 9990)
        return GatewayQueryResult(capability="discovery", status="success", data={
            "total": 12, "items": [document(1)],
        })

    monkeypatch.setattr(TradeGatewayClient, "get_discovery", discovery)
    result = RecommendChain(Settings(llm_router_enabled=False), retriever=NoRag()).run(
        "全平台价格等于99.90元的套餐总数是多少？")

    assert result.structured_page["total"] == 12
    assert result.response == "实时数据库查询共匹配 12 条。"
    assert not result.context


def test_large_hybrid_population_is_scanned_and_final_facts_are_rechecked(monkeypatch):
    def discovery(self, params):
        assert params["maxPriceCents"] == 8000
        if params["idsOnly"]:
            data = ({"ids": list(range(1, 501)), "total": 502, "nextAfterId": 500}
                    if params["afterId"] == 0 else {"ids": [501, 502], "total": 502})
        else:
            assert params["packageIds"] == [1, 502]
            data = {"items": [document(502)], "total": 1}
        return GatewayQueryResult(capability="discovery", status="success", data=data)

    class ScopedRetriever(NoRag):
        def retrieve_scoped(self, agent, query, **kwargs):
            assert kwargs["package_ids"] == list(range(1, 503))
            assert kwargs["scopes"] == ["packages", "reviews"]
            return RetrievalResult(agent=agent, query=query, hits=[
                SearchHit(**document(1)), SearchHit(**document(502)), SearchHit(**document(999)),
            ])

    monkeypatch.setattr(TradeGatewayClient, "get_discovery", discovery)
    result = RecommendChain(Settings(llm_router_enabled=False), retriever=ScopedRetriever()).run(
        "推荐有特色的套餐，80元以内")
    assert result.query_mode == "hybrid"
    assert [item["id"] for item in result.context] == ["package-502"]
    assert result.facts[0]["data"]["price"] == 6800


def test_incomplete_candidate_scan_does_not_open_rag(monkeypatch):
    monkeypatch.setattr(TradeGatewayClient, "get_discovery", lambda *_: GatewayQueryResult(
        capability="discovery", status="success", data={"ids": [1], "total": 2}))
    result = RecommendChain(Settings(llm_router_enabled=False), retriever=NoRag()).run("找适合约会的人均80元以内餐厅")
    assert result.rag_mode == "recommend_agent_hybrid_unavailable"
    assert not result.context


def test_planner_routes_plain_global_ranking_to_recommendation():
    plan = DynamicPlanner(Settings(llm_router_enabled=False)).plan("全平台销量排行榜前10的套餐")
    assert [task.capability for task in plan.tasks] == ["recommend.run"]
