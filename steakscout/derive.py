from __future__ import annotations

import time
from datetime import date

from .config import Config
from .models import CrawlResult, EvidenceStatus, PublicationState
from .schedule import with_schedule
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

        if venue.crawl_result in {
            CrawlResult.BLOCKED,
            CrawlResult.ERROR,
            CrawlResult.TRUNCATED,
        }:
            # Blocked/errored/truncated re-checks schedule a retry but never
            # unpublish a live Venue by themselves (SPEC §8.1.1–8.1.2).
            venues[venue.id] = with_schedule(venue, as_of)
            continue

        evidence = venue.evidence_status
        if evidence in {EvidenceStatus.STEAK_NIGHT, EvidenceStatus.STEAK_GENERAL}:
            publication_state = PublicationState.PUBLISHED
        elif venue.publication_state == PublicationState.PUBLISHED:
            publication_state = PublicationState.UNPUBLISHED
        else:
            publication_state = PublicationState.DRAFT

        updated = venue.model_copy(
            update={"publication_state": publication_state}
        )
        venues[venue.id] = with_schedule(updated, as_of)

    write_venues(config, venues.values())
    update_run_record(
        config,
        as_of=as_of,
        stage="derive",
        duration_ms=(time.perf_counter() - started_at) * 1000,
    )
    return len(venues)
