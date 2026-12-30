from __future__ import annotations

import json
import math
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import (
    Bbox,
    Config,
    resolve_bbox_selector,
    validate_release,
)
from .errors import SteakScoutError
from .identity import (
    generate_ulid,
    make_fingerprint,
    normalise_state_code,
)
from .models import (
    AppCategory,
    ExclusionReason,
    PublicationState,
    Venue,
)
from .state import read_venues, write_venues
from .taxonomy import (
    has_steak_name_signal,
    is_irrelevant_category,
    map_category,
)

SOCIAL_AND_DIRECTORY_HOSTS = (
    "facebook.com",
    "fb.com",
    "instagram.com",
    "twitter.com",
    "x.com",
    "tiktok.com",
    "linkedin.com",
    "youtube.com",
    "pinterest.com",
    "snapchat.com",
    "threads.net",
    "linktr.ee",
    "google.com",
    "yelp.com",
    "tripadvisor.com",
    "zomato.com",
    "menulog.com",
    "ubereats.com",
    "doordash.com",
    "foursquare.com",
)

AMBIGUOUS_CATEGORIES = {
    AppCategory.BAR,
    AppCategory.RESTAURANT,
    AppCategory.CAFE,
    AppCategory.OTHER,
}


def _as_string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None and str(item).strip()]
    return [str(value)]


class OvertureRow(BaseModel):
    """Recorded shape of the SPEC §4.2 Overture extract query."""

    model_config = ConfigDict(extra="ignore")

    overture_id: str
    name: str
    basic_category: str | None = None
    category_primary: str | None = None
    category_path: Any = None
    overture_confidence: float | None = None
    operating_status: str | None = None
    websites: list[str] = Field(default_factory=list)
    socials: list[str] = Field(default_factory=list)
    emails: list[str] = Field(default_factory=list)
    phones: list[str] = Field(default_factory=list)
    brand_name: str | None = None
    brand_wikidata: str | None = None
    address_freeform: str | None = None
    locality: str | None = None
    region: str | None = None
    postcode: str | None = None
    lon: float | None = None
    lat: float | None = None
    release: str | None = None

    @field_validator("websites", "socials", "emails", "phones", mode="before")
    @classmethod
    def _normalise_string_lists(cls, value: Any) -> list[str]:
        return _as_string_list(value)

    @field_validator("postcode", mode="before")
    @classmethod
    def _stringify_postcode(cls, value: Any) -> str | None:
        if value is None:
            return None
        return str(value)


def _read_rows(path: Path, *, description: str) -> list[OvertureRow]:
    if not path.exists():
        raise SteakScoutError(
            f"{description} not found at {path}. "
            "Seed fixtures/overture.jsonl in the workspace or keep the cache."
        )
    rows: list[OvertureRow] = []
    with path.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                rows.append(OvertureRow.model_validate_json(stripped))
            except Exception as exc:
                raise SteakScoutError(
                    f"Invalid {description.lower()} row at line {line_number}: {exc}"
                ) from exc
    return rows


def read_overture_fixture(config: Config) -> list[OvertureRow]:
    return _read_rows(config.overture_fixture, description="Recorded Overture fixture")


