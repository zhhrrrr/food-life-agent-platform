import pytest

from app.core.config import Settings, get_settings
from app.indexing.indexer import SearchIndexer
from app.search.schemas import SearchDocument
from app.vector.milvus_service import MilvusVectorService, VectorDocumentState


class FakeExportClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int | None, int | None]] = []
        self.document_calls: list[tuple[str, int | str, str | None]] = []
        self.documents_by_scope: dict[str, list[SearchDocument]] = {}

    def fetch_documents(
        self,
        scope: str,
        limit: int | None = None,
        offset: int | None = None,
    ) -> list[SearchDocument]:
        self.calls.append((scope, limit, offset))
        documents = self.documents_by_scope.get(scope) or [
            SearchDocument(
                id=f"{scope}-1",
                title=f"{scope} title",
                content=f"{scope} content",
                source=f"food_{scope}_index",
            )
        ]
        if offset is None:
            offset = 0
        if limit is None:
            return documents[offset:]
        return documents[offset : offset + limit]

    def fetch_document(
        self,
        scope: str,
        entity_id: int | str,
        entity_type: str | None = None,
    ) -> SearchDocument | None:
        self.document_calls.append((scope, entity_id, entity_type))
        if scope == "coupons" and entity_id == "missing":
            return None
        return SearchDocument(
            id=f"{scope}-{entity_id}",
            title=f"{scope} title",
            content=f"{scope} content",
            source=f"food_{scope}_index",
        )


class FakeSearchService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.single_calls: list[tuple[str, str]] = []
        self.delete_calls: list[tuple[str, str]] = []
        self.documents: dict[str, dict[str, SearchDocument]] = {}
        self.ids_by_index: dict[str, set[str]] = {}
        self.created: list[tuple[str, str, str]] = []
        self.promoted: list[tuple[str, str]] = []
        self.discarded: list[str] = []
        self.cleaned: list[tuple[str, str, int]] = []
        self.bulk_failure = False
        self.single_failure = False

    def create_rebuild_index(self, alias: str, scope: str) -> str:
        physical_index = f"{alias}_v1"
        self.created.append((alias, scope, physical_index))
        return physical_index

    def promote_index(self, alias: str, physical_index: str) -> None:
        self.promoted.append((alias, physical_index))

    def discard_index(self, index: str) -> None:
        self.discarded.append(index)

    def cleanup_old_indices(self, alias: str, current_index: str, keep: int) -> None:
        self.cleaned.append((alias, current_index, keep))

    def refresh_index(self, index: str) -> None:
        return None

    def count_documents(self, index: str) -> int:
        return len(self.documents.get(index, {}))

    def index_documents(
        self,
        index: str,
        documents: list[SearchDocument],
    ) -> tuple[int, int]:
        self.calls.append((index, [document.id for document in documents]))
        if self.bulk_failure:
            return 0, len(documents)
        self.documents.setdefault(index, {}).update({document.id: document for document in documents})
        return len(documents), 0

    def index_document(self, index: str, document: SearchDocument) -> bool:
        self.single_calls.append((index, document.id))
        if self.single_failure:
            return False
        self.documents.setdefault(index, {})[document.id] = document
        return True

    def delete_document(self, index: str, document_id: str) -> bool:
        self.delete_calls.append((index, document_id))
        self.documents.setdefault(index, {}).pop(document_id, None)
        return True

    def get_document(self, index: str, document_id: str) -> SearchDocument | None:
        return self.documents.get(index, {}).get(document_id)

    def list_document_ids(self, index: str, size: int = 10000) -> set[str]:
        if index in self.ids_by_index:
            return self.ids_by_index[index]
        return set(self.documents.get(index, {}).keys())


class FakeEmbeddingService:
    def __init__(self) -> None:
        self.batch_sizes: list[int] = []

    def embed_documents(self, documents: list[SearchDocument]) -> list[list[float]]:
        self.batch_sizes.append(len(documents))
        return [[1.0, 0.0, 0.0] for _ in documents]


