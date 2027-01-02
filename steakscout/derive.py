from __future__ import annotations

import time
from datetime import date

from .config import Config
from .models import (
    CrawlResult,
    EvidenceStatus,
    PublicationState,
    ReviewReason,
    Venue,
)
from .schedule import is_stale, with_schedule
from .state import read_venues, update_run_record, write_venues


def _with_review_reason(
    venue: Venue, reason: ReviewReason, *, present: bool
) -> Venue:
    reasons = list(venue.review_reasons)
    if present and reason not in reasons:
        reasons.append(reason)
    if not present:
        reasons = [item for item in reasons if item != reason]
    if reasons == venue.review_reasons:
        return venue
    return venue.model_copy(update={"review_reasons": reasons})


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

        stale = is_stale(venue, as_of)
        if venue.crawl_result in {
            CrawlResult.BLOCKED,
            CrawlResult.ERROR,
            CrawlResult.TRUNCATED,
        }:
            # Blocked/errored/truncated re-checks schedule a retry but never
            # unpublish a live Venue by themselves; stale evidence ages out
            # under the normal staleness rule (SPEC 8.1.1-8.1.2).
            updated = venue
            if venue.publication_state == PublicationState.PUBLISHED and stale:
                updated = updated.model_copy(
                    update={"publication_state": PublicationState.UNPUBLISHED}
                )
                updated = _with_review_reason(
                    updated, "stale_evidence", present=True
                )
            scheduled = with_schedule(updated, as_of)
            # Honour a Retry-After date stored by crawl for rate-limited visits.
            if (
                updated.blocked_reason == "rate_limited"
                and updated.next_check_at is not None
                and scheduled.next_check_at is not None
                and updated.next_check_at > scheduled.next_check_at
            ):
                scheduled = scheduled.model_copy(
                    update={"next_check_at": updated.next_check_at}
                )
            venues[venue.id] = scheduled
            continue

        evidence = venue.evidence_status
        if evidence in {EvidenceStatus.STEAK_NIGHT, EvidenceStatus.STEAK_GENERAL}:
            if stale:
                if venue.publication_state in {
                    PublicationState.PUBLISHED,
                    PublicationState.UNPUBLISHED,
                }:
                    publication_state = PublicationState.UNPUBLISHED
                elif venue.publication_state == PublicationState.IN_REVIEW:
                    publication_state = PublicationState.IN_REVIEW
                else:
                    publication_state = PublicationState.DRAFT
                updated = _with_review_reason(
                    venue, "stale_evidence", present=True
                )
            else:
                publication_state = PublicationState.PUBLISHED
                updated = _with_review_reason(
                    venue, "stale_evidence", present=False
                )
        elif venue.publication_state == PublicationState.PUBLISHED:
            publication_state = PublicationState.UNPUBLISHED
            updated = venue
        else:
            publication_state = PublicationState.DRAFT
            updated = venue

        updated = updated.model_copy(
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
