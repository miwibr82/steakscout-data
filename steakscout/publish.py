from __future__ import annotations

import gzip
import hashlib
import json
from datetime import date, datetime, time, timezone
from pathlib import Path
from time import perf_counter

from .config import Config
from .errors import SteakScoutError
from .geo import timezone_for_coordinates
from .state import read_venues, update_run_record
from .models import (
    EvidenceStatus,
    Manifest,
    ManifestCounts,
    ManifestFile,
    PublicationState,
    PublishedSnapshot,
    PublishedVenue,
    Venue,
    WEEKDAY_ORDER,
    Weekday,
)

_HEADERS = """/manifest.json
  Cache-Control: public, max-age=300
  Access-Control-Allow-Origin: *
/v1/venues.json.gz
  Cache-Control: public, max-age=300
  Access-Control-Allow-Origin: *
/v1/venues-*.json.gz
  Cache-Control: public, max-age=31536000, immutable
  Access-Control-Allow-Origin: *
/v1/states/*
  Cache-Control: public, max-age=300
  Access-Control-Allow-Origin: *
/review/*
  Cache-Control: public, max-age=60
"""


def _compose_address(venue: Venue) -> str:
    state = venue.state if venue.state not in {"", "UNKNOWN"} else None
    locality = " ".join(
        part for part in (venue.suburb, state, venue.postcode) if part
    )
    return ", ".join(part for part in (venue.street, locality) if part)


def _open_days(venue: Venue) -> list[Weekday]:
    if venue.opening_hours is None:
        return []
    days = venue.opening_hours.days
    return [day for day in WEEKDAY_ORDER if day in days and days[day]]


def to_published_venue(venue: Venue) -> PublishedVenue:
    if venue.evidence_status not in {
        EvidenceStatus.STEAK_NIGHT,
        EvidenceStatus.STEAK_GENERAL,
    }:
        raise SteakScoutError(
            f"Venue {venue.id} is published without positive steak evidence"
        )
    if venue.offer_confidence is None:
        raise SteakScoutError(
            f"Venue {venue.id} is published without an offer confidence"
        )
    if venue.last_checked_at is None:
        raise SteakScoutError(
            f"Venue {venue.id} is published without a last_checked_at timestamp"
        )
    if venue.lat is None or venue.lon is None or not venue.website:
        raise SteakScoutError(
            f"Venue {venue.id} is published without coordinates or a website"
        )
    return PublishedVenue(
        id=venue.id,
        name=venue.name,
        category=venue.category,
        lat=venue.lat,
        lon=venue.lon,
        address=_compose_address(venue),
        suburb=venue.suburb,
        postcode=venue.postcode,
        state=venue.state,
        tz=venue.timezone
        or timezone_for_coordinates(venue.lat, venue.lon),
        website=venue.website,
        phone=venue.phone,
        booking_url=venue.booking_url,
        image_url=None,
        favicon_url=venue.favicon_url,
        evidence_status=venue.evidence_status.value,  # type: ignore[arg-type]
        confidence=venue.offer_confidence,
        open_days=_open_days(venue),
        opening_hours=venue.opening_hours,
        specials=venue.specials,
        steak_items=venue.steak_items,
        menu_urls=venue.menu_urls,
        pdf_menu_urls=venue.pdf_menu_urls,
        first_seen_at=venue.first_seen_at,
        last_checked_at=venue.last_checked_at,
    )


def publish(
    config: Config,
    *,
    out_dir: Path,
    as_of: date | None,
    store: str = "local",
) -> int:
    if store != "local":
        raise SteakScoutError(
            f"Store '{store}' is not implemented in the walking skeleton"
        )
    started_at = perf_counter()

    venues = sorted(
        (
            venue
            for venue in read_venues(config).values()
            if venue.publication_state == PublicationState.PUBLISHED
        ),
        key=lambda venue: venue.id,
    )
    published = [to_published_venue(venue) for venue in venues]
    payload = {
        "schema_version": 1,
        "venues": [venue.contract_dict() for venue in published],
    }
    # Validate the exact payload shape before writing any artifact.
    PublishedSnapshot.model_validate(payload)
    raw_bytes = json.dumps(
        payload, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    gz_bytes = gzip.compress(raw_bytes, compresslevel=9, mtime=0)

    out_dir.mkdir(parents=True, exist_ok=True)
    gz_path = out_dir / "v1" / "venues.json.gz"
    gz_path.parent.mkdir(parents=True, exist_ok=True)
    gz_path.write_bytes(gz_bytes)

    steak_night_count = sum(
        1 for venue in published if venue.evidence_status == "steak_night"
    )
    steak_general_count = sum(
        1 for venue in published if venue.evidence_status == "steak_general"
    )
    generated_at = (
        datetime.combine(as_of, time.min, tzinfo=timezone.utc)
        if as_of is not None
        else datetime.now(timezone.utc).replace(microsecond=0)
    )
    manifest = Manifest(
        schema_version=1,
        generated_at=generated_at,
        overture_release=config.overture_release,
        bounds=[
            config.national_bounds.south,
            config.national_bounds.west,
            config.national_bounds.north,
            config.national_bounds.east,
        ],
        counts=ManifestCounts(
            venues=len(published),
            steak_night=steak_night_count,
            steak_general=steak_general_count,
        ),
        files=[
            ManifestFile(
                path="v1/venues.json.gz",
                encoding="gzip",
                bytes=len(gz_bytes),
                uncompressed_bytes=len(raw_bytes),
                sha256=hashlib.sha256(gz_bytes).hexdigest(),
                venues=len(published),
            )
        ],
        shards=[],
        gazetteer=None,
        attribution=["Overture Maps Foundation, CDLA-Permissive-2.0"],
    )
    manifest_path = out_dir / "manifest.json"
    manifest_path.write_text(
        json.dumps(manifest.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )
    (out_dir / "_headers").write_text(_HEADERS, encoding="utf-8")
    update_run_record(
        config,
        as_of=as_of or date.today(),
        stage="publish",
        duration_ms=(perf_counter() - started_at) * 1000,
    )
    return len(published)
