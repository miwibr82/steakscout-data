from __future__ import annotations

from datetime import date, datetime, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
WEEKDAY_ORDER: tuple[Weekday, ...] = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

SourceKind = Literal["pdf", "browser", "static_html", "image_ocr"]
LlmClassification = Literal[
    "steak_night",
    "steak_general",
    "not_steak",
    "uncertain",
]
ReviewReason = Literal[
    "first_trial",
    "low_confidence_offer",
    "conflicting_evidence",
    "robots_blocked",
    "ocr_failed",
    "pdf_unreadable",
    "multi_location_ambiguous",
    "possible_misgeocode",
    "crawl_truncated",
    "stale_evidence",
    "new_domain",
    "manual_check_requested",
    "site_unreachable",
]
REVIEW_PDF_UNREADABLE: ReviewReason = "pdf_unreadable"
REVIEW_OCR_FAILED: ReviewReason = "ocr_failed"
Session = Literal["lunch", "dinner", "all_day"]
SteakCut = Literal[
    "scotch_fillet",
    "eye_fillet",
    "porterhouse",
    "t_bone",
    "rump",
    "sirloin",
    "other",
]
OpeningHoursSourceKind = Literal["schema_org", "html_text", "pdf", "ocr"]
MatchedRule = Literal["overture_brand", "alias", "name_prefix"]

ULID_PATTERN = r"^[0-9A-HJKMNP-TV-Z]{26}$"


class EvidenceStatus(str, Enum):
    UNKNOWN = "unknown"
    NO_STEAK = "no_steak"
    STEAK_GENERAL = "steak_general"
    STEAK_NIGHT = "steak_night"
    BLOCKED = "blocked"
    ERROR = "error"


class PublicationState(str, Enum):
    DRAFT = "draft"
    IN_REVIEW = "in_review"
    PUBLISHED = "published"
    UNPUBLISHED = "unpublished"
    EXCLUDED = "excluded"
    CLOSED = "closed"


class AppCategory(str, Enum):
    STEAKHOUSE = "steakhouse"
    PUB = "pub"
    CLUB = "club"
    WINERY = "winery"
    BISTRO = "bistro"
    HOTEL = "hotel"
    BAR = "bar"
    RESTAURANT = "restaurant"
    CAFE = "cafe"
    OTHER = "other"


class ExclusionReason(str, Enum):
    PERMANENTLY_CLOSED = "permanently_closed"
    LOW_CONFIDENCE = "low_confidence"
    MISSING_COORDINATES = "missing_coordinates"
    OUTSIDE_AUSTRALIA = "outside_australia"
    ADDRESS_UNRESOLVED = "address_unresolved"
    NO_WEBSITE = "no_website"
    IRRELEVANT_CATEGORY = "irrelevant_category"
    NAME_NO_SIGNAL = "name_no_signal"
    BRAND_DENY = "brand_deny"
    DUPLICATE = "duplicate"


class CrawlResult(str, Enum):
    FOUND = "found"
    COMPLETE = "complete"
    TRUNCATED = "truncated"
    BLOCKED = "blocked"
    ERROR = "error"


