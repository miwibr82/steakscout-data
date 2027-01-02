from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .brands import BrandMatch, BrandRules, load_brand_rules, match_brand
from .config import (
    Bbox,
    Config,
    resolve_bbox_selector,
    validate_release,
)
from .errors import SteakScoutError
from .geo import (
    ADDRESS_REVERSE_GEOCODED,
    POSSIBLE_MISGEOCODE,
    AddressResolution,
    GeoResolver,
    load_geo_resolver,
    timezone_for_coordinates,
)
from .identity import (
    distance_meters,
    generate_ulid,
    has_usable_coordinates,
    is_duplicate_row,
    is_fingerprint_relink,
    make_fingerprint,
    name_similarity,
    normalise_state_code,
    phones_match,
)
from .llm import LLM_NAME_PLAUSIBLE_MIN_CONFIDENCE, LlmTriage, get_llm_triage
from .models import (
    AppCategory,
    ExclusionReason,
    PublicationState,
    Venue,
)
from .schedule import is_parked, wake_venue
from .state import read_venues, update_run_record, write_venues
from .taxonomy import (
    category_path_tokens,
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
    if not has_usable_coordinates(row.lat, row.lon):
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


def _owned_website_from_list(websites: Iterable[str]) -> str | None:
    for candidate in websites:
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


def _owned_website(row: OvertureRow) -> str | None:
    return _owned_website_from_list(row.websites)


def _union_lists(*groups: Iterable[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for group in groups:
        for item in group:
            value = item.strip()
            if value and value not in seen:
                seen.add(value)
                result.append(value)
    return result


def _confidence(value: float | None) -> float:
    if value is None or not math.isfinite(value):
        return -1.0
    return value


def _row_websites(row: OvertureRow) -> list[str]:
    return [value.strip() for value in row.websites if value.strip()]


def _row_socials(row: OvertureRow) -> list[str]:
    return [value.strip() for value in row.socials if value.strip()]


def _row_phones(row: OvertureRow) -> list[str]:
    return [value.strip() for value in row.phones if value.strip()]


def _venue_phones(venue: Venue) -> list[str]:
    return _union_lists(venue.phones, [venue.phone] if venue.phone else [])


def _venue_websites(venue: Venue) -> list[str]:
    return _union_lists([venue.website] if venue.website else [], venue.websites)


@dataclass(frozen=True)
class _HardExclusionInputs:
    operating_status: str | None
    overture_confidence: float | None
    lat: float | None
    lon: float | None
    has_website: bool
    brand_denied: bool
    basic_category: str | None
    category_primary: str | None
    category_path: object
    category: AppCategory
    name: str


def _classify_hard_exclusion(
    inputs: _HardExclusionInputs, *, national_bounds: Bbox
) -> ExclusionReason | None:
    status = (inputs.operating_status or "").strip().lower()
    if status == "permanently_closed":
        return ExclusionReason.PERMANENTLY_CLOSED

    if (
        inputs.overture_confidence is None
        or not math.isfinite(inputs.overture_confidence)
        or inputs.overture_confidence < 0.6
    ):
        return ExclusionReason.LOW_CONFIDENCE

    coordinates_usable = (
        inputs.lat is not None
        and inputs.lon is not None
        and math.isfinite(inputs.lat)
        and math.isfinite(inputs.lon)
    )
    if not coordinates_usable:
        return ExclusionReason.MISSING_COORDINATES
    assert inputs.lat is not None and inputs.lon is not None
    if not national_bounds.contains(inputs.lat, inputs.lon):
        return ExclusionReason.OUTSIDE_AUSTRALIA

    if not inputs.has_website:
        return ExclusionReason.NO_WEBSITE

    # Deny applies regardless of category (SPEC §5.1.1): a mis-tagged chain is
    # still denied, so this runs before category and name-plausibility checks.
    if inputs.brand_denied:
        return ExclusionReason.BRAND_DENY

    if is_irrelevant_category(
        inputs.basic_category, inputs.category_primary, inputs.category_path
    ):
        return ExclusionReason.IRRELEVANT_CATEGORY

    if inputs.category in AMBIGUOUS_CATEGORIES and not has_steak_name_signal(
        inputs.name
    ):
        return ExclusionReason.NAME_NO_SIGNAL

    return None


def hard_exclusion_reason(
    row: OvertureRow,
    *,
    category: AppCategory,
    national_bounds: Bbox,
    brand_match: BrandMatch | None = None,
) -> ExclusionReason | None:
    """Apply discovery-stage hard exclusions in criteria order."""
    return _classify_hard_exclusion(
        _HardExclusionInputs(
            operating_status=row.operating_status,
            overture_confidence=row.overture_confidence,
            lat=row.lat,
            lon=row.lon,
            has_website=_owned_website(row) is not None,
            brand_denied=brand_match is not None and brand_match.denied,
            basic_category=row.basic_category,
            category_primary=row.category_primary,
            category_path=row.category_path,
            category=category,
            name=row.name,
        ),
        national_bounds=national_bounds,
    )


_GEO_QUALITY_FLAGS = {POSSIBLE_MISGEOCODE, ADDRESS_REVERSE_GEOCODED}


def _address_fields(
    row: OvertureRow, resolution: AddressResolution | None
) -> dict[str, Any]:
    usable_coordinates = has_usable_coordinates(row.lat, row.lon)
    lat = row.lat if usable_coordinates else None
    lon = row.lon if usable_coordinates else None
    timezone: str | None
    if resolution is not None:
        suburb = resolution.suburb
        postcode = resolution.postcode
        state = resolution.state
        locality_raw = resolution.locality_raw
        suburb_source = resolution.suburb_source
        timezone = resolution.timezone
    else:
        suburb = row.locality
        postcode = row.postcode
        state = normalise_state_code(row.region)
        locality_raw = None
        suburb_source = "overture" if row.locality else None
        timezone = (
            timezone_for_coordinates(lat, lon)
            if lat is not None and lon is not None
            else None
        )
    return {
        "lat": lat,
        "lon": lon,
        "street": row.address_freeform,
        "suburb": suburb,
        "locality_raw": locality_raw,
        "suburb_source": suburb_source,
        "postcode": postcode,
        "state": state,
        "timezone": timezone,
    }


def _common_updates(
    row: OvertureRow,
    *,
    category: AppCategory,
    category_raw: str | None,
    website: str | None,
    fingerprint: str,
    address: dict[str, Any],
) -> dict[str, Any]:
    return {
        "overture_id": row.overture_id,
        "fingerprint": fingerprint,
        "name": row.name,
        "category": category,
        "category_raw": category_raw,
        "basic_category": row.basic_category,
        "category_path": category_path_tokens(row.category_path),
        "operating_status": row.operating_status,
        **address,
        "website": website,
        "phone": next(iter(_row_phones(row)), None),
        "venue_confidence": row.overture_confidence,
        "brand_name": row.brand_name,
        "brand_wikidata": row.brand_wikidata,
    }


def _brand_provenance(
    match: BrandMatch | None, rules: BrandRules
) -> dict[str, Any]:
    return {
        "matched_brand": match.brand if match else None,
        "matched_rule": match.matched_rule if match else None,
        "brand_rules_version": rules.version,
        "brand_rules_hash": rules.content_hash,
    }


def _excluded_updates(reason: ExclusionReason) -> dict[str, Any]:
    return {
        "publication_state": PublicationState.EXCLUDED,
        "check_tier": "T0",
        "next_check_at": None,
        "exclusion_reason": reason,
    }


def _merged_link_updates(
    venue: Venue | None,
    row: OvertureRow,
    *,
    row_first: bool,
) -> dict[str, list[str]]:
    existing_websites = _venue_websites(venue) if venue is not None else []
    existing_socials = list(venue.socials) if venue is not None else []
    existing_phones = _venue_phones(venue) if venue is not None else []
    row_websites = _row_websites(row)
    row_socials = _row_socials(row)
    row_phones = _row_phones(row)
    if row_first:
        return {
            "websites": _union_lists(row_websites, existing_websites),
            "socials": _union_lists(row_socials, existing_socials),
            "phones": _union_lists(row_phones, existing_phones),
        }
    return {
        "websites": _union_lists(existing_websites, row_websites),
        "socials": _union_lists(existing_socials, row_socials),
        "phones": _union_lists(existing_phones, row_phones),
    }


def _parked_website_change_next_check(
    venue: Venue,
    resolved_website: str | None,
    *,
    as_of: date,
    exclusion_reason: ExclusionReason | None,
) -> date | None:
    if (
        exclusion_reason is None
        and venue.publication_state
        not in {PublicationState.EXCLUDED, PublicationState.CLOSED}
        and venue.website != resolved_website
        and resolved_website is not None
        and is_parked(venue, as_of)
    ):
        return wake_venue(venue, as_of).next_check_at
    return None


def _merged_id_updates(
    venue: Venue | None,
    row: OvertureRow,
    *,
    row_becomes_primary: bool,
    old_primary_was_merged: bool = False,
) -> dict[str, list[str]]:
    history = list(venue.overture_id_history) if venue is not None else []
    if venue is not None and venue.overture_id not in history:
        history.append(venue.overture_id)
    if row.overture_id not in history:
        history.append(row.overture_id)
    merged_ids = list(venue.merged_overture_ids) if venue is not None else []
    if venue is not None and venue.overture_id != row.overture_id:
        if row_becomes_primary:
            if old_primary_was_merged and venue.overture_id not in merged_ids:
                merged_ids.append(venue.overture_id)
            merged_ids = [value for value in merged_ids if value != row.overture_id]
        elif row.overture_id not in merged_ids:
            merged_ids.append(row.overture_id)
    return {
        "overture_id_history": history,
        "merged_overture_ids": merged_ids,
    }


def _venue_from_row(
    row: OvertureRow,
    as_of: date,
    existing: Venue | None,
    *,
    exclusion_reason: ExclusionReason | None,
    category: AppCategory,
    website: str | None,
    brand_match: BrandMatch | None,
    brand_rules: BrandRules,
    resolution: AddressResolution | None = None,
    merged_old_primary: bool = False,
) -> Venue:
    category_raw = row.category_primary
    address = _address_fields(row, resolution)
    fingerprint = make_fingerprint(
        row.name, address["suburb"], address["postcode"]
    )
    updates = _common_updates(
        row,
        category=category,
        category_raw=category_raw,
        website=website,
        fingerprint=fingerprint,
        address=address,
    )
    link_updates = _merged_link_updates(existing, row, row_first=True)
    resolved_website = website or _owned_website_from_list(
        link_updates["websites"]
    )
    updates.update(
        {
            **_merged_id_updates(
                existing,
                row,
                row_becomes_primary=True,
                old_primary_was_merged=merged_old_primary,
            ),
            **link_updates,
            "website": resolved_website,
            "missing_runs": 0,
        }
    )
    if existing is not None:
        # A new/changed website URL or domain wakes a parked Venue (SPEC §8.3).
        wake_date = _parked_website_change_next_check(
            existing,
            resolved_website,
            as_of=as_of,
            exclusion_reason=exclusion_reason,
        )
        if wake_date is not None:
            updates["next_check_at"] = wake_date
    quality_flags = set(existing.quality_flags if existing is not None else [])
    if resolution is not None:
        quality_flags -= _GEO_QUALITY_FLAGS
        quality_flags.update(resolution.quality_flags)
    updates["quality_flags"] = sorted(quality_flags)
    updates.update(_brand_provenance(brand_match, brand_rules))

    if existing is None:
        if exclusion_reason is not None:
            detail = _excluded_updates(exclusion_reason)
        else:
            detail = {
                "publication_state": PublicationState.DRAFT,
                "check_tier": "T1",
                "next_check_at": as_of,
                "exclusion_reason": None,
            }
        return Venue(
            id=generate_ulid(as_of),
            first_seen_at=as_of,
            **detail,
            **updates,
        )

    if exclusion_reason is not None:
        updates.update(_excluded_updates(exclusion_reason))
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


def _merge_losing_row_into_venue(
    venue: Venue,
    row: OvertureRow,
    *,
    as_of: date,
    exclusion_reason: ExclusionReason | None,
) -> Venue:
    """Keep the higher-confidence Venue while retaining the loser's identity/links."""
    link_updates = _merged_link_updates(venue, row, row_first=False)
    resolved_website = venue.website or _owned_website_from_list(
        link_updates["websites"]
    )
    updates: dict[str, Any] = {
        **_merged_id_updates(venue, row, row_becomes_primary=False),
        **link_updates,
        "website": resolved_website,
        "missing_runs": 0,
    }
    wake_date = _parked_website_change_next_check(
        venue,
        resolved_website,
        as_of=as_of,
        exclusion_reason=exclusion_reason,
    )
    if wake_date is not None:
        updates["next_check_at"] = wake_date
    if (
        venue.publication_state in {PublicationState.EXCLUDED, PublicationState.CLOSED}
        and exclusion_reason is None
    ):
        updates.update(
            {
                "publication_state": PublicationState.DRAFT,
                "check_tier": "T1",
                "next_check_at": as_of,
                "exclusion_reason": None,
            }
        )
    return venue.model_copy(update=updates)


def _find_duplicate_target(
    row: OvertureRow,
    *,
    all_venues: dict[str, Venue],
) -> Venue | None:
    row_phones = _row_phones(row)
    row_usable = has_usable_coordinates(row.lat, row.lon)
    best: tuple[tuple[Any, ...], Venue] | None = None
    for venue in all_venues.values():
        venue_phones = _venue_phones(venue)
        venue_usable = has_usable_coordinates(venue.lat, venue.lon)
        if not is_duplicate_row(
            name_a=row.name,
            name_b=venue.name,
            phone_a=row_phones,
            phone_b=venue_phones,
            lat_a=row.lat if row_usable else None,
            lon_a=row.lon if row_usable else None,
            lat_b=venue.lat if venue_usable else None,
            lon_b=venue.lon if venue_usable else None,
        ):
            continue
        phone_match = phones_match(row_phones, venue_phones)
        if row_usable and venue_usable:
            assert row.lat is not None and row.lon is not None
            assert venue.lat is not None and venue.lon is not None
            distance = distance_meters(row.lat, row.lon, venue.lat, venue.lon)
        else:
            distance = math.inf
        similarity = name_similarity(row.name, venue.name)
        key: tuple[Any, ...] = (
            0 if phone_match else 1,
            distance,
            -similarity,
            venue.id,
        )
        if best is None or key < best[0]:
            best = (key, venue)
    return best[1] if best is not None else None


def _find_relink_target(
    row: OvertureRow,
    fingerprint: str,
    *,
    all_venues: dict[str, Venue],
    current_row_ids: set[str],
    matched_venue_ids: set[str],
) -> Venue | None:
    if not has_usable_coordinates(row.lat, row.lon):
        return None
    best: tuple[tuple[float, str], Venue] | None = None
    for venue in all_venues.values():
        if venue.id in matched_venue_ids:
            continue
        if venue.overture_id in current_row_ids:
            continue
        if not is_fingerprint_relink(
            fingerprint_a=fingerprint,
            fingerprint_b=venue.fingerprint,
            lat_a=row.lat,
            lon_a=row.lon,
            lat_b=venue.lat,
            lon_b=venue.lon,
        ):
            continue
        assert row.lat is not None and row.lon is not None
        assert venue.lat is not None and venue.lon is not None
        distance = distance_meters(row.lat, row.lon, venue.lat, venue.lon)
        key = (distance, venue.id)
        if best is None or key < best[0]:
            best = (key, venue)
    return best[1] if best is not None else None


def _venue_duplicate_key(
    venue: Venue, other: Venue
) -> tuple[Any, ...] | None:
    venue_phones = _venue_phones(venue)
    other_phones = _venue_phones(other)
    venue_usable = has_usable_coordinates(venue.lat, venue.lon)
    other_usable = has_usable_coordinates(other.lat, other.lon)
    if not is_duplicate_row(
        name_a=venue.name,
        name_b=other.name,
        phone_a=venue_phones,
        phone_b=other_phones,
        lat_a=venue.lat if venue_usable else None,
        lon_a=venue.lon if venue_usable else None,
        lat_b=other.lat if other_usable else None,
        lon_b=other.lon if other_usable else None,
    ):
        return None
    phone_match = phones_match(venue_phones, other_phones)
    if venue_usable and other_usable:
        assert venue.lat is not None and venue.lon is not None
        assert other.lat is not None and other.lon is not None
        distance = distance_meters(venue.lat, venue.lon, other.lat, other.lon)
    else:
        distance = math.inf
    similarity = name_similarity(venue.name, other.name)
    return (0 if phone_match else 1, distance, -similarity, other.id)


def _merge_duplicate_venues(winner: Venue, loser: Venue) -> Venue:
    websites = _union_lists(_venue_websites(winner), _venue_websites(loser))
    socials = _union_lists(winner.socials, loser.socials)
    phones = _union_lists(_venue_phones(winner), _venue_phones(loser))
    history = _union_lists(
        winner.overture_id_history,
        [winner.overture_id],
        loser.overture_id_history,
        [loser.overture_id],
    )
    merged_ids = _union_lists(
        winner.merged_overture_ids,
        [loser.overture_id] if loser.overture_id != winner.overture_id else [],
        loser.merged_overture_ids,
    )
    merged_ids = [value for value in merged_ids if value != winner.overture_id]
    return winner.model_copy(
        update={
            "overture_id_history": history,
            "merged_overture_ids": merged_ids,
            "websites": websites,
            "socials": socials,
            "phones": phones,
            "website": winner.website
            or _owned_website_from_list(websites),
        }
    )


def _reconcile_duplicate_venues(
    all_venues: dict[str, Venue],
    *,
    matched_venue_ids: set[str],
) -> None:
    """Merge pre-existing duplicate Venue records touched by this discovery run."""
    touched = sorted(
        (
            all_venues[venue_id]
            for venue_id in matched_venue_ids
            if venue_id in all_venues
        ),
        key=lambda venue: venue.id,
    )
    for touched_venue in touched:
        current = all_venues.get(touched_venue.id)
        if current is None:
            continue
        while True:
            best: tuple[tuple[Any, ...], Venue] | None = None
            for candidate in all_venues.values():
                if candidate.id == current.id:
                    continue
                key = _venue_duplicate_key(current, candidate)
                if key is None:
                    continue
                if best is None or key < best[0]:
                    best = (key, candidate)
            if best is None:
                break
            candidate = best[1]
            all_venues.pop(current.id, None)
            all_venues.pop(candidate.id, None)
            if _confidence(current.venue_confidence) > _confidence(
                candidate.venue_confidence
            ):
                winner, loser = current, candidate
            else:
                winner, loser = candidate, current
            merged = _merge_duplicate_venues(winner, loser).model_copy(
                update={"missing_runs": 0}
            )
            all_venues[merged.id] = merged
            matched_venue_ids.add(merged.id)
            current = merged


def _stored_hard_exclusion_reason(
    venue: Venue,
    *,
    brand_match: BrandMatch | None,
    national_bounds: Bbox,
) -> ExclusionReason | None:
    """Re-check the discovery hard filters from durable Venue fields."""
    return _classify_hard_exclusion(
        _HardExclusionInputs(
            operating_status=venue.operating_status,
            overture_confidence=venue.venue_confidence,
            lat=venue.lat,
            lon=venue.lon,
            has_website=venue.website is not None,
            brand_denied=brand_match is not None and brand_match.denied,
            basic_category=venue.basic_category,
            category_primary=venue.category_raw,
            category_path=venue.category_path or [],
            category=venue.category,
            name=venue.name,
        ),
        national_bounds=national_bounds,
    )


def _reevaluate_brand_rules(
    venue: Venue,
    *,
    rules: BrandRules,
    national_bounds: Bbox,
    as_of: date,
) -> Venue:
    match = match_brand(rules, name=venue.name, brand_name=venue.brand_name)
    reason = _stored_hard_exclusion_reason(
        venue, brand_match=match, national_bounds=national_bounds
    )
    updates = _brand_provenance(match, rules)

    if reason is not None:
        updates.update(_excluded_updates(reason))
    elif venue.exclusion_reason == ExclusionReason.BRAND_DENY:
        updates.update(
            {
                "publication_state": PublicationState.DRAFT,
                "check_tier": "T1",
                "next_check_at": as_of,
                "exclusion_reason": None,
            }
        )
    # Other exclusions that cannot be reconstructed from Venue state (for
    # example duplicate) keep their existing state and only refresh provenance.
    return venue.model_copy(update=updates)


def _venue_overture_ids(venue: Venue) -> list[str]:
    ids: list[str] = []
    for value in (
        venue.overture_id,
        *venue.overture_id_history,
        *venue.merged_overture_ids,
    ):
        if value and value not in ids:
            ids.append(value)
    return ids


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
    refresh_llm: bool = False,
    llm: LlmTriage | None = None,
) -> int:
    """Turn Overture Candidates in the selected extract into Venues or tombstones."""
    started_at = time.perf_counter()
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
    brand_rules = load_brand_rules(config)
    geo_resolver: GeoResolver = load_geo_resolver(config)
    active_llm = get_llm_triage(
        config, llm=llm, offline=offline, refresh_llm=refresh_llm
    )
    all_venues = read_venues(config)

    current_row_ids = {row.overture_id for row in rows}
    id_to_venue: dict[str, str] = {}
    for venue in all_venues.values():
        for overture_id in _venue_overture_ids(venue):
            id_to_venue.setdefault(overture_id, venue.id)

    matched_venue_ids: set[str] = set()
    discovered_ids: set[str] = set()

    for row in rows:
        category = map_category(
            row.basic_category, row.category_primary, row.category_path
        )
        website = _owned_website(row)
        brand_match = match_brand(
            brand_rules, name=row.name, brand_name=row.brand_name
        )
        reason = hard_exclusion_reason(
            row,
            category=category,
            national_bounds=config.national_bounds,
            brand_match=brand_match,
        )
        existing_id = id_to_venue.get(row.overture_id)
        existing = all_venues.get(existing_id) if existing_id else None
        prior_plausible = (
            existing is not None
            and existing.name == row.name
            and existing.llm_name_plausible is True
        )
        llm_plausibility_checked = False
        llm_name_plausible: bool | None = None
        if reason == ExclusionReason.NAME_NO_SIGNAL:
            assessment = active_llm.assess_name_plausibility(
                row.name,
                category=category.value,
                basic_category=row.basic_category,
                category_primary=row.category_primary,
                category_path=", ".join(
                    category_path_tokens(row.category_path)
                ),
            )
            if assessment is not None:
                llm_plausibility_checked = True
                llm_name_plausible = assessment.plausible
                if (
                    assessment.plausible
                    and assessment.confidence
                    >= LLM_NAME_PLAUSIBLE_MIN_CONFIDENCE
                ):
                    reason = None
            elif prior_plausible:
                # Persisted LLM plausibility keeps an admitted Venue stable
                # on later tokenless runs; deterministic rules still govern
                # all other candidates.
                llm_plausibility_checked = True
                llm_name_plausible = True
                reason = None
        resolution: AddressResolution | None = None
        if reason is None:
            assert row.lat is not None and row.lon is not None
            resolution = geo_resolver.resolve_point(
                row.lat,
                row.lon,
                locality=row.locality,
                postcode=row.postcode,
                region=row.region,
            )
            if not resolution.suburb:
                reason = ExclusionReason.ADDRESS_UNRESOLVED
        address = _address_fields(row, resolution)
        fingerprint = make_fingerprint(
            row.name, address["suburb"], address["postcode"]
        )

        if existing is not None:
            if existing.overture_id == row.overture_id:
                venue = _venue_from_row(
                    row,
                    as_of,
                    existing,
                    exclusion_reason=reason,
                    category=category,
                    website=website,
                    brand_match=brand_match,
                    brand_rules=brand_rules,
                    resolution=resolution,
                )
            elif (
                existing.overture_id not in current_row_ids
                or _confidence(row.overture_confidence)
                > _confidence(existing.venue_confidence)
            ):
                venue = _venue_from_row(
                    row,
                    as_of,
                    existing,
                    exclusion_reason=reason,
                    category=category,
                    website=website,
                    brand_match=brand_match,
                    brand_rules=brand_rules,
                    resolution=resolution,
                    merged_old_primary=existing.overture_id in current_row_ids,
                )
            else:
                venue = _merge_losing_row_into_venue(
                    existing,
                    row,
                    as_of=as_of,
                    exclusion_reason=reason,
                )
        else:
            relink_target = _find_relink_target(
                row,
                fingerprint,
                all_venues=all_venues,
                current_row_ids=current_row_ids,
                matched_venue_ids=matched_venue_ids,
            )
            if relink_target is not None:
                venue = _venue_from_row(
                    row,
                    as_of,
                    relink_target,
                    exclusion_reason=reason,
                    category=category,
                    website=website,
                    brand_match=brand_match,
                    brand_rules=brand_rules,
                    resolution=resolution,
                )
            else:
                duplicate_target = _find_duplicate_target(
                    row, all_venues=all_venues
                )
                if duplicate_target is not None:
                    if _confidence(row.overture_confidence) > _confidence(
                        duplicate_target.venue_confidence
                    ):
                        venue = _venue_from_row(
                            row,
                            as_of,
                            duplicate_target,
                            exclusion_reason=reason,
                            category=category,
                            website=website,
                            brand_match=brand_match,
                            brand_rules=brand_rules,
                            resolution=resolution,
                            merged_old_primary=True,
                        )
                    else:
                        venue = _merge_losing_row_into_venue(
                            duplicate_target,
                            row,
                            as_of=as_of,
                            exclusion_reason=reason,
                        )
                else:
                    venue = _venue_from_row(
                        row,
                        as_of,
                        None,
                        exclusion_reason=reason,
                        category=category,
                        website=website,
                        brand_match=brand_match,
                        brand_rules=brand_rules,
                        resolution=resolution,
                    )

        if llm_plausibility_checked:
            venue = venue.model_copy(
                update={"llm_name_plausible": llm_name_plausible}
            )
        elif venue.llm_name_plausible is not None:
            venue = venue.model_copy(update={"llm_name_plausible": None})

        all_venues[venue.id] = venue
        for overture_id in _venue_overture_ids(venue):
            id_to_venue[overture_id] = venue.id
        id_to_venue[row.overture_id] = venue.id
        matched_venue_ids.add(venue.id)
        if reason is None:
            discovered_ids.add(venue.id)

    _reconcile_duplicate_venues(
        all_venues, matched_venue_ids=matched_venue_ids
    )

    # Track consecutive runs where an active Venue's Overture ID disappeared.
    for venue_id, venue in list(all_venues.items()):
        if venue.id in matched_venue_ids:
            continue
        if venue.publication_state not in {
            PublicationState.DRAFT,
            PublicationState.IN_REVIEW,
            PublicationState.PUBLISHED,
            PublicationState.UNPUBLISHED,
        }:
            continue
        if (
            venue.lat is not None
            and venue.lon is not None
            and not resolved_bbox.contains(venue.lat, venue.lon)
        ):
            continue
        missing_runs = venue.missing_runs + 1
        if missing_runs >= 2:
            all_venues[venue_id] = venue.model_copy(
                update={
                    "missing_runs": missing_runs,
                    "publication_state": PublicationState.CLOSED,
                    "check_tier": "T0",
                    "next_check_at": None,
                }
            )
        else:
            all_venues[venue_id] = venue.model_copy(
                update={"missing_runs": missing_runs}
            )

    # Re-evaluate every stale Venue when the curated config changes, even for
    # Venues not present in this run's bbox extract. This covers both lifting
    # exclusions and newly denied brands.
    for venue_id, venue in list(all_venues.items()):
        if (
            venue.brand_rules_version == brand_rules.version
            and venue.brand_rules_hash == brand_rules.content_hash
        ):
            continue
        all_venues[venue_id] = _reevaluate_brand_rules(
            venue,
            rules=brand_rules,
            national_bounds=config.national_bounds,
            as_of=as_of,
        )

    write_venues(config, all_venues.values())
    update_run_record(
        config,
        as_of=as_of,
        stage="discover",
        duration_ms=(time.perf_counter() - started_at) * 1000,
        budget={
            "llm_calls": active_llm.stats["calls"],
            "llm_cache_hits": active_llm.stats["cache_hits"],
            "llm_failures": active_llm.stats["failures"],
        },
    )
    return len(discovered_ids)
