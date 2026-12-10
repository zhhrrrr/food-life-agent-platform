from typing import Any

import pytest

from app.core.config import Settings
from app.search.schemas import SearchDocument, SearchFilters
from app.vector.collection_names import collection_aliases_for_scopes
from app.vector.milvus_service import MilvusVectorService


class FakeIterator:
    def __init__(self, pages: list[list[dict[str, str]]]) -> None:
        self.pages = pages
        self.closed = False

    def next(self) -> list[dict[str, str]]:
        return self.pages.pop(0)

    def close(self) -> None:
        self.closed = True


class FakeMilvusClient:
    def __init__(self) -> None:
        self.inserted: list[dict[str, Any]] = []
        self.flush_count = 0
        self.search_request: dict[str, Any] | None = None
        self.aliases: dict[str, str] = {}
        self.create_request: dict[str, Any] | None = None
        self.loaded = True
        self.load_count = 0
        self.field_names = {"id", "embedding", "content_hash", "embedding_hash"}
        self.stored: dict[str, dict[str, Any]] = {}
        self.read_request: dict[str, Any] = {}

    def create_collection(self, **kwargs: Any) -> None:
        self.create_request = kwargs

    def insert(self, **kwargs: Any) -> dict[str, int]:
        self.inserted.extend(kwargs["data"])
        return {"insert_count": len(kwargs["data"])}

    def upsert(self, **kwargs: Any) -> dict[str, int]:
        for row in kwargs["data"]:
            if "embedding_hash" in row and "embedding_hash" not in self.field_names:
                raise ValueError("unexpected embedding_hash field")
            self.stored[row["id"]] = row
        return {"upsert_count": len(kwargs["data"])}

    def describe_collection(self, **kwargs: Any) -> dict[str, Any]:
        return {"fields": [{"name": name} for name in self.field_names]}

    def get(self, **kwargs: Any) -> list[dict[str, Any]]:
        self.read_request = kwargs
        assert set(kwargs["output_fields"]) <= self.field_names
        return [
            {key: self.stored[identifier].get(key) for key in kwargs["output_fields"]}
            for identifier in kwargs["ids"]
            if identifier in self.stored
        ]

    def flush(self, **kwargs: Any) -> None:
        self.flush_count += 1

    def search(self, **kwargs: Any) -> list[list[dict[str, Any]]]:
        self.search_request = kwargs
        return [[
            {
                "id": "package-1",
                "distance": 0.91,
                "entity": {
                    "id": "package-1",
                    "title": "Two-person dinner",
                    "content": "Hot pot set",
                    "source": "food_package_index",
                    "metadata": {"price": 9900},
                },
            },
            {
                "id": "package-noise",
                "distance": 0.1,
                "entity": {
                    "id": "package-noise",
                    "title": "Noise",
                    "content": "Unrelated",
                    "source": "food_package_index",
                    "metadata": {},
                },
            },
        ]]

    def query(self, **kwargs: Any) -> list[dict[str, str]]:
        return []

    def query_iterator(self, **kwargs: Any) -> FakeIterator:
        return FakeIterator([[{"id": "package-1"}], []])

    def describe_alias(self, *, alias: str, **kwargs: Any) -> dict[str, str]:
        if alias not in self.aliases:
            raise RuntimeError("alias missing")
        return {"collection_name": self.aliases[alias]}

    def create_alias(self, *, alias: str, collection_name: str, **kwargs: Any) -> None:
        self.aliases[alias] = collection_name

    def alter_alias(self, *, alias: str, collection_name: str, **kwargs: Any) -> None:
        self.aliases[alias] = collection_name

    def load_collection(self, **kwargs: Any) -> None:
        self.loaded = True
        self.load_count += 1

    def get_load_state(self, **kwargs: Any) -> dict[str, str]:
        return {"state": "Loaded" if self.loaded else "NotLoad"}


def _document() -> SearchDocument:
    return SearchDocument(
        id="package-1",
        title="Two-person dinner",
        content="Hot pot set",
        source="food_package_index",
        category="hot pot",
        metadata={
            "price": 9900,
            "status": 1,
            "validStartTime": "2026-01-01T00:00:00+08:00",
        },
    )


def test_milvus_collection_has_vector_and_reconciliation_fields() -> None:
    client = FakeMilvusClient()
    service = MilvusVectorService(
        Settings(milvus_enabled=True, rag_embedding_dimensions=3),
        client=client,
    )

    collection = service.create_rebuild_collection("food_package_vectors")

    assert collection.startswith("food_package_vectors_v")
    assert client.create_request is not None
    schema = client.create_request["schema"]
    assert {field.name for field in schema.fields} == {
        "id",
        "embedding",
        "title",
        "content",
        "source",
        "metadata",
        "content_hash",
        "embedding_hash",
        "status",
        "valid_start",
        "valid_end",
        "price",
    }
    embedding = next(field for field in schema.fields if field.name == "embedding")
    assert embedding.params["dim"] == 3


def test_milvus_rows_store_vectors_and_filterable_business_fields() -> None:
    client = FakeMilvusClient()
    service = MilvusVectorService(
        Settings(milvus_enabled=True, rag_embedding_dimensions=3),
        client=client,
    )

    assert service.index_documents("food_package_vectors_v1", [_document()], [[1.0, 0.0, 0.0]]) == (1, 0)

    row = client.inserted[0]
    assert row["embedding"] == [1.0, 0.0, 0.0]
    assert row["status"] == 1
    assert row["price"] == 9900
    assert len(row["content_hash"]) == 64
    assert len(row["embedding_hash"]) == 64
    assert row["embedding_hash"] != row["content_hash"]
    assert row["valid_start"] > 0
    assert client.flush_count == 1


