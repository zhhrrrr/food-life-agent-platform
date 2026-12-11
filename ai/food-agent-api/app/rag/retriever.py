import asyncio
import logging
import math
from collections.abc import Iterable, Iterator, Sized
from contextlib import asynccontextmanager
from functools import partial
from itertools import batched
from time import monotonic

from langsmith import traceable
from app.core.langsmith import redact, trace_inputs

from pydantic import BaseModel, Field

from app.core.config import Settings, get_settings
from app.rag.embedding import RagEmbeddingService
from app.rag.fusion import reciprocal_rank_fusion
from app.rag.reranker import RagReranker, RerankResult
from app.search.index_names import (
    index_names_for_scopes,
    recommend_scopes_for_capabilities,
)
from app.search.schemas import CandidateIdFilter, CandidateSearchScope, SearchFilters, SearchHit
from app.search.search_service import SearchService
from app.tools.budget import CURRENT_TOOL_BUDGET, CURRENT_TOOL_DEADLINE, ToolBudgetExceeded
from app.tools.runtime import get_tool_pool
from app.vector.collection_names import collection_aliases_for_scopes
from app.vector.milvus_service import MilvusVectorService

logger = logging.getLogger("food_agent.rag.retriever")

# Review filters use an OR of JSON-path comparisons for Milvus Lite.
CANDIDATE_ID_BATCH_SIZE = 100


def _trace_scoped_inputs(inputs: dict) -> dict:
    summary = dict(inputs)
    for key in ("shop_ids", "package_ids"):
        ids = summary.pop(key, None)
        summary[f"{key}_count"] = len(ids) if isinstance(ids, Sized) else None
    return trace_inputs(summary)


class RetrievalResult(BaseModel):
    agent: str
    query: str
    hits: list[SearchHit] = Field(default_factory=list)
    mode: str = "bm25"
    candidate_counts: dict[str, int] = Field(default_factory=dict)

    @property
    def has_hits(self) -> bool:
        return bool(self.hits)


