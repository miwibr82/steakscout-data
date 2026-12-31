from __future__ import annotations

import json
import time
from datetime import date

from .config import Config
from .errors import SteakScoutError
from .models import PublicationState
from .state import read_venues, update_run_record


def plan_venues(
    config: Config,
    *,
    tiers: list[str] | None,
    max_venues: int | None,
    as_of: date,
) -> list[str]:
    """Select Venues due for a crawl visit and write the local crawl queue."""
    started_at = time.perf_counter()
    if max_venues is not None and max_venues < 0:
        raise SteakScoutError("--max-venues must be non-negative")
    active_states = {
        PublicationState.DRAFT,
        PublicationState.IN_REVIEW,
        PublicationState.PUBLISHED,
        PublicationState.UNPUBLISHED,
    }
    tier_filter = {tier.strip().upper() for tier in tiers} if tiers else None

    selected = []
    for venue in read_venues(config).values():
        if venue.publication_state not in active_states:
            continue
        if venue.check_tier.upper() == "T0":
            continue
        if tier_filter is not None and venue.check_tier.upper() not in tier_filter:
            continue
        if venue.next_check_at is not None and venue.next_check_at > as_of:
            continue
        selected.append(venue)

    selected.sort(key=lambda venue: (venue.next_check_at or date.min, venue.id))
    if max_venues is not None:
        selected = selected[:max_venues]

    venue_ids = [venue.id for venue in selected]
    queue_path = config.plan_queue_path
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(
        json.dumps(
            {"as_of": as_of.isoformat(), "venue_ids": venue_ids},
            separators=(",", ":"),
        )
        + "\n",
        encoding="utf-8",
    )
    update_run_record(
        config,
        as_of=as_of,
        stage="plan",
        duration_ms=(time.perf_counter() - started_at) * 1000,
        budget={"max_venues": max_venues},
    )
    return venue_ids
