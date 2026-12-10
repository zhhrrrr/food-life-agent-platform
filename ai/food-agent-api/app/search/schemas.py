from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, PositiveInt


class SearchDocument(BaseModel):
    id: str
    title: str
    content: str
    source: str
    category: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SearchHit(BaseModel):
    id: str
    title: str
    content: str
    source: str
    score: float = 0.0
    retrieval_scores: dict[str, float] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


CandidateSearchScope = Literal["shops", "packages", "reviews"]


class CandidateIdFilter(BaseModel):
    """One bounded provider request over IDs selected by the business query."""

    entity: Literal["shop", "package"]
    scopes: list[CandidateSearchScope]
    ids: list[Annotated[int, Field(strict=True, gt=0)]] = Field(min_length=1, max_length=1000)

    @property
    def metadata_field(self) -> str:
        return f"{self.entity}Id"

    @property
    def document_ids(self) -> list[str]:
        return [f"{self.entity}-{entity_id}" for entity_id in self.ids]


class SearchFilters(BaseModel):
    shop_ids: list[PositiveInt] = Field(default_factory=list, max_length=1000)
    candidate_ids: CandidateIdFilter | None = None
    # Generic bounds are retained for callers that do not know the price semantics.
    min_price_cents: int | None = Field(default=None, ge=0)
    max_price_cents: int | None = Field(default=None, ge=0)
    min_avg_price_cents: int | None = Field(default=None, ge=0)
    max_avg_price_cents: int | None = Field(default=None, ge=0)
    min_item_price_cents: int | None = Field(default=None, ge=0)
    max_item_price_cents: int | None = Field(default=None, ge=0)
    active_only: bool = True


class Reference(BaseModel):
    id: str
    title: str
    source: str
    score: float = 0.0