def _write_cache(path: Path, rows: list[OvertureRow]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    with tmp_path.open("w", encoding="utf-8", newline="\n") as handle:
        for row in rows:
            handle.write(row.model_dump_json())
            handle.write("\n")
    tmp_path.replace(path)


def _row_matches_bbox(row: OvertureRow, bbox: Bbox) -> bool:
    # Rows without usable coordinates cannot be placed in a bbox but still need
    # evaluating so they become exclusion tombstones rather than disappearing.
    if not _has_usable_coordinates(row):
        return True
    assert row.lat is not None and row.lon is not None
    return bbox.contains(row.lat, row.lon)


def _row_matches_release(row: OvertureRow, release: str) -> bool:
    return row.release is None or row.release == release


def _extract_live_overture(bbox: Bbox, release: str) -> list[OvertureRow]:
    try:
        import duckdb  # type: ignore[import-not-found]
    except ImportError as exc:  # pragma: no cover - exercised only with live ingest
        raise SteakScoutError(
            "Live Overture ingest requires the 'duckdb' package; install project "
            "dependencies or run with --offline against a cached extract."
        ) from exc

    source = (
        f"s3://overturemaps-us-west-2/release/{release}/"
        "theme=places/type=place/*"
    )
    query = f"""
        SELECT
          id                                   AS overture_id,
          names.primary                        AS name,
          basic_category,
          taxonomy.primary                     AS category_primary,
          taxonomy.hierarchy                   AS category_path,
          confidence                           AS overture_confidence,
          operating_status,
          websites, socials, emails, phones,
          brand.names.primary                  AS brand_name,
          brand.wikidata                       AS brand_wikidata,
          addresses[1].freeform                AS address_freeform,
          addresses[1].locality                AS locality,
          addresses[1].region                  AS region,
          addresses[1].postcode                AS postcode,
          bbox.xmin                            AS lon,
          bbox.ymin                            AS lat
        FROM read_parquet('{source}')
        WHERE bbox.xmin BETWEEN ? AND ?
          AND bbox.ymin BETWEEN ? AND ?
    """
    # Confidence and operating_status are deliberately not filtered in SQL:
    # discovery records excluded Candidates as tombstones in durable state.
    connection = duckdb.connect()
    try:
        try:
            connection.execute("LOAD httpfs")
        except Exception:
            connection.execute("INSTALL httpfs")
            connection.execute("LOAD httpfs")
        cursor = connection.execute(
            query, [bbox.west, bbox.east, bbox.south, bbox.north]
        )
        columns = [column[0] for column in cursor.description]
        return [
            OvertureRow.model_validate(dict(zip(columns, values)))
            for values in cursor.fetchall()
        ]
    finally:
        connection.close()


def load_overture_extract(
    config: Config,
    *,
    bbox: Bbox,
    release: str,
    refresh: bool,
    offline: bool = False,
) -> list[OvertureRow]:
    cache_path = config.overture_extract_path(release, bbox)
    if cache_path.exists() and not refresh:
        return _read_rows(cache_path, description="Cached Overture extract")

    if offline:
        source_rows = read_overture_fixture(config)
        rows = [
            row
            for row in source_rows
            if _row_matches_release(row, release) and _row_matches_bbox(row, bbox)
        ]
    else:
        rows = _extract_live_overture(bbox, release)

    _write_cache(cache_path, rows)
    return rows


def _is_social_or_directory_host(host: str) -> bool:
    for blocked in SOCIAL_AND_DIRECTORY_HOSTS:
        if (
            host == blocked
            or host.endswith(f".{blocked}")
            or host == f"{blocked}.au"
            or host.endswith(f".{blocked}.au")
        ):
            return True
    return False


def _owned_website(row: OvertureRow) -> str | None:
    for candidate in row.websites:
        value = candidate.strip()
        if not value:
            continue
        candidate_url = value if "://" in value else f"https://{value}"
        try:
            host = (urlsplit(candidate_url).hostname or "").lower()
        except ValueError:
            continue
        if host.startswith("www."):
            host = host[4:]
        if _is_social_or_directory_host(host):
            continue
        return value
    return None


def _has_usable_coordinates(row: OvertureRow) -> bool:
    return (
        row.lat is not None
        and row.lon is not None
        and math.isfinite(row.lat)
        and math.isfinite(row.lon)
    )


def hard_exclusion_reason(
    row: OvertureRow,
    *,
    category: AppCategory,
    national_bounds: Bbox,
) -> ExclusionReason | None:
    """Apply issue #3's discovery-stage hard exclusions in criteria order."""
    status = (row.operating_status or "").strip().lower()
    if status == "permanently_closed":
        return ExclusionReason.PERMANENTLY_CLOSED

    if (
        row.overture_confidence is None
        or not math.isfinite(row.overture_confidence)
        or row.overture_confidence < 0.6
    ):
        return ExclusionReason.LOW_CONFIDENCE

    if not _has_usable_coordinates(row):
        return ExclusionReason.MISSING_COORDINATES
    assert row.lat is not None and row.lon is not None
    if not national_bounds.contains(row.lat, row.lon):
        return ExclusionReason.OUTSIDE_AUSTRALIA

    if _owned_website(row) is None:
        return ExclusionReason.NO_WEBSITE

    if is_irrelevant_category(
        row.basic_category, row.category_primary, row.category_path
    ):
        return ExclusionReason.IRRELEVANT_CATEGORY

    if category in AMBIGUOUS_CATEGORIES and not has_steak_name_signal(row.name):
        return ExclusionReason.NAME_NO_SIGNAL

    return None


def _common_updates(
    row: OvertureRow,
    *,
    category: AppCategory,
    category_raw: str | None,
    website: str | None,
    fingerprint: str,
    state_code: str,
) -> dict[str, Any]:
    usable_coordinates = _has_usable_coordinates(row)
    lat = row.lat if usable_coordinates else None
    lon = row.lon if usable_coordinates else None
    return {
        "overture_id": row.overture_id,
        "fingerprint": fingerprint,
        "name": row.name,
        "category": category,
        "category_raw": category_raw,
        "lat": lat,
        "lon": lon,
        "street": row.address_freeform,
        "suburb": row.locality,
        "postcode": row.postcode,
        "state": state_code,
        "website": website,
        "phone": row.phones[0].strip() if row.phones else None,
        "venue_confidence": row.overture_confidence,
    }


def _venue_from_row(
    row: OvertureRow,
    as_of: date,
    existing: Venue | None,
    *,
    exclusion_reason: ExclusionReason | None,
    category: AppCategory,
    website: str | None,
) -> Venue:
    category_raw = row.category_primary
    state_code = normalise_state_code(row.region)
    fingerprint = make_fingerprint(row.name, row.locality, row.postcode)
    updates = _common_updates(
        row,
        category=category,
        category_raw=category_raw,
        website=website,
        fingerprint=fingerprint,
        state_code=state_code,
    )

    if existing is None:
        if exclusion_reason is not None:
            publication_state = PublicationState.EXCLUDED
            check_tier = "T0"
            next_check_at = None
        else:
            publication_state = PublicationState.DRAFT
            check_tier = "T1"
            next_check_at = as_of
        return Venue(
            id=generate_ulid(as_of),
            overture_id_history=[row.overture_id],
            first_seen_at=as_of,
            publication_state=publication_state,
            check_tier=check_tier,
            next_check_at=next_check_at,
            exclusion_reason=exclusion_reason,
            **updates,
        )

    if exclusion_reason is not None:
        updates.update(
            {
                "publication_state": PublicationState.EXCLUDED,
                "check_tier": "T0",
                "next_check_at": None,
                "exclusion_reason": exclusion_reason,
            }
        )
    else:
        updates["exclusion_reason"] = None
        if existing.publication_state in {
            PublicationState.EXCLUDED,
            PublicationState.CLOSED,
        }:
            updates.update(
                {
                    "publication_state": PublicationState.DRAFT,
                    "check_tier": "T1",
                    "next_check_at": as_of,
                }
            )
    return existing.model_copy(update=updates)


def discover(
    config: Config,
    *,
    bbox: Bbox | str | None = None,
    state: str | None = None,
    metro: str | None = None,
    release: str | None = None,
    refresh: bool = False,
    as_of: date,
    offline: bool = False,
) -> int:
    """Turn Overture Candidates in the selected extract into Venues or tombstones."""
    resolved_bbox = resolve_bbox_selector(
        config, bbox=bbox, state=state, metro=metro
    )
    selected_release = validate_release(release or config.overture_release)
    rows = load_overture_extract(
        config,
        bbox=resolved_bbox,
        release=selected_release,
        refresh=refresh,
        offline=offline,
    )
    all_venues = read_venues(config)
    existing_by_overture = {
        venue.overture_id: venue for venue in all_venues.values()
    }

    discovered = 0
    for row in rows:
        category = map_category(
            row.basic_category, row.category_primary, row.category_path
        )
        website = _owned_website(row)
        reason = hard_exclusion_reason(
            row,
            category=category,
            national_bounds=config.national_bounds,
        )
        existing = existing_by_overture.get(row.overture_id)
        venue = _venue_from_row(
            row,
            as_of,
            existing,
            exclusion_reason=reason,
            category=category,
            website=website,
        )
        all_venues[venue.id] = venue
        existing_by_overture[row.overture_id] = venue
        if reason is None:
            discovered += 1

    write_venues(config, all_venues.values())
    return discovered