def test_milvus_reads_reusable_vectors_with_strong_consistency() -> None:
    client = FakeMilvusClient()
    service = MilvusVectorService(
        Settings(milvus_enabled=True, rag_embedding_dimensions=3, milvus_consistency_level="Eventually"),
        client=client,
    )
    document = _document()
    vector = [1.0, 0.0, 0.0]
    assert service.upsert_document("alias", document, vector)

    updated = document.model_copy(update={"metadata": {"price": 8900, "status": 1}})
    assert service.document_state("alias", document).matches
    state = service.document_state("alias", updated)
    assert not state.matches
    assert state.reusable_vector == vector
    assert client.read_request["consistency_level"] == "Strong"
    assert service.upsert_document("alias", updated, state.reusable_vector)
    assert client.stored[document.id]["price"] == 8900


@pytest.mark.parametrize("vector", [[1.0], [float("nan"), 1.0, 0.0], [0.0, 0.0, 0.0], None])
def test_milvus_rejects_invalid_stored_vectors(vector: Any) -> None:
    client = FakeMilvusClient()
    service = MilvusVectorService(Settings(milvus_enabled=True, rag_embedding_dimensions=3), client=client)
    document = _document()
    assert service.upsert_document("alias", document, [1.0, 0.0, 0.0])
    client.stored[document.id]["embedding"] = vector

    state = service.document_state("alias", document)

    assert not state.matches
    assert state.reusable_vector is None


def test_milvus_legacy_alias_accepts_writes_and_checks_full_document() -> None:
    client = FakeMilvusClient()
    client.field_names.remove("embedding_hash")
    service = MilvusVectorService(Settings(milvus_enabled=True, rag_embedding_dimensions=3), client=client)
    document = _document()

    assert service.upsert_document("alias", document, [1.0, 0.0, 0.0])

    assert "embedding_hash" not in client.stored[document.id]
    state = service.document_state("alias", document)
    assert state.matches
    assert state.reusable_vector is None
    assert "embedding_hash" not in client.read_request["output_fields"]


@pytest.mark.parametrize("changed", [
    {"embedding_model": "different-model"},
    {"embedding_provider": "siliconflow"},
    {"embedding_base_url": "https://embeddings.example/v1"},
    {"embedding_revision": "deployment-2"},
    {"rag_embedding_dimensions": 4},
])
def test_milvus_embedding_configuration_changes_invalidate_matching_document(changed: dict) -> None:
    client = FakeMilvusClient()
    settings = Settings(milvus_enabled=True, rag_embedding_dimensions=3)
    document = _document()
    original = MilvusVectorService(settings, client=client)
    assert original.upsert_document("alias", document, [1.0, 0.0, 0.0])
    upgraded = MilvusVectorService(settings.model_copy(update=changed), client=client)

    state = upgraded.document_state("alias", document)

    assert not state.matches
    assert state.reusable_vector is None


def test_milvus_explicit_flush_can_be_disabled_for_lite() -> None:
    client = FakeMilvusClient()
    service = MilvusVectorService(
        Settings(
            milvus_enabled=True,
            milvus_flush_after_write=False,
            rag_embedding_dimensions=3,
        ),
        client=client,
    )

    assert service.index_documents(
        "food_package_vectors_v1",
        [_document()],
        [[1.0, 0.0, 0.0]],
    ) == (1, 0)
    assert client.flush_count == 0


def test_milvus_search_uses_alias_cosine_and_scalar_filters() -> None:
    client = FakeMilvusClient()
    client.loaded = False
    service = MilvusVectorService(Settings(milvus_enabled=True), client=client)

    hits = service.search_many(
        ["food_package_vectors"],
        [1.0, 0.0],
        size=5,
        filters=SearchFilters(min_price_cents=5_000, max_price_cents=10_000),
    )

    assert hits[0].id == "package-1"
    assert [hit.id for hit in hits] == ["package-1"]
    assert hits[0].score == 0.91
    assert client.search_request is not None
    assert client.search_request["collection_name"] == "food_package_vectors"
    assert client.search_request["search_params"] == {"metric_type": "COSINE"}
    assert "price >= 5000" in client.search_request["filter"]
    assert "price <= 10000" in client.search_request["filter"]
    assert "valid_end" in client.search_request["filter"]
    assert client.load_count == 1


def test_milvus_applies_price_bounds_by_collection_semantics() -> None:
    filters = SearchFilters(
        max_avg_price_cents=10_000,
        max_item_price_cents=20_000,
    )

    shop_expression = MilvusVectorService._filter_expression(
        filters, "food_shop_vectors"
    )
    package_expression = MilvusVectorService._filter_expression(
        filters, "food_package_vectors"
    )
    review_expression = MilvusVectorService._filter_expression(
        filters, "food_review_vectors"
    )

    assert "price <= 10000" in shop_expression
    assert "price <= 20000" in package_expression
    assert "price <=" not in review_expression


def test_milvus_alias_promotes_new_collection_and_returns_previous() -> None:
    client = FakeMilvusClient()
    client.aliases["food_shop_vectors"] = "food_shop_vectors_v1"
    service = MilvusVectorService(Settings(milvus_enabled=True), client=client)

    previous = service.promote_collection("food_shop_vectors", "food_shop_vectors_v2")

    assert previous == "food_shop_vectors_v1"
    assert client.aliases["food_shop_vectors"] == "food_shop_vectors_v2"


def test_collection_aliases_follow_selected_scopes() -> None:
    aliases = collection_aliases_for_scopes(
        Settings(),
        ["reviews", "shops", "reviews"],
    )

    assert aliases == ["food_review_vectors", "food_shop_vectors"]
