from __future__ import annotations

from datetime import date, timedelta

from .config import (
    BLOCKED_BACKOFF_DAYS,
    PARK_AFTER_FAILURES_DAYS,
    STALE_TIER_FACTOR,
    TIER_INTERVAL_DAYS,
)
from .models import CrawlResult, EvidenceStatus, Venue


def inferred_verified_date(venue: Venue) -> date | None:
    if venue.last_verified_at is not None:
        return venue.last_verified_at
    if venue.specials:
        return max(special.last_verified_at for special in venue.specials)
    return venue.last_checked_at


def is_parked(venue: Venue, as_of: date) -> bool:
    """True when a Venue's next check is a park/backoff wait, not due today."""
    if venue.next_check_at is None or venue.next_check_at <= as_of:
        return False
    if venue.crawl_result in {CrawlResult.BLOCKED, CrawlResult.ERROR}:
        # Blocked/error backoff venues still get change-signal probes so a
        # robots.txt change can wake them before the wait elapses.
        return True
    days_away = (venue.next_check_at - as_of).days
    if venue.crawl_result == CrawlResult.TRUNCATED:
        return venue.attempts >= 2 or days_away > 30
    return venue.check_tier.upper() in {"T1", "T5"} or days_away > 30


def is_stale(venue: Venue, as_of: date) -> bool:
    """Return True when positive evidence has outlived 4x its tier interval."""
    interval = TIER_INTERVAL_DAYS.get(venue.check_tier.upper())
    if not interval:
        return False
    verified = inferred_verified_date(venue)
    if verified is None:
        return False
    return (as_of - verified).days > interval * STALE_TIER_FACTOR


def wake_venue(venue: Venue, as_of: date) -> Venue:
    """Apply a change-signal wake-up: make the parked Venue due now."""
    return venue.model_copy(update={"next_check_at": as_of})


def backoff_days(attempts: int) -> int:
    """Return the blocked/error wait after the given failed attempt."""
    attempt = max(1, attempts)
    if attempt <= len(BLOCKED_BACKOFF_DAYS):
        return BLOCKED_BACKOFF_DAYS[attempt - 1]
    return PARK_AFTER_FAILURES_DAYS


def next_check_for_tier(tier: str, as_of: date) -> date:
    days = TIER_INTERVAL_DAYS.get(tier.upper(), 0)
    return as_of + timedelta(days=days)


def next_check_for_backoff(attempts: int, as_of: date) -> date:
    return as_of + timedelta(days=backoff_days(attempts))


def tier_for_evidence(evidence: EvidenceStatus) -> str | None:
    if evidence == EvidenceStatus.STEAK_NIGHT:
        return "T3"
    if evidence == EvidenceStatus.STEAK_GENERAL:
        return "T4"
    if evidence == EvidenceStatus.NO_STEAK:
        return "T5"
    return None


def scheduled_tier_and_next_check(venue: Venue, as_of: date) -> tuple[str, date]:
    """Compute the Tier and next check date deterministically from a Venue's outcome."""
    check_date = venue.last_checked_at or as_of
    result = venue.crawl_result
    if result in {CrawlResult.BLOCKED, CrawlResult.ERROR}:
        return venue.check_tier, next_check_for_backoff(venue.attempts, check_date)
    if result == CrawlResult.TRUNCATED:
        # A truncated visit keeps its Tier and retries on the next run; a
        # second consecutive truncation parks it for review (SPEC §6.1.2).
        if venue.attempts >= 2:
            return venue.check_tier, next_check_for_tier("T1", check_date)
        return venue.check_tier, as_of

    tier = tier_for_evidence(venue.evidence_status) or venue.check_tier
    # A newly discovered T1 venue has not had its static pass yet.
    if tier.upper() == "T1" and venue.last_checked_at is None:
        return tier, venue.next_check_at or as_of
    return tier, next_check_for_tier(tier, check_date)


def with_schedule(venue: Venue, as_of: date) -> Venue:
    tier, next_check_at = scheduled_tier_and_next_check(venue, as_of)
    return venue.model_copy(
        update={"check_tier": tier, "next_check_at": next_check_at}
    )