class RagRetriever:
    def __init__(
        self,
        settings: Settings | None = None,
        search_service: SearchService | None = None,
        embedding_service: RagEmbeddingService | None = None,
        vector_service: MilvusVectorService | None = None,
        reranker: RagReranker | None = None,
        *, strict: bool = False,
    ) -> None:
        self.settings = settings or get_settings()
        self.strict = strict
        self.search_service = search_service or SearchService(self.settings, strict=strict)
        self.embedding_service = embedding_service
        self.vector_service = vector_service
        if self.settings.rag_hybrid_enabled and self.settings.milvus_enabled:
            self.vector_service = self.vector_service or MilvusVectorService(self.settings)
        if self.vector_service is not None and self.embedding_service is None:
            self.embedding_service = RagEmbeddingService(self.settings)
        self.reranker = reranker or RagReranker(self.settings, strict=strict)

    @traceable(name="rag.retrieve", run_type="retriever", process_inputs=trace_inputs, process_outputs=redact)
    def retrieve(
        self,
        agent: str,
        query: str,
        size: int = 3,
        *,
        original_query: str | None = None,
        rerank_query: str | None = None,
        capabilities: list[str] | None = None,
        filters: SearchFilters | None = None,
    ) -> RetrievalResult:
        started = monotonic()
        scopes = self._scopes_for_agent(agent, capabilities)
        if self.strict and self.settings.rag_hybrid_enabled and not self.settings.milvus_enabled:
            raise RuntimeError("Hybrid evaluation requires Milvus")
        if not scopes:
            if self.strict:
                raise ValueError("Evaluation requires supported retrieval scopes")
            return RetrievalResult(agent=agent, query=query)
        indices = index_names_for_scopes(self.settings, scopes)

        candidate_size = max(size, self.settings.rag_candidate_size)
        lexical_hits = self.search_service.search_many(
            indices,
            query,
            size=candidate_size,
            original_query=original_query,
            filters=filters,
        )
        vector_hits: list[SearchHit] = []
        if self.vector_service is not None and self.embedding_service is not None:
            try:
                query_vector = self.embedding_service.embed_query(
                    _embedding_query(query, original_query)
                )
                recall_filters = filters
                if agent == "recommend" and filters is not None and (
                    filters.min_avg_price_cents is not None or filters.max_avg_price_cents is not None
                ):
                    shops = self.vector_service.search_many(
                        collection_aliases_for_scopes(self.settings, ["shops"]), query_vector,
                        size=candidate_size, filters=filters)
                    shop_ids = list(dict.fromkeys(
                        hit.metadata["shopId"] for hit in shops
                        if type(hit.metadata.get("shopId")) is int and hit.metadata["shopId"] > 0
                        and hit.id == f'shop-{hit.metadata["shopId"]}' and _matches_avg_price(hit, filters)))
                    recall_filters = filters.model_copy(update={"shop_ids": shop_ids}) if shop_ids else None
                    if recall_filters is not None:
                        lexical_hits = self.search_service.search_many(
                            indices, query, size=candidate_size, original_query=original_query,
                            filters=recall_filters)
                if recall_filters is not None or filters is None:
                    vector_hits = self.vector_service.search_many(
                        collection_aliases_for_scopes(self.settings, scopes), query_vector,
                        size=candidate_size, filters=recall_filters)
            except Exception as exc:  # noqa: BLE001 - isolate the external provider.
                if self.strict:
                    raise
                logger.warning(
                    "rag_vector_retrieval_failed agent=%s error=%s",
                    agent,
                    type(exc).__name__,
                )
        return self._finish_retrieval(
            agent, query, size, candidate_size, lexical_hits, vector_hits,
            indices=indices, started=started, rerank_query=rerank_query or original_query or query,
            filters=filters,
        )

    @traceable(
        name="rag.retrieve_scoped", run_type="retriever",
        process_inputs=_trace_scoped_inputs, process_outputs=redact,
    )
    def retrieve_scoped(
        self,
        agent: str,
        query: str,
        size: int = 3,
        *,
        shop_ids: Iterable[int] | None = None,
        package_ids: Iterable[int] | None = None,
        scopes: list[str] | None = None,
        original_query: str | None = None,
        rerank_query: str | None = None,
        capabilities: list[str] | None = None,
    ) -> RetrievalResult:
        """Rank business-eligible documents using bounded provider filters.

        Elasticsearch uses the same DFS index set for every batch, so raw BM25
        scores can be merged across filters against a stable index. Milvus scores
        share a metric and query vector, while ANN recall remains approximate.
        """
        started = monotonic()
        if agent != "recommend" or size <= 0:
            return RetrievalResult(agent=agent, query=query)
        _check_scoped_deadline()
        shops, packages, shop_scopes, package_scopes = self._scoped_candidates(agent, capabilities, scopes, shop_ids, package_ids)
        if not shop_scopes and not package_scopes:
            return RetrievalResult(agent=agent, query=query)
        if self.strict and self.settings.rag_hybrid_enabled and not self.settings.milvus_enabled:
            raise RuntimeError("Hybrid evaluation requires Milvus")

        candidate_size = max(size, self.settings.rag_candidate_size)
        smaller_vector_scores_first = self.settings.milvus_metric_type.upper() == "L2"
        indices = index_names_for_scopes(self.settings, [*shop_scopes, *package_scopes])
        query_vector = None
        if self.vector_service is not None and self.embedding_service is not None:
            _check_scoped_deadline()
            try:
                query_vector = self.embedding_service.embed_query(_embedding_query(query, original_query))
            except Exception as exc:  # noqa: BLE001 - isolate the external provider.
                self._handle_scoped_provider_failure("embedding", exc)

        lexical_hits: list[SearchHit] = []
        vector_hits: list[SearchHit] = []
        for candidate in _candidate_batches(shops or set(), packages, shop_scopes, package_scopes):
            filters = SearchFilters(candidate_ids=candidate, active_only=False)
            restrict_package_shops = candidate.entity == "package" and shops is not None
            # Read the exact package batch before checking shop membership so an
            # outdated relationship cannot crowd out another eligible package.
            request_size = max(candidate_size, len(candidate.ids)) if restrict_package_shops else candidate_size
            _check_scoped_deadline()
            try:
                batch = self.search_service.search_many(
                    indices, query, size=request_size, original_query=original_query, filters=filters,
                )
            except Exception as exc:  # noqa: BLE001 - isolate the external provider.
                self._handle_scoped_provider_failure("elasticsearch", exc)
            else:
                lexical_hits = _merge_scoped_hits(lexical_hits, batch, candidate, shops, candidate_size)

            if query_vector is None or self.vector_service is None:
                continue
            for collection in collection_aliases_for_scopes(self.settings, candidate.scopes):
                _check_scoped_deadline()
                try:
                    batch = self.vector_service.search_many(
                        [collection], query_vector, size=request_size, filters=filters,
                    )
                except Exception as exc:  # noqa: BLE001 - isolate the external provider.
                    self._handle_scoped_provider_failure("milvus", exc)
                else:
                    vector_hits = _merge_scoped_hits(
                        vector_hits, batch, candidate, shops, candidate_size,
                        smaller_scores_first=smaller_vector_scores_first,
                    )

        return self._finish_retrieval(
            agent, query, size, candidate_size, lexical_hits, vector_hits,
            indices=indices, started=started, rerank_query=rerank_query or original_query or query,
            scoped=True,
        )

    @traceable(name="rag.retrieve", run_type="retriever", process_inputs=trace_inputs, process_outputs=redact)
    async def aretrieve(
        self,
        agent: str,
        query: str,
        size: int = 3,
        *,
        original_query: str | None = None,
        rerank_query: str | None = None,
        capabilities: list[str] | None = None,
        filters: SearchFilters | None = None,
    ) -> RetrievalResult:
        started = monotonic()
        scopes = self._scopes_for_agent(agent, capabilities)
        if self.strict and self.settings.rag_hybrid_enabled and not self.settings.milvus_enabled:
            raise RuntimeError("Hybrid evaluation requires Milvus")
        if not scopes:
            if self.strict:
                raise ValueError("Evaluation requires supported retrieval scopes")
            return RetrievalResult(agent=agent, query=query)
        indices = index_names_for_scopes(self.settings, scopes)

        candidate_size = max(size, self.settings.rag_candidate_size)
        lexical_hits = await self._blocking(
            self.search_service.search_many,
            indices,
            query,
            size=candidate_size,
            original_query=original_query,
            filters=filters,
        )
        vector_hits: list[SearchHit] = []
        if self.vector_service is not None and self.embedding_service is not None:
            try:
                query_vector = await self.embedding_service.aembed_query(
                    _embedding_query(query, original_query)
                )
                recall_filters = filters
                if agent == "recommend" and filters is not None and (
                    filters.min_avg_price_cents is not None or filters.max_avg_price_cents is not None
                ):
                    shops = await self._blocking(
                        self.vector_service.search_many,
                        collection_aliases_for_scopes(self.settings, ["shops"]), query_vector,
                        size=candidate_size, filters=filters)
                    shop_ids = list(dict.fromkeys(
                        hit.metadata["shopId"] for hit in shops
                        if type(hit.metadata.get("shopId")) is int and hit.metadata["shopId"] > 0
                        and hit.id == f'shop-{hit.metadata["shopId"]}' and _matches_avg_price(hit, filters)))
                    recall_filters = filters.model_copy(update={"shop_ids": shop_ids}) if shop_ids else None
                    if recall_filters is not None:
                        lexical_hits = await self._blocking(
                            self.search_service.search_many,
                            indices, query, size=candidate_size, original_query=original_query,
                            filters=recall_filters)
                if recall_filters is not None or filters is None:
                    vector_hits = await self._blocking(
                        self.vector_service.search_many,
                        collection_aliases_for_scopes(self.settings, scopes), query_vector,
                        size=candidate_size, filters=recall_filters)
            except Exception as exc:  # noqa: BLE001 - isolate the external provider.
                if self.strict or isinstance(exc, ToolBudgetExceeded):
                    raise
                logger.warning(
                    "rag_vector_retrieval_failed agent=%s error=%s",
                    agent,
                    type(exc).__name__,
                )
        return await self._afinish_retrieval(
            agent, query, size, candidate_size, lexical_hits, vector_hits,
            indices=indices, started=started, rerank_query=rerank_query or original_query or query,
            filters=filters,
        )

    @traceable(
        name="rag.retrieve_scoped", run_type="retriever",
        process_inputs=_trace_scoped_inputs, process_outputs=redact,
    )
    async def aretrieve_scoped(
        self,
        agent: str,
        query: str,
        size: int = 3,
        *,
        shop_ids: Iterable[int] | None = None,
        package_ids: Iterable[int] | None = None,
        scopes: list[str] | None = None,
        original_query: str | None = None,
        rerank_query: str | None = None,
        capabilities: list[str] | None = None,
    ) -> RetrievalResult:
        """Rank business-eligible documents using bounded provider filters.

        Elasticsearch uses the same DFS index set for every batch, so raw BM25
        scores can be merged across filters against a stable index. Milvus scores
        share a metric and query vector, while ANN recall remains approximate.
        """
        started = monotonic()
        if agent != "recommend" or size <= 0:
            return RetrievalResult(agent=agent, query=query)
        _check_scoped_deadline()
        shops, packages, shop_scopes, package_scopes = self._scoped_candidates(agent, capabilities, scopes, shop_ids, package_ids)
        if not shop_scopes and not package_scopes:
            return RetrievalResult(agent=agent, query=query)
        if self.strict and self.settings.rag_hybrid_enabled and not self.settings.milvus_enabled:
            raise RuntimeError("Hybrid evaluation requires Milvus")

        candidate_size = max(size, self.settings.rag_candidate_size)
        smaller_vector_scores_first = self.settings.milvus_metric_type.upper() == "L2"
        indices = index_names_for_scopes(self.settings, [*shop_scopes, *package_scopes])
        query_vector = None
        if self.vector_service is not None and self.embedding_service is not None:
            try:
                async with _async_retrieval_deadline():
                    query_vector = await self.embedding_service.aembed_query(_embedding_query(query, original_query))
            except Exception as exc:  # noqa: BLE001 - isolate the external provider.
                self._handle_scoped_provider_failure("embedding", exc)

        lexical_hits: list[SearchHit] = []
        vector_hits: list[SearchHit] = []
        for candidate in _candidate_batches(shops or set(), packages, shop_scopes, package_scopes):
            filters = SearchFilters(candidate_ids=candidate, active_only=False)
            restrict_package_shops = candidate.entity == "package" and shops is not None
            # Read the exact package batch before checking shop membership so an
            # outdated relationship cannot crowd out another eligible package.
            request_size = max(candidate_size, len(candidate.ids)) if restrict_package_shops else candidate_size
            _check_scoped_deadline()
            try:
                batch = await self._blocking(
                    self.search_service.search_many,
                    indices, query, size=request_size, original_query=original_query, filters=filters,
                )
            except Exception as exc:  # noqa: BLE001 - isolate the external provider.
                self._handle_scoped_provider_failure("elasticsearch", exc)
            else:
                lexical_hits = _merge_scoped_hits(lexical_hits, batch, candidate, shops, candidate_size)

            if query_vector is None or self.vector_service is None:
                continue
            for collection in collection_aliases_for_scopes(self.settings, candidate.scopes):
                _check_scoped_deadline()
                try:
                    batch = await self._blocking(
                        self.vector_service.search_many,
                        [collection], query_vector, size=request_size, filters=filters,
                    )
                except Exception as exc:  # noqa: BLE001 - isolate the external provider.
                    self._handle_scoped_provider_failure("milvus", exc)
                else:
                    vector_hits = _merge_scoped_hits(
                        vector_hits, batch, candidate, shops, candidate_size,
                        smaller_scores_first=smaller_vector_scores_first,
                    )

        return await self._afinish_retrieval(
            agent, query, size, candidate_size, lexical_hits, vector_hits,
            indices=indices, started=started, rerank_query=rerank_query or original_query or query,
            scoped=True,
        )

    def _scoped_candidates(
        self, agent: str, capabilities: list[str] | None, scopes: list[str] | None,
        shop_ids: Iterable[int] | None, package_ids: Iterable[int] | None,
    ) -> tuple[set[int] | None, set[int], list[CandidateSearchScope], list[CandidateSearchScope]]:
        selected = set(scopes if scopes is not None else self._scopes_for_agent(agent, capabilities))
        shops = None if shop_ids is None else _candidate_ids(shop_ids)
        packages = _candidate_ids(package_ids or ())
        shop_scopes: list[CandidateSearchScope] = []
        package_scopes: list[CandidateSearchScope] = []
        if shops:
            if "shops" in selected:
                shop_scopes.append("shops")
            if "reviews" in selected:
                shop_scopes.append("reviews")
        if packages and (shops is None or shops):
            if "packages" in selected:
                package_scopes.append("packages")
            if "reviews" in selected and shops is None:
                package_scopes.append("reviews")
        return shops, packages, shop_scopes, package_scopes

    async def _blocking(self, function, *args, **kwargs):
        # These clients include support for local Milvus Lite and legacy Elasticsearch.
        pool = get_tool_pool(self.settings.tool_max_concurrent_calls, namespace="rag")
        async with _async_retrieval_deadline():
            return await asyncio.wrap_future(pool.submit(partial(function, *args, **kwargs)))

    def _handle_scoped_provider_failure(self, provider: str, exc: Exception) -> None:
        if self.strict or isinstance(exc, ToolBudgetExceeded):
            raise exc
        logger.warning("rag_scoped_provider_failed provider=%s error=%s", provider, type(exc).__name__)

    def _finish_retrieval(
        self,
        agent: str,
        query: str,
        size: int,
        candidate_size: int,
        lexical_hits: list[SearchHit],
        vector_hits: list[SearchHit],
        *,
        indices: list[str],
        started: float,
        rerank_query: str,
        filters: SearchFilters | None = None,
        scoped: bool = False,
    ) -> RetrievalResult:
        fused_hits = self._fuse_hits(lexical_hits, vector_hits, scoped)
        if scoped:
            _check_scoped_deadline()
        rerank_result = self.reranker.rerank(
            rerank_query,
            fused_hits,
            size=candidate_size,
        )
        if scoped:
            _check_scoped_deadline()
        reranked_hits = rerank_result.hits
        legacy_recommendation = agent == "recommend" and not scoped
        if legacy_recommendation and filters is not None:
            reranked_hits = self._with_shop_price_evidence(reranked_hits, filters)
        return self._retrieval_result(
            agent, query, size, lexical_hits, vector_hits, fused_hits, rerank_result, reranked_hits,
            indices=indices, started=started, filters=filters, legacy_recommendation=legacy_recommendation,
        )

    async def _afinish_retrieval(
        self,
        agent: str,
        query: str,
        size: int,
        candidate_size: int,
        lexical_hits: list[SearchHit],
        vector_hits: list[SearchHit],
        *,
        indices: list[str],
        started: float,
        rerank_query: str,
        filters: SearchFilters | None = None,
        scoped: bool = False,
    ) -> RetrievalResult:
        fused_hits = self._fuse_hits(lexical_hits, vector_hits, scoped)
        async with _async_retrieval_deadline():
            rerank_result = await self.reranker.arerank(rerank_query, fused_hits, size=candidate_size)
        reranked_hits = rerank_result.hits
        legacy_recommendation = agent == "recommend" and not scoped
        if legacy_recommendation and filters is not None:
            reranked_hits = await self._blocking(self._with_shop_price_evidence, reranked_hits, filters)
        return self._retrieval_result(
            agent, query, size, lexical_hits, vector_hits, fused_hits, rerank_result, reranked_hits,
            indices=indices, started=started, filters=filters, legacy_recommendation=legacy_recommendation,
        )

    def _fuse_hits(self, lexical_hits, vector_hits, scoped) -> list[SearchHit]:
        if lexical_hits and vector_hits:
            fused_hits = reciprocal_rank_fusion(
                [("bm25", lexical_hits), ("vector", vector_hits)],
                rank_constant=self.settings.rag_rrf_k,
            )
            if scoped:
                fused_hits.sort(key=lambda hit: (-hit.score, hit.id))
        else:
            fused_hits = lexical_hits or vector_hits
        return fused_hits

    def _retrieval_result(
        self,
        agent: str,
        query: str,
        size: int,
        lexical_hits: list[SearchHit],
        vector_hits: list[SearchHit],
        fused_hits: list[SearchHit],
        rerank_result: RerankResult,
        reranked_hits: list[SearchHit],
        *,
        indices: list[str],
        started: float,
        filters: SearchFilters | None,
        legacy_recommendation: bool,
    ) -> RetrievalResult:
        hits = (
            self._diversify(
                reranked_hits, size=size, max_per_source=2,
                require_shop_price=filters is not None and (
                    filters.min_avg_price_cents is not None or filters.max_avg_price_cents is not None))
            if legacy_recommendation
            else reranked_hits[:size]
        )
        mode = _retrieval_mode(
            has_lexical=bool(lexical_hits),
            has_vector=bool(vector_hits),
            rerank_applied=rerank_result.applied,
        )
        logger.info(
            "rag_retrieval_completed agent=%s mode=%s indices=%s bm25=%s vector=%s "
            "fused=%s hits=%s latency_ms=%.2f",
            agent,
            mode,
            ",".join(indices),
            len(lexical_hits),
            len(vector_hits),
            len(fused_hits),
            len(hits),
            (monotonic() - started) * 1000,
        )
        return RetrievalResult(
            agent=agent,
            query=query,
            hits=hits,
            mode=mode,
            candidate_counts={
                "bm25": len(lexical_hits),
                "vector": len(vector_hits),
                "fused": len(fused_hits),
            },
        )

    def _with_shop_price_evidence(
        self, hits: list[SearchHit], filters: SearchFilters,
    ) -> list[SearchHit]:
        minimum, maximum = filters.min_avg_price_cents, filters.max_avg_price_cents
        if minimum is None and maximum is None:
            return hits

        # A package total or an unpriced review cannot prove a per-person budget.
        # Link the actual shop document, preserving its source as separate evidence.
        shops: dict[str, SearchHit | None] = {}
        selected: list[SearchHit] = []
        for hit in hits:
            if hit.id.startswith("shop-"):
                if _matches_avg_price(hit, filters):
                    selected.append(hit)
                continue
            shop_id = hit.metadata.get("shopId")
            if type(shop_id) is not int or shop_id <= 0:
                continue
            key = f"shop-{shop_id}"
            if key not in shops:
                document = self.search_service.get_document(self.settings.es_index_shop, key)
                shops[key] = (SearchHit(**document.model_dump(), score=hit.score,
                                       retrieval_scores={"related": hit.score})
                              if document is not None and document.id == key
                              and document.metadata.get("shopId") == shop_id else None)
            shop = shops[key]
            if shop is not None and _matches_avg_price(shop, filters):
                selected.extend([shop, hit])
        return selected

    @staticmethod
    def _scopes_for_agent(
        agent: str,
        capabilities: list[str] | None,
    ) -> list[str]:
        if agent == "recommend":
            return recommend_scopes_for_capabilities(capabilities)
        if agent == "support":
            return ["rules"]
        return []

    @staticmethod
    def _diversify(
        candidates: list[SearchHit],
        *,
        size: int,
        max_per_source: int,
        require_shop_price: bool = False,
    ) -> list[SearchHit]:
        selected: list[SearchHit] = []
        source_counts: dict[str, int] = {}
        seen_ids: set[str] = set()
        for hit in candidates:
            if hit.id in seen_ids:
                continue
            if (require_shop_price and not hit.id.startswith("shop-")
                    and f'shop-{hit.metadata.get("shopId")}' not in seen_ids):
                continue
            count = source_counts.get(hit.source, 0)
            if count >= max_per_source:
                continue
            selected.append(hit)
            seen_ids.add(hit.id)
            source_counts[hit.source] = count + 1
            if len(selected) >= size:
                break
        return selected


