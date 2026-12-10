import pytest

from app.agents.recommend_agent import recommend_agent_node
from app.core.config import Settings
from app.memory.query_context import build_query_context
from app.memory.session_memory import SessionTurn
from app.rag.reranker import RerankResult
from app.rag.retriever import RagRetriever, RetrievalResult
from app.recommend.chain import IntentEvidence, RecommendChain, RecommendQueryRewrite, _fallback_rewrite
from app.search.schemas import SearchDocument, SearchFilters, SearchHit
from app.trade.gateway_client import GatewayQueryResult, TradeGatewayClient


def _mock_business_pages(monkeypatch, entity, rows, *, max_avg_price_cents):
    def get_discovery(self, params):
        assert params["entity"] == entity
        assert params["maxAvgPriceCents"] == max_avg_price_cents
        key = entity + "Id"
        ids = [row["metadata"][key] for row in rows]
        if params["idsOnly"]:
            return GatewayQueryResult(capability="discovery", status="success", data={"ids": ids, "total": len(ids)})
        allowed = params[entity + "Ids"]
        items = [row for row in rows if row["metadata"][key] in allowed]
        return GatewayQueryResult(capability="discovery", status="success", data={"items": items, "total": len(items)})

    monkeypatch.setattr(TradeGatewayClient, "get_discovery", get_discovery)


def test_recommend_worker_searches_task_objective_with_current_request_filters(monkeypatch):
    request = "推荐川菜和粤菜餐厅，人均120元以内"

    class Retriever:
        def retrieve_scoped(self, agent, query, **kwargs):
            assert query == "推荐粤菜餐厅"
            assert kwargs["original_query"] == request
            assert kwargs["shop_ids"] == [1]
            return RetrievalResult(agent=agent, query=query)

    _mock_business_pages(monkeypatch, "shop", [{
        "id": "shop-1", "title": "粤菜馆", "content": "公开描述", "source": "food_shop_index",
        "metadata": {"shopId": 1, "avgPrice": 9800},
    }], max_avg_price_cents=12000)
    chain = RecommendChain(Settings(llm_router_enabled=False), retriever=Retriever())
    monkeypatch.setattr("app.agents.recommend_agent.RecommendChain", lambda: chain)
    result = recommend_agent_node({
        "message": "推荐粤菜餐厅",
        "user_message": request,
        "split_recommendations": True,
        "memory_context": {"profile": {"budget": {"max_yuan": 80, "budget_type": "per_person"}}},
    })

    assert result["query"] == request
    assert result["rewritten_query"] == "推荐粤菜餐厅"
    assert result["rag_mode"].endswith("_no_hit")


def test_single_recommendation_keeps_named_comparison_targets(monkeypatch):
    request = "比较老吉士和人和馆"

    class Retriever:
        def retrieve(self, agent, query, **kwargs):
            assert "老吉士" in query and "人和馆" in query
            return RetrievalResult(agent=agent, query=query)

    chain = RecommendChain(Settings(llm_router_enabled=False), retriever=Retriever())
    monkeypatch.setattr("app.agents.recommend_agent.RecommendChain", lambda: chain)
    result = recommend_agent_node({"message": "比较两家本帮菜餐厅", "user_message": request})

    assert result["query"] == request


def test_generic_budget_discovery_keeps_filters_and_answer_question(monkeypatch):
    message = "这次改为人均80元以内，推荐适合聚餐的餐厅并说明价格依据。"

    class Search:
        def search_many(self, indices, query, **kwargs):
            assert query == "聚餐 餐厅"
            assert message in kwargs["original_query"]
            assert kwargs["filters"].candidate_ids.ids == [1]
            return [SearchHit(id="shop-1", title="测试餐厅", content="适合朋友聚餐",
                              source="food_shop_index", metadata={"shopId": 1, "avgPrice": 9900})]

    class Ranker:
        def rerank(self, query, hits, **kwargs):
            assert query == "聚餐 餐厅"
            return RerankResult(hits=hits, applied=True)

    _mock_business_pages(monkeypatch, "shop", [{
        "id": "shop-1", "title": "测试餐厅", "content": "公开描述", "source": "food_shop_index",
        "metadata": {"shopId": 1, "avgPrice": 6800},
    }], max_avg_price_cents=8000)
    settings = Settings()
    chain = RecommendChain(settings, retriever=RagRetriever(
        settings, search_service=Search(), reranker=Ranker()))
    result = chain.run(message)
    assert result.query == message
    assert result.rewritten_query == "聚餐 餐厅"
    assert result.context[0]["metadata"]["avgPrice"] == "68.00 CNY"
    assert result.session_constraints["budget"]["max_yuan"] == 80


