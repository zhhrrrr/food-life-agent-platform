import json
import re
from typing import Any

import pytest

from app.core.config import Settings
from app.rag.embedding import RagEmbeddingService
from app.rag.fusion import reciprocal_rank_fusion
from app.rag.reranker import RagReranker, RerankResult
from app.rag.retriever import RagRetriever
from app.search.schemas import SearchDocument, SearchHit
from app.search.search_service import SearchService
from app.tools.budget import ToolBudgetExceeded, tool_deadline
from app.vector.milvus_service import MilvusVectorService


def _hit(document_id: str, score: float) -> SearchHit:
    return SearchHit(
        id=document_id,
        title=document_id,
        content=f"content for {document_id}",
        source="food_shop_index",
        score=score,
    )


def test_embedding_service_batches_and_validates_dimensions() -> None:
    class FakeModel:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            self.calls.append(texts)
            return [[1.0, 0.0, 0.0] for _ in texts]

    model = FakeModel()
    service = RagEmbeddingService(
        Settings(rag_embedding_dimensions=3, rag_embedding_batch_size=1),
        model=model,
    )
    vectors = service.embed_documents(
        [
            SearchDocument(
                id="shop-1",
                title="Hot Pot",
                content="Dinner",
                source="food_shop_index",
            ),
            SearchDocument(
                id="shop-2",
                title="Cafe",
                content="Coffee",
                source="food_shop_index",
            ),
        ]
    )

    assert vectors == [[1.0, 0.0, 0.0], [1.0, 0.0, 0.0]]
    assert len(model.calls) == 2


def test_rrf_combines_bm25_and_vector_ranks() -> None:
    fused = reciprocal_rank_fusion(
        [
            ("bm25", [_hit("shop-1", 8.0), _hit("shop-2", 4.0)]),
            ("vector", [_hit("shop-2", 1.9), _hit("shop-3", 1.8)]),
        ],
        rank_constant=60,
    )

    assert [hit.id for hit in fused] == ["shop-2", "shop-1", "shop-3"]
    assert fused[0].retrieval_scores["bm25"] == 4.0
    assert fused[0].retrieval_scores["vector"] == 1.9
    assert fused[0].retrieval_scores["rrf"] > fused[1].retrieval_scores["rrf"]


def test_reranker_uses_provider_order_and_score() -> None:
    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "results": [
                    {"index": 1, "relevance_score": 0.9},
                    {"index": 0, "relevance_score": 0.2},
                ]
            }

    class FakeHttpClient:
        request: dict[str, Any] | None = None

        def post(self, url: str, **kwargs: Any) -> FakeResponse:
            self.request = {"url": url, **kwargs}
            return FakeResponse()

    client = FakeHttpClient()
    reranker = RagReranker(
        Settings(
            rag_rerank_enabled=True,
            rag_rerank_min_score=0.5,
            rag_rerank_api_key="test-key",
            rag_rerank_base_url="https://example.test/v1",
        ),
        http_client=client,
    )
    result = reranker.rerank(
        "hot pot",
        [_hit("shop-1", 0.03), _hit("shop-2", 0.02)],
        size=2,
    )

    assert result.applied is True
    assert [hit.id for hit in result.hits] == ["shop-2"]
    assert result.hits[0].score == 0.9
    assert result.hits[0].retrieval_scores["rerank"] == 0.9
    assert client.request is not None
    assert client.request["json"]["return_documents"] is False


def test_reranker_rejects_all_low_confidence_evidence() -> None:
    class FakeResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "results": [
                    {"index": 0, "relevance_score": 0.19},
                    {"index": 1, "relevance_score": 0.05},
                ]
            }

    class FakeHttpClient:
        def post(self, url: str, **kwargs: Any) -> FakeResponse:
            return FakeResponse()

    result = RagReranker(
        Settings(
            rag_rerank_enabled=True,
            rag_rerank_min_score=0.2,
            rag_rerank_api_key="test-key",
        ),
        http_client=FakeHttpClient(),
    ).rerank(
        "unrelated question",
        [_hit("shop-1", 0.03), _hit("shop-2", 0.02)],
        size=2,
    )

    assert result.applied is True
    assert result.hits == []


