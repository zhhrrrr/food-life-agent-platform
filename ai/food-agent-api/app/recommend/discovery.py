"""Structured discovery using allowlisted, budgeted business reads."""
from __future__ import annotations

import re
from decimal import Decimal
from typing import Annotated, Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, ValidationError, model_validator
from pydantic.alias_generators import to_camel

from app.core.config import Settings
from app.search.schemas import SearchDocument, SearchHit
from app.tools.executor import ToolExecutor
from app.tools.models import ToolCall, ToolContext, ToolSpec
from app.tools.registry import ToolRegistry
from app.trade.gateway_client import GatewayQueryResult, TradeGatewayClient

DiscoveryEntity = Literal["shop", "package"]
DiscoverySort = Literal["relevance", "rating", "price_asc", "price_desc", "sales_desc"]
QueryMode = Literal["structured", "semantic", "hybrid"]
DISCOVERY_TOOL = "recommend_discover_business"
SHOP_SNAPSHOT_TOOL = "recommend_shop_snapshots"


class DiscoveryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)

    entity: DiscoveryEntity = "shop"
    areas: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(default_factory=list, max_length=10)
    min_price_cents: int | None = Field(default=None, ge=0)
    max_price_cents: int | None = Field(default=None, ge=0)
    min_avg_price_cents: int | None = Field(default=None, ge=0)
    max_avg_price_cents: int | None = Field(default=None, ge=0)
    min_rating: float | None = Field(default=None, ge=0, le=5)
    shop_ids: list[PositiveInt] = Field(default_factory=list, max_length=500)
    package_ids: list[PositiveInt] = Field(default_factory=list, max_length=500)
    sort: DiscoverySort = "relevance"
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=5, ge=1, le=500)
    ids_only: bool = False
    after_id: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_query(self) -> DiscoveryQuery:
        if not self.ids_only and (self.page_size > 50 or self.after_id is not None):
            raise ValueError("result pages support at most 50 rows and use a page number")
        if self.ids_only and (self.page != 1 or self.sort != "relevance"):
            raise ValueError("candidate pages use the server's ID cursor")
        for low, high in ((self.min_price_cents, self.max_price_cents),
                          (self.min_avg_price_cents, self.max_avg_price_cents)):
            if low is not None and high is not None and low > high:
                raise ValueError("price minimum must not exceed maximum")
        return self


class DiscoveryPage(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)

    items: list[SearchDocument] = Field(default_factory=list)
    ids: list[PositiveInt] = Field(default_factory=list)
    total: int = Field(ge=0)
    next_after_id: PositiveInt | None = None


class DiscoveryUnavailable(ValueError):
    """The request cannot safely use incomplete or invalid SQL results."""


class ShopSnapshotArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    shop_ids: list[PositiveInt] = Field(min_length=1, max_length=500)