@pytest.mark.parametrize("message,profile,expected", [
    ("今天改吃粤菜，推荐适合聚餐的餐厅，说明为何符合今天的要求。", {}, "粤菜 聚餐 餐厅"),
    ("推荐适合聚餐的餐厅。我对花生过敏，请说明原料和交叉接触是否已核验。",
     {"allergy": ["花生"]}, "聚餐 餐厅"),
    ("推荐适合聚餐的陶陶居餐厅", {}, None),
    ("推荐适合聚餐的雨后小馆", {}, None),
    ("推荐陶陶居和雨后小馆，比较价格", {}, None),
    ("推荐套餐1和套餐2", {}, None),
    ("推荐这家店的套餐", {}, None),
    ("推荐适合聚餐的餐厅，必须有停车位", {}, None),
    ("推荐适合聚餐的‘餐厅’", {}, None),
])
def test_discovery_focus_requires_every_clause_to_be_understood(message, profile, expected):
    from app.recommend.chain import _discovery_query

    rewrite = _fallback_rewrite(message)
    assert _discovery_query(message, rewrite, profile) == expected


def test_per_person_recommendation_requires_linked_shop_price_evidence():
    class Search:
        def search_many(self, *args, **kwargs):
            return [SearchHit(id=f"package-{i}", title="聚餐套餐", content="适合聚餐",
                              source="food_package_index", score=10-i,
                              metadata={"shopId": i, "price": 12000}) for i in (1, 2, 3)]

        def get_document(self, index, document_id):
            assert index == "food_shop_index"
            if document_id == "shop-3":
                return None
            return SearchDocument(id=document_id, title="餐厅", content="餐厅信息", source=index,
                                  metadata={"shopId": int(document_id[5:]),
                                            "avgPrice": 6800 if document_id == "shop-1" else 9800})

    settings = Settings()
    result = RagRetriever(settings, search_service=Search()).retrieve(
        "recommend", "聚餐餐厅", size=5, filters=SearchFilters(max_avg_price_cents=8000))
    assert {h.id for h in result.hits} == {"shop-1", "package-1"}
    assert next(h for h in result.hits if h.id == "shop-1").metadata["avgPrice"] == 6800


def test_support_ranks_canonical_rule_query_and_preserves_original_question(monkeypatch):
    from app.support.chain import SupportChain, SupportQueryRewrite

    message = "没有查任何订单，不能断言退款成功，请解释一般退款规则。"
    canonical = "退款规则 退款成功条件"

    class Search:
        def search_many(self, indices, query, **kwargs):
            assert query == canonical
            assert kwargs["original_query"] == message
            return [SearchHit(id="rule-refund", title="退款规则", content="退款成功以实际查询为准",
                              source="food_rule_index")]

    class Ranker:
        def rerank(self, query, hits, **kwargs):
            assert query == canonical
            return RerankResult(hits=hits, applied=True)

    settings = Settings()
    chain = SupportChain(settings, retriever=RagRetriever(
        settings, search_service=Search(), reranker=Ranker()))
    monkeypatch.setattr(chain, "rewrite_query", lambda *args: SupportQueryRewrite(
        search_query=canonical, capabilities=["refund_rule"], reason="Extracted rule topic"))
    result = chain.run(message)
    assert result.query == message
    assert result.references[0]["id"] == "rule-refund"


def test_per_person_recall_starts_with_priced_shops_before_related_packages():
    cheap = SearchHit(id="shop-1", title="餐厅", content="聚餐", source="food_shop_index",
                      score=.8, metadata={"shopId": 1, "avgPrice": 6800})

    class Search:
        def search_many(self, *args, **kwargs):
            return []

        def get_document(self, index, document_id):
            assert document_id == "shop-1"
            return SearchDocument(**cheap.model_dump(exclude={"score", "retrieval_scores"}))

    class Embedding:
        def embed_query(self, query):
            return [1., 0.]

    class Vectors:
        def search_many(self, collections, vector, **kwargs):
            if collections == ["food_shop_vectors"]:
                assert kwargs["filters"].max_avg_price_cents == 8000
                return [cheap]
            assert kwargs["filters"].shop_ids == [1]
            return [SearchHit(id="package-1", title="聚餐套餐", content="朋友聚餐", score=.9,
                              source="food_package_index", metadata={"shopId": 1})]

    result = RagRetriever(Settings(rag_hybrid_enabled=True, milvus_enabled=True),
                          search_service=Search(), embedding_service=Embedding(),
                          vector_service=Vectors()).retrieve(
        "recommend", "聚餐餐厅", filters=SearchFilters(max_avg_price_cents=8000))
    assert {h.id for h in result.hits} == {"shop-1", "package-1"}


