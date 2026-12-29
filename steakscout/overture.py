from __future__ import annotations

import json
from datetime import date
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import Bbox, Config
from .errors import SteakScoutError
from .identity import (
    generate_ulid,
    make_fingerprint,
    normalise_state_code,
)
from .models import Venue
from .state import read_venues, write_venues
from .taxonomy import map_category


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
    lon: float
    lat: float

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


def read_overture_fixture(config: Config) -> list[OvertureRow]:
    path = config.overture_fixture
    if not path.exists():
        raise SteakScoutError(
            f"Recorded Overture fixture not found at {path}. "
            "Seed fixtures/overture.jsonl in the workspace."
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
                    f"Invalid Overture fixture row at line {line_number}: {exc}"
                ) from exc
    return rows


def _venue_from_row(row: OvertureRow, as_of: date, existing: Venue | None) -> Venue:
    website = row.websites[0].strip() if row.websites else None
    if not website:
        raise SteakScoutError(
            f"Fixture row {row.overture_id} ({row.name}) has no owned website"
        )

    state_code = normalise_state_code(row.region)
    category = map_category(
        row.basic_category, row.category_primary, row.category_path
    )
    category_raw = row.category_primary or row.basic_category
    phone = row.phones[0].strip() if row.phones else None
    fingerprint = make_fingerprint(row.name, row.locality, row.postcode)

    if existing is None:
        venue = Venue(
            id=generate_ulid(as_of),
            overture_id=row.overture_id,
            overture_id_history=[row.overture_id],
            fingerprint=fingerprint,
            name=row.name,
            category=category,
            category_raw=category_raw,
            lat=row.lat,
            lon=row.lon,
            street=row.address_freeform,
            suburb=row.locality,
            postcode=row.postcode,
            state=state_code,
            website=website,
            phone=phone,
            venue_confidence=row.overture_confidence,
            next_check_at=as_of,
            first_seen_at=as_of,
        )
        return venue

    # Refresh mutable Overture attributes while preserving identity and progress.
    updates = {
        "overture_id": row.overture_id,
        "fingerprint": fingerprint,
        "name": row.name,
        "category": category,
        "category_raw": category_raw,
        "lat": row.lat,
        "lon": row.lon,
        "street": row.address_freeform,
        "suburb": row.locality,
        "postcode": row.postcode,
        "state": state_code,
        "website": website,
        "phone": phone,
        "venue_confidence": row.overture_confidence,
    }
    return existing.model_copy(update=updates)


def discover(
    config: Config,
    *,
    bbox: Bbox,
    release: str | None = None,
    refresh: bool = False,
    as_of: date,
) -> int:
    """Turn recorded Overture rows in the bbox into durable Venue records."""
    del release, refresh  # Real Overture extract caching arrives with issue #3.
    rows = read_overture_fixture(config)
    all_venues = read_venues(config)
    existing_by_overture = {
        venue.overture_id: venue for venue in all_venues.values()
    }

    discovered = 0
    for row in rows:
        if not bbox.contains(row.lat, row.lon):
            continue
        existing = existing_by_overture.get(row.overture_id)
        venue = _venue_from_row(row, as_of, existing)
        all_venues[venue.id] = venue
        existing_by_overture[row.overture_id] = venue
        discovered += 1

    write_venues(config, all_venues.values())
    return discovered