class FakeVectorService:
    def __init__(self) -> None:
        self.documents: dict[str, set[str]] = {}
        self.matching_ids: set[str] = set()
        self.created: list[tuple[str, str]] = []
        self.promoted: list[tuple[str, str]] = []
        self.discarded: list[str] = []
        self.cleaned: list[tuple[str, str, int]] = []
        self.upserts: list[tuple[str, str]] = []
        self.deletes: list[tuple[str, str]] = []
        self.rollbacks: list[tuple[str, str | None]] = []

    def create_rebuild_collection(self, alias: str) -> str:
        collection = f"{alias}_v1"
        self.created.append((alias, collection))
        return collection

    def index_documents(
        self,
        collection: str,
        documents: list[SearchDocument],
        vectors: list[list[float]],
    ) -> tuple[int, int]:
        assert len(documents) == len(vectors)
        self.documents.setdefault(collection, set()).update(document.id for document in documents)
        return len(documents), 0

    def count_documents(self, collection: str) -> int:
        return len(self.documents.get(collection, set()))

    def promote_collection(self, alias: str, collection: str) -> None:
        self.promoted.append((alias, collection))
        self.documents[alias] = set(self.documents.get(collection, set()))

    def rollback_alias(self, alias: str, previous: str | None) -> None:
        self.rollbacks.append((alias, previous))

    def discard_collection(self, collection: str) -> None:
        self.discarded.append(collection)

    def cleanup_old_collections(self, alias: str, current: str, keep: int) -> None:
        self.cleaned.append((alias, current, keep))

    def upsert_document(
        self,
        collection: str,
        document: SearchDocument,
        vector: list[float],
    ) -> bool:
        self.upserts.append((collection, document.id))
        self.documents.setdefault(collection, set()).add(document.id)
        self.matching_ids.add(document.id)
        return True

    def delete_document(self, collection: str, document_id: str) -> bool:
        self.deletes.append((collection, document_id))
        self.documents.setdefault(collection, set()).discard(document_id)
        return True

    def document_state(self, collection: str, document: SearchDocument) -> VectorDocumentState:
        return VectorDocumentState(matches=document.id in self.matching_ids)

    def list_document_ids(self, collection: str, batch_size: int = 1000) -> set[str]:
        return set(self.documents.get(collection, set()))


def test_indexer_rebuilds_selected_scopes() -> None:
    settings = Settings(legacy_promotion_indexes_enabled=True)
    export_client = FakeExportClient()
    search_service = FakeSearchService()
    indexer = SearchIndexer(
        export_client=export_client,
        search_service=search_service,
        settings=settings,
    )

    result = indexer.rebuild(scopes=["shops", "coupons"], page_size=50)

    assert result.fetched == 2
    assert result.indexed == 2
    assert result.failed == 0
    assert export_client.calls == [("shops", 50, 0), ("coupons", 50, 0)]
    assert search_service.calls == [
        ("food_shop_index_v1", ["shops-1"]),
        ("food_coupon_index_v1", ["coupons-1"]),
    ]
    assert search_service.promoted == [
        ("food_shop_index", "food_shop_index_v1"),
        ("food_coupon_index", "food_coupon_index_v1"),
    ]
    assert search_service.cleaned == [
        ("food_shop_index", "food_shop_index_v1", 2),
        ("food_coupon_index", "food_coupon_index_v1", 2),
    ]


@pytest.mark.parametrize("operation", ["rebuild", "reconcile"])
@pytest.mark.parametrize("enabled", [False, True])
def test_default_index_maintenance_scopes(operation: str, enabled: bool) -> None:
    export = FakeExportClient()
    search = FakeSearchService()
    indexer = SearchIndexer(
        export_client=export,
        search_service=search,
        settings=Settings(legacy_promotion_indexes_enabled=enabled),
    )

    result = getattr(indexer, operation)()

    expected = ["shops", "packages", "reviews"]
    if enabled:
        expected.extend(["activities", "coupons"])
    assert [scope for scope, _, _ in export.calls] == expected
    assert [scope.scope for scope in result.scopes] == [*expected, "rules"]