def test_retriever_runs_hybrid_rrf_and_rerank() -> None:
    class FakeEmbeddingService:
        def embed_query(self, text: str) -> list[float]:
            assert text == "hot pot dinner\nfind dinner"
            return [1.0, 0.0]

    class FakeSearchService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            return [_hit("shop-1", 8.0), _hit("shop-2", 4.0)]

    class FakeVectorService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            assert args[0] == [
                "food_shop_vectors",
                "food_package_vectors",
                "food_review_vectors",
            ]
            assert args[1] == [1.0, 0.0]
            return [_hit("shop-2", 1.9), _hit("shop-3", 1.8)]

    class FakeReranker:
        def rerank(
            self,
            query: str,
            hits: list[SearchHit],
            *,
            size: int,
        ) -> RerankResult:
            assert query == "find dinner"
            assert hits[0].id == "shop-2"
            return RerankResult(hits=hits[:size], applied=True)

    result = RagRetriever(
        settings=Settings(
            rag_hybrid_enabled=True,
            milvus_enabled=True,
            rag_rerank_enabled=True,
            rag_candidate_size=3,
            rag_embedding_dimensions=2,
        ),
        search_service=FakeSearchService(),  # type: ignore[arg-type]
        embedding_service=FakeEmbeddingService(),  # type: ignore[arg-type]
        vector_service=FakeVectorService(),  # type: ignore[arg-type]
        reranker=FakeReranker(),  # type: ignore[arg-type]
    ).retrieve(
        "recommend",
        "hot pot dinner",
        original_query="find dinner",
        size=3,
    )

    assert result.mode == "hybrid_rrf_rerank"
    assert result.candidate_counts == {"bm25": 2, "vector": 2, "fused": 3}
    assert [hit.id for hit in result.hits] == ["shop-2", "shop-1"]


def test_retriever_skips_rrf_when_only_vector_channel_has_hits() -> None:
    class FakeEmbeddingService:
        def embed_query(self, text: str) -> list[float]:
            return [1.0, 0.0]

    class EmptySearchService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            return []

    class FakeVectorService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            return [_hit("shop-1", 0.88)]

    result = RagRetriever(
        settings=Settings(
            rag_hybrid_enabled=True,
            milvus_enabled=True,
            rag_embedding_dimensions=2,
        ),
        search_service=EmptySearchService(),  # type: ignore[arg-type]
        embedding_service=FakeEmbeddingService(),  # type: ignore[arg-type]
        vector_service=FakeVectorService(),  # type: ignore[arg-type]
    ).retrieve("recommend", "quiet dinner", size=3)

    assert result.mode == "vector"
    assert result.hits[0].score == 0.88
    assert result.candidate_counts == {"bm25": 0, "vector": 1, "fused": 1}


def _scoped_hit(document_id: str, score: float, **metadata: int) -> SearchHit:
    return _hit(document_id, score).model_copy(update={"metadata": metadata})