def _check_scoped_deadline() -> None:
    if (remaining := _retrieval_seconds_remaining()) is not None and remaining <= 0:
        raise ToolBudgetExceeded("scoped retrieval time budget exhausted")


def _retrieval_seconds_remaining() -> float | None:
    deadline = CURRENT_TOOL_DEADLINE.get()
    budget = CURRENT_TOOL_BUDGET.get()
    if budget is not None:
        return budget.remaining()
    return deadline - monotonic() if deadline is not None else None


@asynccontextmanager
async def _async_retrieval_deadline():
    remaining = _retrieval_seconds_remaining()
    if remaining is not None and remaining <= 0:
        raise ToolBudgetExceeded("scoped retrieval time budget exhausted")
    timeout = asyncio.timeout(remaining)
    try:
        async with timeout:
            yield
    except TimeoutError as exc:
        if timeout.expired():
            raise ToolBudgetExceeded("scoped retrieval time budget exhausted") from exc
        raise
    _check_scoped_deadline()


def _candidate_ids(values: Iterable[int]) -> set[int]:
    return {value for value in values if type(value) is int and value > 0}


def _candidate_batches(
    shops: set[int],
    packages: set[int],
    shop_scopes: list[CandidateSearchScope],
    package_scopes: list[CandidateSearchScope],
) -> Iterator[CandidateIdFilter]:
    if shop_scopes:
        for batch in batched(sorted(shops), CANDIDATE_ID_BATCH_SIZE):
            yield CandidateIdFilter(entity="shop", scopes=shop_scopes, ids=list(batch))
    if package_scopes:
        for batch in batched(sorted(packages), CANDIDATE_ID_BATCH_SIZE):
            yield CandidateIdFilter(entity="package", scopes=package_scopes, ids=list(batch))