@pytest.mark.parametrize("operation", ["rebuild", "reconcile"])
def test_explicit_retired_scope_fails_before_any_index_writes(operation: str) -> None:
    export = FakeExportClient()
    search = FakeSearchService()
    indexer = SearchIndexer(export_client=export, search_service=search, settings=Settings())

    with pytest.raises(ValueError, match="LEGACY_PROMOTION_INDEXES_ENABLED"):
        getattr(indexer, operation)(["shops", "coupons"])

    assert export.calls == []
    assert search.created == []
    assert search.single_calls == []
    assert search.delete_calls == []


def test_explicit_legacy_delete_requires_indexing_opt_in() -> None:
    search = FakeSearchService()
    indexer = SearchIndexer(export_client=FakeExportClient(), search_service=search, settings=Settings())

    with pytest.raises(ValueError, match="LEGACY_PROMOTION_INDEXES_ENABLED"):
        indexer.sync_document("activities", 1, entity_type="GROUP_BUY", action="DELETE")

    assert search.delete_calls == []


def test_legacy_promotion_indexing_env_setting_enables_maintenance(monkeypatch) -> None:
    monkeypatch.setenv("LEGACY_PROMOTION_INDEXES_ENABLED", "true")
    assert get_settings.__wrapped__().legacy_promotion_indexes_enabled is True


def test_indexer_rebuilds_elasticsearch_and_milvus_before_promoting() -> None:
    vector_service = FakeVectorService()
    indexer = SearchIndexer(
        export_client=FakeExportClient(),
        search_service=FakeSearchService(),
        vector_service=vector_service,  # type: ignore[arg-type]
        embedding_service=FakeEmbeddingService(),  # type: ignore[arg-type]
        settings=Settings(milvus_enabled=True, rag_embedding_dimensions=3),
    )

    result = indexer.rebuild(scopes=["shops"], page_size=50)

    assert result.failed == 0
    assert vector_service.created == [("food_shop_vectors", "food_shop_vectors_v1")]
    assert vector_service.promoted == [("food_shop_vectors", "food_shop_vectors_v1")]
    assert vector_service.cleaned == [("food_shop_vectors", "food_shop_vectors_v1", 2)]


@pytest.mark.parametrize("timed_out_backend", ["elasticsearch", "milvus"])
def test_indexer_retains_both_targets_after_promotion_times_out(timed_out_backend, caplog) -> None:
    class SearchService(FakeSearchService):
        def promote_index(self, alias: str, physical_index: str) -> None:
            super().promote_index(alias, physical_index)
            if timed_out_backend == "elasticsearch":
                raise TimeoutError("alias changed before response timed out")

    class VectorService(FakeVectorService):
        def promote_collection(self, alias: str, collection: str) -> str:
            super().promote_collection(alias, collection)
            if timed_out_backend == "milvus":
                raise TimeoutError("alias changed before response timed out")
            return "food_shop_vectors_v0"

    search = SearchService()
    vector = VectorService()
    indexer = SearchIndexer(
        export_client=FakeExportClient(),
        search_service=search,
        vector_service=vector,
        embedding_service=FakeEmbeddingService(),
        settings=Settings(milvus_enabled=True, rag_embedding_dimensions=3),
    )

    with pytest.raises(TimeoutError, match="alias changed"):
        indexer.rebuild(["shops"])

    assert search.discarded == []
    assert vector.discarded == []
    assert search.cleaned == []
    assert vector.cleaned == []
    assert vector.rollbacks == []
    assert "search_rebuild_alias_repair_required" in caplog.text
    assert "food_shop_index_v1" in caplog.text
    assert "food_shop_vectors_v1" in caplog.text