class DiscoveryReader:
    def __init__(self, client: TradeGatewayClient, settings: Settings):
        self.executor = ToolExecutor(ToolRegistry([
            ToolSpec(
                DISCOVERY_TOOL, "Read active shops or packages with database filters and sorting.",
                DiscoveryQuery, lambda args, _: client.get_discovery(
                    args.model_dump(by_alias=True, exclude_none=True),
                ), frozenset({"structured_discovery"}),
                async_handler=(lambda args, _: client.aget_discovery(
                    args.model_dump(by_alias=True, exclude_none=True),
                )) if getattr(client, "aget_discovery", None) else None,
            ),
            ToolSpec(SHOP_SNAPSHOT_TOOL, "Read current facts for the supplied active shops.",
                     ShopSnapshotArgs, lambda args, _: client.get_shop_snapshots(args.shop_ids),
                     frozenset({"shop_snapshots"}),
                     async_handler=(lambda args, _: client.aget_shop_snapshots(args.shop_ids))
                     if getattr(client, "aget_shop_snapshots", None) else None),
        ]), settings=settings)

    def _read(self, name: str, args: dict[str, object]):
        return self._checked_result(self.executor.execute(*self._call(name, args))[0])

    async def _aread(self, name: str, args: dict[str, object]):
        executions = await self.executor.aexecute(*self._call(name, args))
        return self._checked_result(executions[0])

    @staticmethod
    def _call(name, args):
        return (
            [ToolCall(name=name, arguments=args)],
            ToolContext(allowed_tool_names=frozenset({name}), argument_constraints={name: args}),
        )

    @staticmethod
    def _checked_result(execution):
        result = execution.result
        if not execution.succeeded or not isinstance(result, GatewayQueryResult) or not result.has_data:
            raise DiscoveryUnavailable("business discovery request failed")
        return result.data

    def page(self, query: DiscoveryQuery) -> DiscoveryPage:
        data = self._read(DISCOVERY_TOOL, query.model_dump(exclude_none=True))
        return self._validated_page(query, data)

    async def apage(self, query: DiscoveryQuery) -> DiscoveryPage:
        data = await self._aread(DISCOVERY_TOOL, query.model_dump(exclude_none=True))
        return self._validated_page(query, data)

    @staticmethod
    def _validated_page(query: DiscoveryQuery, data) -> DiscoveryPage:
        try:
            page = DiscoveryPage.model_validate(data)
        except ValidationError as exc:
            raise DiscoveryUnavailable("business discovery returned an invalid page") from exc
        if len(page.items) > query.page_size or len(page.ids) > query.page_size:
            raise DiscoveryUnavailable("business discovery exceeded the requested page size")
        if not query.ids_only:
            for item in page.items:
                if document_entity_id(item, query.entity) is None:
                    raise DiscoveryUnavailable("business discovery returned an invalid entity")
        return page

    def shop_snapshots(self, ids: list[int]) -> dict[int, SearchDocument]:
        rows = self._read(SHOP_SNAPSHOT_TOOL, {"shop_ids": ids})
        return self._validated_shop_snapshots(ids, rows)

    async def ashop_snapshots(self, ids: list[int]) -> dict[int, SearchDocument]:
        rows = await self._aread(SHOP_SNAPSHOT_TOOL, {"shop_ids": ids})
        return self._validated_shop_snapshots(ids, rows)

    @staticmethod
    def _validated_shop_snapshots(ids: list[int], rows) -> dict[int, SearchDocument]:
        requested = set(ids)
        if not isinstance(rows, list):
            raise DiscoveryUnavailable("business snapshots returned an invalid response")
        snapshots = {}
        try:
            for row in rows:
                item = SearchDocument.model_validate(row)
                identifier = document_entity_id(item, "shop")
                if identifier in requested:
                    snapshots[identifier] = item
        except ValidationError as exc:
            raise DiscoveryUnavailable("business snapshots returned an invalid shop") from exc
        return snapshots

    def candidate_ids(self, query: DiscoveryQuery) -> list[int]:
        cursor = 0
        accepted: list[int] = []
        while cursor is not None:
            page = self.page(_candidate_page_query(query, cursor))
            cursor = _accept_candidate_page(page, cursor, accepted)
        return accepted

    async def acandidate_ids(self, query: DiscoveryQuery) -> list[int]:
        cursor = 0
        accepted: list[int] = []
        while cursor is not None:
            page = await self.apage(_candidate_page_query(query, cursor))
            cursor = _accept_candidate_page(page, cursor, accepted)
        return accepted


def _candidate_page_query(query: DiscoveryQuery, cursor: int) -> DiscoveryQuery:
    return query.model_copy(update={
        "page": 1, "page_size": 500, "sort": "relevance", "ids_only": True, "after_id": cursor,
    })


