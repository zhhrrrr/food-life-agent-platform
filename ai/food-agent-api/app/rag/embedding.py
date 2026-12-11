import asyncio
import hashlib
import json
import math
from typing import Any

from app.core.config import Settings, get_settings
from app.llm.embedding_model import build_embedding_model, resolve_embedding_base_url
from app.search.schemas import SearchDocument
from app.tools.budget import bounded_http_timeout


class RagEmbeddingService:
    def __init__(
        self,
        settings: Settings | None = None,
        model: Any | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self._model = model

    def embed_query(self, text: str) -> list[float]:
        vector = self._get_model().embed_query(text)
        return validate_embedding_vector(vector, self.settings.rag_embedding_dimensions)

    async def aembed_query(self, text: str) -> list[float]:
        model = self._model or build_embedding_model(self.settings)
        async with asyncio.timeout(bounded_http_timeout(self.settings.embedding_timeout_seconds)):
            vector = await model.aembed_query(text)
        return validate_embedding_vector(vector, self.settings.rag_embedding_dimensions)

    def embed_documents(self, documents: list[SearchDocument]) -> list[list[float]]:
        if not documents:
            return []

        vectors: list[list[float]] = []
        batch_size = self.settings.rag_embedding_batch_size
        texts = [document_embedding_text(document) for document in documents]
        model = self._get_model()
        for offset in range(0, len(texts), batch_size):
            batch = texts[offset : offset + batch_size]
            batch_vectors = model.embed_documents(batch)
            if len(batch_vectors) != len(batch):
                raise ValueError("embedding response count does not match document count")
            vectors.extend(
                validate_embedding_vector(vector, self.settings.rag_embedding_dimensions)
                for vector in batch_vectors
            )
        return vectors

    def _get_model(self) -> Any:
        if self._model is None:
            self._model = build_embedding_model(self.settings)
        return self._model


def validate_embedding_vector(vector: Any, dimensions: int) -> list[float]:
    if not isinstance(vector, (list, tuple)):
        raise TypeError("embedding vector must be a list")
    if len(vector) != dimensions:
        raise ValueError("embedding dimensions do not match RAG_EMBEDDING_DIMENSIONS")
    values = [float(value) for value in vector]
    if not all(math.isfinite(value) for value in values):
        raise ValueError("embedding vector contains a non-finite value")
    if not any(values):
        raise ValueError("embedding vector has zero norm")
    return values


def document_embedding_text(document: SearchDocument) -> str:
    parts = [document.title]
    if document.category:
        parts.append(document.category)
    parts.append(document.content)
    return "\n".join(part.strip() for part in parts if part.strip())[:12000]


def document_embedding_hash(document: SearchDocument, settings: Settings) -> str:
    payload = {
        "text": document_embedding_text(document),
        "provider": settings.embedding_provider.strip().lower(),
        "model": settings.embedding_model,
        "revision": settings.embedding_revision,
        "base_url": resolve_embedding_base_url(settings),
        "dimensions": settings.rag_embedding_dimensions,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()