def test_indexer_streams_vector_rebuild_in_bounded_batches() -> None:
    export_client = FakeExportClient()
    export_client.documents_by_scope["shops"] = [
        SearchDocument(
            id=f"shop-{index}",
            title=f"Shop {index}",
            content="Dinner",
            source="food_shop_index",
        )
        for index in range(5)
    ]
    embedding_service = FakeEmbeddingService()
    indexer = SearchIndexer(
        export_client=export_client,
        search_service=FakeSearchService(),
        vector_service=FakeVectorService(),  # type: ignore[arg-type]
        embedding_service=embedding_service,  # type: ignore[arg-type]
        settings=Settings(
            milvus_enabled=True,
            milvus_batch_size=2,
            rag_embedding_dimensions=3,
        ),
    )

    result = indexer.rebuild(scopes=["shops"], page_size=50)

    assert result.failed == 0
    assert result.indexed == 5
    assert embedding_service.batch_sizes == [2, 2, 1]


def test_indexer_rejects_unknown_scope() -> None:
    indexer = SearchIndexer(
        export_client=FakeExportClient(),
        search_service=FakeSearchService(),
        settings=Settings(),
    )

    try:
        indexer.rebuild(scopes=["orders"])
    except ValueError as exc:
        assert "unsupported search scopes: orders" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_indexer_does_not_switch_alias_when_bulk_validation_fails() -> None:
    search_service = FakeSearchService()
    search_service.bulk_failure = True
    vector_service = FakeVectorService()
    indexer = SearchIndexer(
        export_client=FakeExportClient(),
        search_service=search_service,
        vector_service=vector_service,
        embedding_service=FakeEmbeddingService(),
        settings=Settings(milvus_enabled=True, rag_embedding_dimensions=3),
    )

    result = indexer.rebuild(scopes=["shops"], page_size=50)

    assert result.failed == 1
    assert search_service.promoted == []
    assert search_service.discarded == ["food_shop_index_v1"]
    assert vector_service.promoted == []
    assert vector_service.discarded == ["food_shop_vectors_v1"]


def test_indexer_rebuilds_seeded_rule_documents_without_java_export() -> None:
    export_client = FakeExportClient()
    search_service = FakeSearchService()
    indexer = SearchIndexer(
        export_client=export_client,
        search_service=search_service,
        settings=Settings(),
    )

    result = indexer.rebuild(scopes=["rules"], page_size=3)

    assert result.fetched >= 3
    assert result.indexed == result.fetched
    assert result.failed == 0
    assert export_client.calls == []
    assert search_service.calls[0][0] == "food_rule_index_v1"
    assert search_service.calls[0][1][:3] == [
        "rule-refund-apply-window",
        "rule-refund-payment-route",
        "rule-refund-coupon-return",
    ]
    assert (
        search_service.documents["food_rule_index_v1"]["rule-refund-apply-window"].metadata[
            "doc_type"
        ]
        == "platform_rule"
    )


def test_indexer_rejects_single_rule_document_sync() -> None:
    indexer = SearchIndexer(
        export_client=FakeExportClient(),
        search_service=FakeSearchService(),
        settings=Settings(),
    )

    try:
        indexer.sync_document(scope="rules", entity_id="refund-apply-window")
    except ValueError as exc:
        assert "rules scope does not support single-document sync" in str(exc)
    else:
        raise AssertionError("expected ValueError")


def test_indexer_syncs_single_document() -> None:
    export_client = FakeExportClient()
    search_service = FakeSearchService()
    indexer = SearchIndexer(
        export_client=export_client,
        search_service=search_service,
        settings=Settings(legacy_promotion_indexes_enabled=True),
    )

    result = indexer.sync_document(scope="activities", entity_id=7, entity_type="SECKILL")

    assert result.fetched == 1
    assert result.indexed == 1
    assert export_client.document_calls == [("activities", 7, "SECKILL")]
    assert search_service.single_calls == [("food_activity_index", "activities-7")]