def _merge_scoped_hits(
    previous: list[SearchHit],
    new: list[SearchHit],
    candidate: CandidateIdFilter,
    allowed_shops: set[int] | None,
    size: int,
    *,
    smaller_scores_first: bool = False,
) -> list[SearchHit]:
    batch_ids = set(candidate.ids)
    eligible = [
        hit for hit in new
        if math.isfinite(hit.score) and _matches_candidate(hit, candidate, batch_ids, allowed_shops)
    ]
    ranked = sorted(
        [*previous, *eligible],
        key=lambda hit: (hit.score if smaller_scores_first else -hit.score, hit.id),
    )
    unique: dict[str, SearchHit] = {}
    for hit in ranked:
        unique.setdefault(hit.id, hit)
    return list(unique.values())[:size]


def _matches_candidate(
    hit: SearchHit,
    candidate: CandidateIdFilter,
    batch_ids: set[int],
    allowed_shops: set[int] | None,
) -> bool:
    related_id = hit.metadata.get(candidate.metadata_field)
    if type(related_id) is not int or related_id not in batch_ids:
        return False
    if candidate.entity == "package" and allowed_shops is not None:
        shop_id = hit.metadata.get("shopId")
        if type(shop_id) is not int or shop_id not in allowed_shops:
            return False
    if f"{candidate.entity}s" in candidate.scopes and hit.id == f"{candidate.entity}-{related_id}":
        return True
    review_id = hit.metadata.get("reviewId")
    return (
        "reviews" in candidate.scopes
        and type(review_id) is int and review_id > 0
        and hit.id == f"review-{review_id}"
    )


def _matches_avg_price(hit: SearchHit, filters: SearchFilters) -> bool:
    price = hit.metadata.get("avgPrice")
    return (type(price) in (int, float) and price >= 0
            and (filters.min_avg_price_cents is None or price >= filters.min_avg_price_cents)
            and (filters.max_avg_price_cents is None or price <= filters.max_avg_price_cents))


def _embedding_query(query: str, original_query: str | None) -> str:
    if not original_query or original_query.strip() == query.strip():
        return query
    return f"{query}\n{original_query}"


def _retrieval_mode(
    *,
    has_lexical: bool,
    has_vector: bool,
    rerank_applied: bool,
) -> str:
    if has_lexical and has_vector:
        base = "hybrid_rrf"
    elif has_vector:
        base = "vector"
    else:
        base = "bm25"
    return f"{base}_rerank" if rerank_applied else base