def test_shop_id_constraint_reaches_both_search_backends():
    from app.search.search_service import SearchService
    from app.vector.milvus_service import MilvusVectorService

    filters = SearchFilters(shop_ids=[1, 2])
    assert {"terms": {"metadata.shopId": [1, 2]}} in SearchService._filter_clauses(filters)
    expression = MilvusVectorService._filter_expression(filters)
    parser = pytest.importorskip("milvus_lite.search.filter.parser")
    assert parser.parse_expr(expression) is not None


def test_budget_source_limit_never_orphans_a_candidate_from_its_shop_price():
    class Search:
        def search_many(self, *args, **kwargs):
            return [SearchHit(id=f"package-{i}" if i < 3 else "review-3", title="聚餐候选",
                              content="聚餐", source="food_package_index" if i < 3 else "food_review_index",
                              metadata={"shopId": i}, score=10-i) for i in (1, 2, 3)]

        def get_document(self, index, document_id):
            return SearchDocument(id=document_id, title="餐厅", content="商家信息", source=index,
                                  metadata={"shopId": int(document_id[5:]), "avgPrice": 6800})

    result = RagRetriever(Settings(), search_service=Search()).retrieve(
        "recommend", "聚餐餐厅", size=5, filters=SearchFilters(max_avg_price_cents=8000))
    shop_ids = {h.metadata["shopId"] for h in result.hits if h.id.startswith("shop-")}
    assert all(h.metadata["shopId"] in shop_ids for h in result.hits)


def test_focused_allergy_discovery_excludes_known_ingredients_and_warns_for_unknown():
    from app.rag.retriever import RetrievalResult

    class Retriever:
        def retrieve(self, *args, **kwargs):
            assert kwargs["rerank_query"] == "聚餐 餐厅"
            return RetrievalResult(agent="recommend", query="聚餐 餐厅", hits=[
                SearchHit(id="shop-1", title="含花生候选", content="聚餐",
                          source="food_shop_index", metadata={"ingredients": ["花生"]}),
                SearchHit(id="shop-2", title="原料未核验候选", content="聚餐", source="food_shop_index")])

    result = RecommendChain(Settings(), retriever=Retriever()).run(
        "推荐适合聚餐的餐厅。我对花生过敏，请说明原料和交叉接触是否已核验。")
    assert [item["id"] for item in result.context] == ["shop-2"]
    assert "花生" in result.response and "未完整核验原料与交叉接触" in result.response


def test_fully_parsed_generic_discovery_skips_redundant_model_rewrite(monkeypatch):
    calls = []

    def model_rewrite(**kwargs):
        calls.append(kwargs)
        return kwargs["fallback"]

    monkeypatch.setattr("app.recommend.chain.invoke_structured_output_with_fallback", model_rewrite)
    chain = RecommendChain(Settings())
    result = chain.rewrite_query("今天改吃粤菜，推荐适合聚餐的餐厅，说明为何符合今天的要求。")
    assert result.cuisines == ["粤菜"] and result.scenes == ["聚餐"]
    assert calls == []
    chain.rewrite_query("推荐雨后小馆的套餐")
    assert len(calls) == 1


@pytest.mark.parametrize("message,kind,minimum,maximum", [
    ("推荐一个套餐，三个人，人均八十，不吃辣", "per_person", None, 80),
    ("这次改成总共两百五，不吃海鲜", "total", None, 250),
    ("推荐套餐，总预算二百到三百元", "total", 200, 300),
    ("每人八十到一百二十块", "per_person", 80, 120),
    ("套餐预算不超过两百元", "package", None, 200),
    ("人均一百元以上", "per_person", 100, None),
    ("预算为 ２５０ 元", "unspecified", None, 250),
    ("三百以内的套餐", "package", None, 300),
    ("每人别超过八十", "per_person", None, 80),
    ("预算两百，顺便看看能否用五十元券", "unspecified", None, 200),
    ("推荐套餐，预算改成两百", "package", None, 200),
    ("预算从三百改成两百", "unspecified", None, 200),
    ("这次预算两百，不是之前的三百元", "unspecified", None, 200),
])
def test_budget_uses_the_amount_and_scope_in_the_current_request(message, kind, minimum, maximum):
    budget = RecommendChain(Settings()).rewrite_query(message).budget
    assert budget is not None
    assert (budget.budget_type, budget.min_yuan, budget.max_yuan) == (kind, minimum, maximum)


def test_group_size_ranges_and_package_ids_are_not_budgets():
    chain = RecommendChain(Settings())
    rewrite = chain.rewrite_query("推荐适合3到4人、评分4.5分以上的套餐")
    assert rewrite.budget is None
    assert rewrite.party_size is None
    assert chain.rewrite_query("比较套餐1001到1003").budget is None


