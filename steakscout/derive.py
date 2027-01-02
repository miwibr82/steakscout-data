from __future__ import annotations

import time
from datetime import date

from .config import Config
from .llm import LlmTriage
from .models import CrawlResult, EvidenceStatus, PublicationState, Venue
from .schedule import with_schedule
from .state import read_venues, update_run_record, write_venues


def _review_evidence_urls(venue: Venue) -> list[str]:
    """Short evidence links supplied to the optional review-summary prompt."""
    urls: list[str] = []
    candidates = [
        *(special.source_url for special in venue.specials),
        *(link.url for link in venue.menu_urls),
        *(link.url for link in venue.pdf_menu_urls),
        *((venue.website,) if venue.website else ()),
    ]
    for url in candidates:
        if url and url not in urls:
            urls.append(url)
        if len(urls) >= 5:
            break
    return urls


def _optional_review_summary(
    llm: LlmTriage, venue: Venue
) -> str | None:
    """Return a new review summary, or None when unavailable/not applicable."""
    if not venue.review_reasons:
        return None
    result = llm.summarise_review(
        name=venue.name,
        website=venue.website,
        evidence_status=venue.evidence_status.value,
        review_reasons=[str(reason) for reason in venue.review_reasons],
        evidence_urls=_review_evidence_urls(venue),
    )
    if result is None:
        return venue.review_summary
    return result.summary


def derive(
    config: Config,
    *,
    as_of: date,
    offline: bool = True,
    refresh_llm: bool = False,
    llm: LlmTriage | None = None,
) -> int:
    """Recompute publication state, tier and next check date from evidence."""
    started_at = time.perf_counter()
    active_llm = llm or LlmTriage(
        config, offline=offline, refresh_llm=refresh_llm
    )
    venues = read_venues(config)
    for venue in list(venues.values()):
        if venue.publication_state in {
            PublicationState.EXCLUDED,
            PublicationState.CLOSED,
        }:
            continue

        summary = _optional_review_summary(active_llm, venue)
        summary_updates: dict = {}
        if summary != venue.review_summary:
            summary_updates["review_summary"] = summary
        elif not venue.review_reasons and venue.review_summary is not None:
            summary_updates["review_summary"] = None

        if venue.crawl_result in {
            CrawlResult.BLOCKED,
            CrawlResult.ERROR,
            CrawlResult.TRUNCATED,
        }:
            # Blocked/errored/truncated re-checks schedule a retry but never
            # unpublish a live Venue by themselves (SPEC §8.1.1–8.1.2).
            if summary_updates:
                venue = venue.model_copy(update=summary_updates)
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
            update={
                "publication_state": publication_state,
                **summary_updates,
            }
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