def test_scoped_search_merges_source_scores_after_all_candidate_batches(monkeypatch) -> None:
    lexical = [
        _scoped_hit("shop-1", 9.0, shopId=1),
        _scoped_hit("shop-101", 10.0, shopId=101),
        _scoped_hit("shop-1001", 15.0, shopId=1001),
    ]
    vector = [
        _scoped_hit("shop-1", 0.74, shopId=1),
        _scoped_hit("shop-101", 0.79, shopId=101),
        _scoped_hit("shop-1001", 0.95, shopId=1001),
    ]

    class FakeElasticsearch:
        requests: list[dict[str, Any]] = []

        def search(self, **request: Any) -> dict[str, Any]:
            self.requests.append(request)
            query = json.dumps(request["query"])
            hits = [hit for hit in lexical if f'"{hit.id}"' in query]
            return {"hits": {"hits": [
                {"_id": hit.id, "_score": hit.score, "_source": hit.model_dump()}
                for hit in hits
            ]}}

    class FakeMilvus:
        requests: list[dict[str, Any]] = []

        def get_load_state(self, **request: Any) -> dict[str, str]:
            return {"state": "Loaded"}

        def search(self, **request: Any) -> list[list[dict[str, Any]]]:
            self.requests.append(request)
            hits = [hit for hit in vector if f'"{hit.id}"' in request["filter"]]
            return [[{"id": hit.id, "distance": hit.score, "entity": hit.model_dump()}
                    for hit in hits]]

    class FakeEmbedding:
        calls: list[str] = []

        def embed_query(self, text: str) -> list[float]:
            self.calls.append(text)
            return [1.0, 0.0]

    es_client = FakeElasticsearch()
    vector_client = FakeMilvus()
    embedding = FakeEmbedding()
    settings = Settings(es_enabled=True, milvus_enabled=True, rag_candidate_size=2)
    monkeypatch.setattr("app.search.search_service.get_es_client", lambda: es_client)
    result = RagRetriever(
        settings=settings,
        embedding_service=embedding,  # type: ignore[arg-type]
        vector_service=MilvusVectorService(settings, client=vector_client),
    ).retrieve_scoped(
        "recommend", "hot pot", size=2, shop_ids=range(1, 1002), scopes=["shops"]
    )

    assert [hit.id for hit in result.hits] == ["shop-1001", "shop-101"]
    assert result.hits[0].retrieval_scores["bm25"] == 15.0
    assert result.hits[0].retrieval_scores["vector"] == 0.95
    assert result.candidate_counts == {"bm25": 2, "vector": 2, "fused": 2}
    assert embedding.calls == ["hot pot"]
    assert len(es_client.requests) == len(vector_client.requests) > 1
    assert all(request["index"] == "food_shop_index" for request in es_client.requests)
    expected = {f"shop-{number}" for number in range(1, 1002)}
    assert set(re.findall(r"shop-\d+", json.dumps(es_client.requests))) == expected
    assert set(re.findall(r"shop-\d+", json.dumps(vector_client.requests))) == expected


def test_scoped_search_requires_the_actual_document_entity_and_shop_membership() -> None:
    class FakeSearchService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            return [
                _scoped_hit("shop-9", 96, shopId=9),
                _scoped_hit("package-2", 95, packageId=2, shopId=9),
                _scoped_hit("package-7", 94, packageId=7, shopId=1),
                _scoped_hit("package-8", 93, packageId=3, shopId=1),
                _scoped_hit("review-8", 92, reviewId=8, shopId=9, packageId=3),
                _scoped_hit("review-7", 91, reviewId=7, shopId=1, packageId=7),
                _scoped_hit("package-3", 90, packageId=3, shopId=1),
            ]

    result = RagRetriever(
        settings=Settings(),
        search_service=FakeSearchService(),  # type: ignore[arg-type]
    ).retrieve_scoped("recommend", "dinner", shop_ids=[1], package_ids=[2, 3])

    assert [hit.id for hit in result.hits] == ["review-7", "package-3"]


@pytest.mark.parametrize("strict", [False, True])
def test_scoped_search_isolates_a_vector_batch_failure(monkeypatch, strict: bool) -> None:
    monkeypatch.setattr("app.rag.retriever.CANDIDATE_ID_BATCH_SIZE", 1, raising=False)

    class FakeSearchService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            return [_scoped_hit("shop-1", 3.0, shopId=1)]

    class FakeEmbedding:
        def embed_query(self, text: str) -> list[float]:
            return [1.0, 0.0]

    class FakeVectorService:
        calls = 0

        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("vector batch unavailable")
            return [_scoped_hit("shop-2", 0.79, shopId=2)]

    retriever = RagRetriever(
        settings=Settings(),
        strict=strict,
        search_service=FakeSearchService(),  # type: ignore[arg-type]
        embedding_service=FakeEmbedding(),  # type: ignore[arg-type]
        vector_service=FakeVectorService(),  # type: ignore[arg-type]
    )
    if strict:
        with pytest.raises(RuntimeError, match="vector batch unavailable"):
            retriever.retrieve_scoped("recommend", "dinner", shop_ids=[1, 2], scopes=["shops"])
        return

    result = retriever.retrieve_scoped("recommend", "dinner", shop_ids=[1, 2], scopes=["shops"])
    assert [hit.id for hit in result.hits] == ["shop-1", "shop-2"]
    assert result.mode == "hybrid_rrf"


def test_scoped_search_skips_providers_when_eligible_scope_is_empty() -> None:
    class UnexpectedSearch:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            pytest.fail("an empty candidate set must not reach the search provider")

    result = RagRetriever(
        settings=Settings(),
        search_service=UnexpectedSearch(),  # type: ignore[arg-type]
    ).retrieve_scoped("recommend", "dinner", shop_ids=[], package_ids=[1])
    assert result.hits == []