def _accept_candidate_page(page: DiscoveryPage, cursor: int, accepted: list[int]) -> int | None:
    if any(previous >= current for previous, current in zip([cursor, *page.ids], page.ids)):
        raise DiscoveryUnavailable("business discovery returned unordered candidate IDs")
    accepted.extend(page.ids)
    if page.next_after_id is None:
        if len(accepted) < page.total:
            raise DiscoveryUnavailable("candidate scan ended before the reported population")
    elif not page.ids or page.next_after_id != page.ids[-1]:
        raise DiscoveryUnavailable("business discovery returned an invalid candidate cursor")
    return page.next_after_id


def document_entity_id(document: SearchDocument | SearchHit, entity: DiscoveryEntity) -> int | None:
    identifier = document.metadata.get(f"{entity}Id")
    if type(identifier) is int and identifier > 0 and document.id == f"{entity}-{identifier}":
        return identifier
    return None


_SORT_MARKERS: dict[DiscoverySort, tuple[str, ...]] = {
    "rating": ("评分最高", "评分排名", "评分榜", "按评分", "高分优先", "highest rated"),
    "price_asc": ("价格最低", "最便宜", "价格从低到高", "价格升序", "人均最低", "cheapest"),
    "price_desc": ("价格最高", "最贵", "价格从高到低", "价格降序", "most expensive"),
    "sales_desc": ("销量最高", "销量最多", "销量排行", "销量排名", "销量榜", "销量前", "销量top",
                   "销售榜", "按销量", "销量优先", "卖得最好", "卖得最多", "最畅销", "最热门",
                   "best selling", "best-selling"),
}
_PAGE = re.compile(r"第\s*(\d{1,6})\s*页|\bpage\s+(\d{1,6})\b", re.I)
_PAGE_SIZE = re.compile(r"每页\s*(\d{1,3})\s*(?:条|个|家|款)?|前\s*(\d{1,3})\s*(?:名|个|家|款|条)|\btop\s+(\d{1,3})\b", re.I)
_AGGREGATE = re.compile(r"多少(?:家|个|款|条)|共有多少|总数|总共有|\bhow many\b", re.I)
_STRUCTURED = re.compile(r"筛选|精确查询|列出|列表|分页", re.I)
_GLOBAL = re.compile(r"全平台|全站|全网|所有(?:商家|餐厅|套餐)|\bplatform[- ]wide\b", re.I)
_EXACT_PRICE = re.compile(
    r"(?P<field>人均(?:价格|价|消费)?|(?:套餐)?(?:总价|价格|售价))\s*"
    r"(?:恰好(?:为|是)?|等于|为|是|[:：=])\s*(?:人民币|¥)?\s*"
    r"(?P<amount>\d{1,7}(?:\.\d{1,2})?)(?:元|块钱|块(?!钱))"
    r"(?!\s*(?:券|优惠|红包|以下|以内|以上|左右|起|封顶))"
)


def exact_price(message: str) -> tuple[int, bool] | None:
    match = _EXACT_PRICE.search(normalize("NFKC", message))
    if match is None:
        return None
    return int(Decimal(match["amount"]) * 100), match["field"].startswith("人均")


def discovery_sort(message: str) -> DiscoverySort:
    normalized = message.casefold()
    return next((sort for sort, markers in _SORT_MARKERS.items()
                 if any(marker in normalized for marker in markers)), "relevance")


def discovery_pagination(message: str) -> tuple[int, int]:
    page = _PAGE.search(message)
    size = _PAGE_SIZE.search(message)
    return (max(1, int(next(value for value in page.groups() if value))) if page else 1,
            min(50, max(1, int(next(value for value in size.groups() if value)))) if size else 5)


def wants_aggregate(message: str) -> bool:
    return bool(_AGGREGATE.search(message))


def explicit_structured_request(message: str) -> bool:
    return discovery_sort(message) != "relevance" or bool(_PAGE.search(message) or _PAGE_SIZE.search(message)
                                                         or _AGGREGATE.search(message))


def asks_for_catalog(message: str) -> bool:
    return bool(_STRUCTURED.search(message))


def is_platform_wide(message: str) -> bool:
    return bool(_GLOBAL.search(message))