def test_current_dining_conditions_replace_conflicting_history_and_model_terms(monkeypatch):
    previous = SessionTurn(
        user="两个人吃川菜，人均一百五，要微辣，不吃花生，推荐套餐",
        intent="recommend",
        session_constraints={
            "budget": {"max_yuan": 150, "budget_type": "per_person"},
            "party_size": 2,
            "cuisines": ["川菜"],
            "dietary_requirements": ["微辣", "避免花生"],
        },
    )
    message = "这次改成三人吃粤菜，总共两百五，不吃辣，不吃海鲜"
    model_rewrite = RecommendQueryRewrite(
        search_query=previous.user,
        capabilities=["package_recommendation"],
        dietary_requirements=["微辣", "避免花生"],
        budget={"max_yuan": 150, "budget_type": "per_person"},
        party_size=2,
        evidence=[
            IntentEvidence(field="dietary_requirement", value="微辣", evidence_span="要微辣",
                           source="conversation_context"),
            IntentEvidence(field="dietary_requirement", value="避免花生", evidence_span="不吃花生",
                           source="conversation_context"),
        ],
        reason="rewrote the previous conditions",
    )
    monkeypatch.setattr("app.recommend.chain.invoke_structured_output_with_fallback",
                        lambda **kwargs: model_rewrite)

    class Retriever:
        def retrieve(self, agent, query, **kwargs):
            assert kwargs["filters"].max_item_price_cents == 25000
            assert kwargs["filters"].max_avg_price_cents == 8333
            assert "要微辣" not in query and "要微辣" not in kwargs["original_query"]
            return RetrievalResult(agent=agent, query=query)

    result = RecommendChain(Settings(), retriever=Retriever()).run(
        message, session_history=[previous],
        memory_context={"profile": {"budget": {"max_yuan": 180}, "favorite": ["火锅"],
                                    "allergy": ["鸡蛋"]}},
    )
    assert result.session_constraints["party_size"] == 3
    assert result.session_constraints["cuisines"] == ["粤菜"]
    assert set(result.session_constraints["dietary_requirements"]) == {
        "不辣", "避免海鲜", "避免花生", "过敏禁忌鸡蛋",
    }
    rewrite = RecommendChain(Settings()).rewrite_query(message, build_query_context(message, [previous]))
    assert all(item.value != "微辣" for item in rewrite.evidence)


def test_fresh_package_recommendation_with_temporary_restrictions_runs_retrieval(monkeypatch):
    titles = ["三人海鲜套餐", "三人清淡套餐", "三人麻辣套餐"]
    rows = [{"id": f"package-{index}", "title": title, "content": "适合三人",
             "source": "food_package_index", "metadata": {"packageId": index, "shopId": 7}}
            for index, title in enumerate(titles, start=1)]
    _mock_business_pages(monkeypatch, "package", rows, max_avg_price_cents=8000)

    class Retriever:
        def retrieve_scoped(self, agent, query, **kwargs):
            assert "package_recommendation" in kwargs["capabilities"]
            assert kwargs["package_ids"] == [1, 2, 3]
            return RetrievalResult(agent=agent, query=query, hits=[SearchHit(**row) for row in rows])

    result = RecommendChain(Settings(), retriever=Retriever()).run(
        "推荐适合三人的套餐，人均八十，今晚不吃海鲜也不吃辣")
    assert [hit["id"] for hit in result.context] == ["package-2"]
    assert result.session_constraints["party_size"] == 3
    assert "避免海鲜" in result.session_constraints["dietary_requirements"]


def test_recommendation_excludes_conflicting_declared_package_servings():
    class Retriever:
        def retrieve(self, agent, query, **kwargs):
            return RetrievalResult(agent=agent, query=query, hits=[
                SearchHit(id="item-1", title="双人套餐", content="清淡", source="food_package_index"),
                SearchHit(id="item-2", title="2-4人套餐", content="清淡", source="food_package_index"),
                SearchHit(id="item-3", title="招牌套餐", content="建议四人用餐", source="food_package_index"),
            ])

    result = RecommendChain(Settings(), retriever=Retriever()).run("推荐三人用餐的清淡套餐")
    assert [hit["id"] for hit in result.context] == ["item-2"]


def test_explicit_allergy_correction_does_not_leave_the_old_exclusion_in_search():
    previous = SessionTurn(
        user="推荐适合我的餐厅",
        intent="recommend",
        session_constraints={"dietary_requirements": ["过敏禁忌花生"]},
    )
    result = RecommendChain(Settings()).rewrite_query(
        "我不再对花生过敏，再推荐餐厅",
        build_query_context("我不再对花生过敏，再推荐餐厅", [previous]),
    )
    assert result.dietary_requirements == []
    assert "过敏禁忌花生" not in result.search_query