class Special(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: list[Weekday]
    session: Session | None = None
    members_only: bool = False
    price_text: str | None = None
    price_aud: float | None = None
    deal: str
    source_url: str
    source_label: str = Field(default="Specials", max_length=40)
    page_number: int | None = None
    source_kind: SourceKind
    evidence: str = Field(max_length=200)
    last_verified_at: date

    @field_validator("days")
    @classmethod
    def _canonical_days(cls, value: list[Weekday]) -> list[Weekday]:
        return sorted(set(value), key=WEEKDAY_ORDER.index)


class SteakItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    cut: SteakCut
    weight_g: int | None = None
    price_aud: float | None = None
    source_url: str
    source_kind: SourceKind


class MenuLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    label: str = Field(max_length=40)
    has_steak: bool = False
    http_status: int | None = None
    last_verified_at: date


class SpecialHours(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    from_date: date = Field(alias="from")
    to_date: date = Field(alias="to")
    status: Literal["closed", "reduced", "normal"]
    note: str | None = None


class OpeningHours(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source_url: str
    source_label: str | None = Field(default=None, max_length=40)
    source_kind: OpeningHoursSourceKind
    checked_at: date
    timezone: str
    days: dict[str, list[list[str]]] = Field(default_factory=dict)
    notes: list[str] = Field(default_factory=list)
    special_hours: list[SpecialHours] = Field(default_factory=list)


class CrawlStats(BaseModel):
    model_config = ConfigDict(extra="forbid")

    html: int = 0
    pdfs: int = 0
    ocr_pages: int = 0
    images: int = 0
    render_ms: int = 0


class PendingLink(BaseModel):
    model_config = ConfigDict(extra="forbid")

    url: str
    kind: str
    score: float


class Venue(BaseModel):
    """Durable state for a Venue (SPEC §8)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=ULID_PATTERN)
    overture_id: str
    overture_id_history: list[str] = Field(default_factory=list)
    merged_overture_ids: list[str] = Field(default_factory=list)
    fingerprint: str
    name: str
    category: AppCategory
    category_raw: str | None = None
    basic_category: str | None = None
    category_path: list[str] | None = None
    operating_status: str | None = None
    lat: float | None = None
    lon: float | None = None
    street: str | None = None
    suburb: str | None = None
    locality_raw: str | None = None
    suburb_source: str | None = None
    postcode: str | None = None
    state: str
    timezone: str | None = None
    website: str | None = None
    websites: list[str] = Field(default_factory=list)
    socials: list[str] = Field(default_factory=list)
    phone: str | None = None
    phones: list[str] = Field(default_factory=list)
    missing_runs: int = 0
    evidence_status: EvidenceStatus = EvidenceStatus.UNKNOWN
    publication_state: PublicationState = PublicationState.DRAFT
    check_tier: str = "T1"
    next_check_at: date | None = None
    last_checked_at: date | None = None
    last_verified_at: date | None = None
    attempts: int = 0
    last_error: str | None = None
    exclusion_reason: ExclusionReason | None = None
    brand_name: str | None = None
    brand_wikidata: str | None = None
    matched_brand: str | None = None
    matched_rule: MatchedRule | None = None
    brand_rules_version: int | None = None
    brand_rules_hash: str | None = None
    offer_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    venue_confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    quality_flags: list[str] = Field(default_factory=list)
    review_reasons: list[ReviewReason] = Field(default_factory=list)
    content_hashes: dict[str, str] = Field(default_factory=dict)
    crawl_result: CrawlResult | None = None
    caps_hit: list[str] = Field(default_factory=list)
    pending_links: list[PendingLink] = Field(default_factory=list)
    crawl_stats: CrawlStats = Field(default_factory=CrawlStats)
    blocked_reason: str | None = None
    http_status: int | None = None
    specials: list[Special] = Field(default_factory=list)
    steak_items: list[SteakItem] = Field(default_factory=list)
    opening_hours: OpeningHours | None = None
    favicon_url: str | None = None
    booking_url: str | None = None
    menu_urls: list[MenuLink] = Field(default_factory=list)
    pdf_menu_urls: list[MenuLink] = Field(default_factory=list)
    link_failures: dict[str, int] = Field(default_factory=dict)
    first_seen_at: date
    # Optional LLM triage hints (SPEC §6.4, issue #11). Never authoritative for
    # price/weekday/dish/cut extraction and never published.
    llm_classification: LlmClassification | None = None
    llm_name_plausible: bool | None = None
    review_summary: str | None = None


class PublishedVenue(BaseModel):
    """Published Venue contract (SPEC §11.3)."""

    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=ULID_PATTERN)
    name: str
    category: AppCategory
    lat: float
    lon: float
    address: str
    suburb: str | None = None
    postcode: str | None = None
    state: str
    tz: str
    website: str
    phone: str | None = None
    booking_url: str | None = None
    image_url: str | None = None
    favicon_url: str | None = None
    evidence_status: Literal["steak_night", "steak_general"]
    confidence: float = Field(ge=0.0, le=1.0)
    open_days: list[Weekday] = Field(default_factory=list)
    opening_hours: OpeningHours | None = None
    specials: list[Special] = Field(default_factory=list)
    steak_items: list[SteakItem] = Field(default_factory=list)
    menu_urls: list[MenuLink] = Field(default_factory=list)
    pdf_menu_urls: list[MenuLink] = Field(default_factory=list)
    first_seen_at: date
    last_checked_at: date

    def contract_dict(self) -> dict:
        """Serialize for publication, omitting unknown opening hours."""
        data = self.model_dump(mode="json", by_alias=True)
        if self.opening_hours is None:
            data.pop("opening_hours", None)
        return data


class PublishedSnapshot(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    venues: list[PublishedVenue] = Field(default_factory=list)


class ManifestFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    encoding: Literal["gzip"]
    bytes: int
    uncompressed_bytes: int
    sha256: str
    venues: int


class ManifestCounts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    venues: int
    steak_night: int
    steak_general: int


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: int = 1
    generated_at: datetime
    overture_release: str
    bounds: list[float]
    counts: ManifestCounts
    files: list[ManifestFile] = Field(default_factory=list)
    shards: list[dict] = Field(default_factory=list)
    gazetteer: None = None
    attribution: list[str] = Field(default_factory=list)

    @field_serializer("generated_at")
    def _serialize_generated_at(self, value: datetime) -> str:
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
