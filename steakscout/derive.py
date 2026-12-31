from __future__ import annotations

import time
from datetime import date, timedelta

from .config import Config, TIER_INTERVAL_DAYS
from .models import EvidenceStatus, PublicationState
from .state import read_venues, update_run_record, write_venues


def derive(config: Config, *, as_of: date) -> int:
    """Recompute publication state, tier and next check date from evidence."""
    started_at = time.perf_counter()
    venues = read_venues(config)
    for venue in list(venues.values()):
        if venue.publication_state in {
            PublicationState.EXCLUDED,
            PublicationState.CLOSED,
        }:
            continue

        evidence = venue.evidence_status
        if evidence == EvidenceStatus.STEAK_NIGHT:
            tier = "T3"
            publication_state = PublicationState.PUBLISHED
        elif evidence == EvidenceStatus.STEAK_GENERAL:
            tier = "T4"
            publication_state = PublicationState.PUBLISHED
        elif evidence == EvidenceStatus.NO_STEAK:
            tier = "T5"
            publication_state = (
                PublicationState.UNPUBLISHED
                if venue.publication_state == PublicationState.PUBLISHED
                else PublicationState.DRAFT
            )
        elif evidence in {EvidenceStatus.BLOCKED, EvidenceStatus.ERROR}:
            # Skeleton keeps blocked/errored venues in place for the retry backoff
            # policy that lands with the tier scheduler.
            continue
        else:
            tier = "T1"
            publication_state = (
                PublicationState.UNPUBLISHED
                if venue.publication_state == PublicationState.PUBLISHED
                else PublicationState.DRAFT
            )

        interval = TIER_INTERVAL_DAYS.get(tier, 0)
        next_check_at = as_of + timedelta(days=interval) if interval else as_of
        venues[venue.id] = venue.model_copy(
            update={
                "publication_state": publication_state,
                "check_tier": tier,
                "next_check_at": next_check_at,
            }
        )

    write_venues(config, venues.values())
    update_run_record(
        config,
        as_of=as_of,
        stage="derive",
        duration_ms=(time.perf_counter() - started_at) * 1000,
    )
    return len(venues)