def test_indexer_syncs_single_document_to_milvus_before_elasticsearch() -> None:
    search_service = FakeSearchService()
    vector_service = FakeVectorService()
    indexer = SearchIndexer(
        export_client=FakeExportClient(),
        search_service=search_service,
        vector_service=vector_service,  # type: ignore[arg-type]
        embedding_service=FakeEmbeddingService(),  # type: ignore[arg-type]
        settings=Settings(
            legacy_promotion_indexes_enabled=True, milvus_enabled=True, rag_embedding_dimensions=3,
        ),
    )

    result = indexer.sync_document(scope="activities", entity_id=7, entity_type="SECKILL")

    assert result.failed == 0
    assert vector_service.upserts == [("food_activity_vectors", "activities-7")]
    assert search_service.single_calls == [("food_activity_index", "activities-7")]


def test_indexer_deletes_missing_document() -> None:
    export_client = FakeExportClient()
    search_service = FakeSearchService()
    indexer = SearchIndexer(
        export_client=export_client,
        search_service=search_service,
        settings=Settings(legacy_promotion_indexes_enabled=True),
    )

    result = indexer.sync_document(scope="coupons", entity_id="missing")

    assert result.fetched == 0
    assert result.indexed == 0
    assert result.failed == 0
    assert search_service.delete_calls == [("food_coupon_index", "coupon-template-missing")]


def test_indexer_deletes_document_from_milvus_and_elasticsearch() -> None:
    search_service = FakeSearchService()
    vector_service = FakeVectorService()
    indexer = SearchIndexer(
        export_client=FakeExportClient(),
        search_service=search_service,
        vector_service=vector_service,  # type: ignore[arg-type]
        embedding_service=FakeEmbeddingService(),  # type: ignore[arg-type]
        settings=Settings(
            legacy_promotion_indexes_enabled=True, milvus_enabled=True, rag_embedding_dimensions=3,
        ),
    )

    result = indexer.sync_document(scope="coupons", entity_id="missing")

    assert result.failed == 0
    assert vector_service.deletes == [("food_coupon_vectors", "coupon-template-missing")]
    assert search_service.delete_calls == [("food_coupon_index", "coupon-template-missing")]


def test_indexer_reconciles_pages_and_prunes_stale_documents() -> None:
    export_client = FakeExportClient()
    export_client.documents_by_scope["shops"] = [
        SearchDocument(
            id="shop-1",
            title="Shop 1",
            content="New content",
            source="food_shop_index",
        ),
        SearchDocument(
            id="shop-2",
            title="Shop 2",
            content="Fresh",
            source="food_shop_index",
        ),
    ]
    search_service = FakeSearchService()
    search_service.documents["food_shop_index"] = {
        "shop-1": SearchDocument(
            id="shop-1",
            title="Shop 1",
            content="Old content",
            source="food_shop_index",
        ),
        "shop-stale": SearchDocument(
            id="shop-stale",
            title="Closed",
            content="Closed",
            source="food_shop_index",
        ),
    }

    indexer = SearchIndexer(
        export_client=export_client,
        search_service=search_service,
        settings=Settings(),
    )

    result = indexer.reconcile(scopes=["shops"], page_size=1, prune_stale=True)

    assert result.fetched == 2
    assert result.checked == 2
    assert result.upserted == 2
    assert result.unchanged == 0
    assert result.deleted == 1
    assert result.failed == 0
    assert export_client.calls == [
        ("shops", 1, 0),
        ("shops", 1, 1),
        ("shops", 1, 2),
    ]
    assert search_service.single_calls == [
        ("food_shop_index", "shop-1"),
        ("food_shop_index", "shop-2"),
    ]
    assert search_service.delete_calls == [("food_shop_index", "shop-stale")]