def test_package_scoped_review_uses_its_linked_package_id() -> None:
    class FakeSearchService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            return [
                _scoped_hit("shop-3", 18, shopId=3),
                _scoped_hit("review-2", 17, reviewId=2, shopId=3, packageId=4),
                _scoped_hit("review-5", 16, reviewId=5, shopId=3),
                _scoped_hit("review-4", 15, reviewId=4, shopId=3, packageId=3),
            ]

    result = RagRetriever(
        settings=Settings(),
        search_service=FakeSearchService(),  # type: ignore[arg-type]
    ).retrieve_scoped("recommend", "dinner", package_ids=[3], scopes=["packages", "reviews"])

    assert [hit.id for hit in result.hits] == ["review-4"]


def test_scoped_l2_retains_exact_matches_and_ranks_raw_distances(monkeypatch) -> None:
    monkeypatch.setattr("app.rag.retriever.CANDIDATE_ID_BATCH_SIZE", 1)

    class FakeEmbedding:
        def embed_query(self, text: str) -> list[float]:
            return [1.0, 0.0]

    class FakeMilvus:
        def get_load_state(self, **request: Any) -> dict[str, str]:
            return {"state": "Loaded"}

        def search(self, **request: Any) -> list[list[dict[str, Any]]]:
            hit = (_scoped_hit("shop-1", 0.4, shopId=1) if '"shop-1"' in request["filter"]
                   else _scoped_hit("shop-2", 0, shopId=2))
            return [[{"id": hit.id, "distance": hit.score, "entity": hit.model_dump()}]]

    settings = Settings(milvus_enabled=True, milvus_metric_type="L2", rag_vector_min_score=0.3)
    result = RagRetriever(
        settings=settings,
        embedding_service=FakeEmbedding(),  # type: ignore[arg-type]
        vector_service=MilvusVectorService(settings, client=FakeMilvus()),
    ).retrieve_scoped("recommend", "dinner", shop_ids=[1, 2], scopes=["shops"])

    assert [(hit.id, hit.score) for hit in result.hits] == [("shop-2", 0), ("shop-1", 0.4)]


def test_scoped_search_stops_before_next_provider_on_request_deadline(monkeypatch) -> None:
    now = 1.0
    monkeypatch.setattr("app.rag.retriever.monotonic", lambda: now)
    monkeypatch.setattr("app.rag.retriever.CANDIDATE_ID_BATCH_SIZE", 1)

    class FakeEmbedding:
        def embed_query(self, text: str) -> list[float]:
            return [1.0, 0.0]

    class SlowSearchService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            nonlocal now
            now = 3.0
            return [_scoped_hit("shop-1", 2.0, shopId=1)]

    class UnexpectedVectorService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            pytest.fail("the next provider must be skipped after expiry")

    retriever = RagRetriever(
        settings=Settings(),
        search_service=SlowSearchService(),  # type: ignore[arg-type]
        embedding_service=FakeEmbedding(),  # type: ignore[arg-type]
        vector_service=UnexpectedVectorService(),  # type: ignore[arg-type]
    )
    with tool_deadline(2.0), pytest.raises(ToolBudgetExceeded):
        retriever.retrieve_scoped("recommend", "dinner", shop_ids=[1, 2], scopes=["shops"])


def test_scoped_search_discards_a_rerank_result_received_after_deadline(monkeypatch) -> None:
    now = 1.0
    monkeypatch.setattr("app.rag.retriever.monotonic", lambda: now)

    class FakeSearchService:
        def search_many(self, *args: Any, **kwargs: Any) -> list[SearchHit]:
            return [_scoped_hit("shop-1", 2.0, shopId=1)]

    class SlowReranker:
        def rerank(self, query: str, hits: list[SearchHit], *, size: int) -> RerankResult:
            nonlocal now
            now = 3.0
            return RerankResult(hits=hits, applied=True)

    retriever = RagRetriever(
        settings=Settings(),
        search_service=FakeSearchService(),  # type: ignore[arg-type]
        reranker=SlowReranker(),  # type: ignore[arg-type]
    )
    with tool_deadline(2.0), pytest.raises(ToolBudgetExceeded):
        retriever.retrieve_scoped("recommend", "dinner", shop_ids=[1], scopes=["shops"])
