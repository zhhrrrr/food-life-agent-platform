import asyncio
import logging
import math
from typing import Any

import httpx
from pydantic import BaseModel, Field

from app.core.config import Settings, get_settings
from app.llm.embedding_model import SILICONFLOW_OPENAI_COMPATIBLE_BASE_URL
from app.llm.transport import provider_async_client, provider_http_client
from app.search.schemas import SearchHit
from app.tools.budget import bounded_http_timeout

logger = logging.getLogger("food_agent.rag.reranker")


class RerankResult(BaseModel):
    hits: list[SearchHit] = Field(default_factory=list)
    applied: bool = False


class RagReranker:
    def __init__(
        self,
        settings: Settings | None = None,
        http_client: Any | None = None,
        *, strict: bool = False, async_http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.http_client = http_client
        self.async_http_client = async_http_client
        self.strict = strict

    def rerank(
        self,
        query: str,
        hits: list[SearchHit],
        *,
        size: int,
    ) -> RerankResult:
        request = self._request(query, hits)
        if request is None:
            return RerankResult(hits=hits[:size])
        url, options = request
        try:
            response = self._post(url, **options)
            return self._apply_response(response, hits, size)
        except (httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            if self.strict:
                raise
            return self._fallback(exc, hits, size)

    async def arerank(self, query: str, hits: list[SearchHit], *, size: int) -> RerankResult:
        request = self._request(query, hits)
        if request is None:
            return RerankResult(hits=hits[:size])
        url, options = request
        client = self.async_http_client or provider_async_client(self.settings.model_trust_env)
        try:
            timeout = bounded_http_timeout(self.settings.rag_rerank_timeout_seconds)
            async with asyncio.timeout(timeout):
                response = await client.post(url, timeout=timeout, **options)
            return self._apply_response(response, hits, size)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, TimeoutError) as exc:
            if self.strict:
                raise
            return self._fallback(exc, hits, size)

    def _request(self, query: str, hits: list[SearchHit]) -> tuple[str, dict[str, Any]] | None:
        if not self.settings.rag_rerank_enabled or (not hits and not self.strict):
            return None

        api_key = (
            self.settings.rag_rerank_api_key.strip()
            or self.settings.embedding_api_key.strip()
        )
        if not api_key:
            if self.strict:
                raise RuntimeError("Enabled rerank evaluation requires an API key")
            logger.warning("rag_rerank_skipped reason=missing_api_key")
            return None

        if not hits:
            return None

        base_url = (
            self.settings.rag_rerank_base_url.strip()
            or self.settings.embedding_base_url.strip()
            or SILICONFLOW_OPENAI_COMPATIBLE_BASE_URL
        )
        payload = {
            "model": self.settings.rag_rerank_model,
            "query": query,
            "documents": [_rerank_text(hit) for hit in hits],
            "top_n": len(hits),
            "return_documents": False,
        }
        return f"{base_url.rstrip('/')}/rerank", {
            "headers": {"Authorization": f"Bearer {api_key}"}, "json": payload,
        }

    def _apply_response(self, response: httpx.Response, hits: list[SearchHit], size: int) -> RerankResult:
        response.raise_for_status()
        reranked = self._map_results(hits, response.json().get("results", []))
        relevant = [
            hit
            for hit in reranked
            if hit.retrieval_scores.get("rerank", -1.0)
            >= self.settings.rag_rerank_min_score
        ]
        return RerankResult(hits=relevant[:size], applied=True)

    @staticmethod
    def _fallback(exc: Exception, hits: list[SearchHit], size: int) -> RerankResult:
        logger.warning("rag_rerank_failed error=%s", type(exc).__name__)
        return RerankResult(hits=hits[:size])

    def _post(self, url: str, **kwargs: Any) -> Any:
        client = self.http_client or provider_http_client(self.settings.model_trust_env)
        return client.post(
            url,
            timeout=self.settings.rag_rerank_timeout_seconds,
            **kwargs,
        )

    @staticmethod
    def _map_results(
        hits: list[SearchHit],
        results: list[dict[str, Any]],
    ) -> list[SearchHit]:
        if not results:
            raise ValueError("rerank response contains no results")
        reranked: list[SearchHit] = []
        used_indices: set[int] = set()
        for result in results:
            index = int(result["index"])
            score = float(result["relevance_score"])
            if not math.isfinite(score) or not 0.0 <= score <= 1.0:
                raise ValueError("rerank response contains an invalid relevance score")
            if index < 0 or index >= len(hits) or index in used_indices:
                raise ValueError("rerank response contains an invalid document index")
            used_indices.add(index)
            hit = hits[index]
            reranked.append(
                hit.model_copy(
                    update={
                        "score": score,
                        "retrieval_scores": {
                            **hit.retrieval_scores,
                            "rerank": score,
                        },
                    }
                )
            )
        reranked.extend(hit for index, hit in enumerate(hits) if index not in used_indices)
        return reranked


def _rerank_text(hit: SearchHit) -> str:
    return f"{hit.title}\n{hit.content}"[:12000]