def test_indexer_reconcile_keeps_unchanged_document() -> None:
    document = SearchDocument(
        id="coupon-template-1",
        title="Coupon",
        content="Discount",
        source="food_coupon_index",
    )
    export_client = FakeExportClient()
    export_client.documents_by_scope["coupons"] = [document]
    search_service = FakeSearchService()
    search_service.documents["food_coupon_index"] = {"coupon-template-1": document}

    indexer = SearchIndexer(
        export_client=export_client,
        search_service=search_service,
        settings=Settings(legacy_promotion_indexes_enabled=True),
    )

    result = indexer.reconcile(scopes=["coupons"], page_size=100, prune_stale=False)

    assert result.fetched == 1
    assert result.upserted == 0
    assert result.unchanged == 1
    assert result.deleted == 0
    assert search_service.single_calls == []
    assert search_service.delete_calls == []


def test_indexer_reconcile_repairs_missing_milvus_vector() -> None:
    document = SearchDocument(
        id="shop-1",
        title="Hot Pot",
        content="Dinner",
        source="food_shop_index",
    )
    export_client = FakeExportClient()
    export_client.documents_by_scope["shops"] = [document]
    search_service = FakeSearchService()
    search_service.documents["food_shop_index"] = {"shop-1": document}
    vector_service = FakeVectorService()
    indexer = SearchIndexer(
        export_client=export_client,
        search_service=search_service,
        vector_service=vector_service,  # type: ignore[arg-type]
        embedding_service=FakeEmbeddingService(),  # type: ignore[arg-type]
        settings=Settings(milvus_enabled=True, rag_embedding_dimensions=3),
    )

    result = indexer.reconcile(scopes=["shops"], page_size=100, prune_stale=False)

    assert result.upserted == 1
    assert result.unchanged == 0
    assert search_service.single_calls == [("food_shop_index", "shop-1")]
    assert vector_service.upserts == [("food_shop_vectors", "shop-1")]


@pytest.mark.parametrize("repair", ["sync", "scheduled_reconcile"])
def test_indexer_repairs_failed_elasticsearch_write_without_embedding_again(repair: str) -> None:
    from test_milvus_service import FakeMilvusClient

    settings = Settings(milvus_enabled=True, rag_embedding_dimensions=3)
    client = FakeMilvusClient()
    export = FakeExportClient()
    search = FakeSearchService()
    embedding = FakeEmbeddingService()
    indexer = SearchIndexer(
        export_client=export,
        search_service=search,
        vector_service=MilvusVectorService(settings, client=client),
        embedding_service=embedding,
        settings=settings,
    )
    search.single_failure = True
    assert indexer.sync_document("shops", 1).failed == 1
    assert "shops-1" in client.stored
    assert search.get_document("food_shop_index", "shops-1") is None

    search.single_failure = False
    result = (
        indexer.sync_document("shops", 1)
        if repair == "sync"
        else indexer.reconcile(["shops"], prune_stale=False)
    )

    assert result.failed == 0
    assert search.get_document("food_shop_index", "shops-1") is not None
    assert embedding.batch_sizes == [1]


@pytest.mark.parametrize("semantic_change", [False, True])
def test_indexer_reconcile_reembeds_only_when_document_input_changes(semantic_change: bool) -> None:
    from test_milvus_service import FakeMilvusClient

    settings = Settings(milvus_enabled=True, rag_embedding_dimensions=3)
    client = FakeMilvusClient()
    export = FakeExportClient()
    search = FakeSearchService()
    embedding = FakeEmbeddingService()
    indexer = SearchIndexer(
        export_client=export,
        search_service=search,
        vector_service=MilvusVectorService(settings, client=client),
        embedding_service=embedding,
        settings=settings,
    )
    assert indexer.sync_document("shops", 1).failed == 0
    original = search.get_document("food_shop_index", "shops-1")
    assert original is not None
    updated = original.model_copy(update={
        "content": "Different business description" if semantic_change else original.content,
        "metadata": {"avgPrice": 7500, "status": 1},
    })
    export.documents_by_scope["shops"] = [updated]

    result = indexer.reconcile(["shops"], prune_stale=False)

    assert result.upserted == 1
    assert search.get_document("food_shop_index", "shops-1") == updated
    assert client.stored["shops-1"]["price"] == 7500
    assert embedding.batch_sizes == ([1, 1] if semantic_change else [1])
