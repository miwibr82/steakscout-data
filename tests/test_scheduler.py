from __future__ import annotations

from datetime import date

import pytest

from steakscout.models import (
    AppCategory,
    CrawlResult,
    EvidenceStatus,
    PublicationState,
    Venue,
)
from steakscout.schedule import (
    backoff_days,
    next_check_for_tier,
    scheduled_tier_and_next_check,
)

AS_OF = date(2026, 12, 21)


def _venue(**overrides: object) -> Venue:
    data: dict = {
        "id": "01J8Z6Q2M3N4P5R6S7T8V9W0AA",
        "overture_id": "ov-1",
        "fingerprint": "the-royal-oak|taylors-lakes|3038",
        "name": "The Royal Oak",
        "category": AppCategory.PUB,
        "lat": -37.70,
        "lon": 144.80,
        "suburb": "Taylors Lakes",
        "postcode": "3038",
        "state": "VIC",
        "website": "https://royaloak.example/",
        "first_seen_at": AS_OF,
    }
    data.update(overrides)
    return Venue(**data)


def test_backoff_is_one_seven_thirty_then_parks() -> None:
    assert backoff_days(1) == 1
    assert backoff_days(2) == 7
    assert backoff_days(3) == 30
    assert backoff_days(4) == 180
    assert backoff_days(10) == 180


@pytest.mark.parametrize(
    ("tier", "days"),
    [("T3", 7), ("T4", 30), ("T5", 180), ("T1", 180), ("T2", 0)],
)
def test_tier_cadence(tier: str, days: int) -> None:
    assert next_check_for_tier(tier, AS_OF) == date.fromordinal(
        AS_OF.toordinal() + days
    )


def test_complete_visit_takes_tier_from_evidence() -> None:
    venue = _venue(
        crawl_result=CrawlResult.COMPLETE,
        evidence_status=EvidenceStatus.STEAK_NIGHT,
        last_checked_at=AS_OF,
    )
    tier, next_check = scheduled_tier_and_next_check(venue, AS_OF)
    assert tier == "T3"
    assert next_check == date(2026, 12, 28)


def test_never_checked_t1_stays_due_on_discovery_date() -> None:
    venue = _venue(next_check_at=AS_OF)
    tier, next_check = scheduled_tier_and_next_check(venue, AS_OF)
    assert tier == "T1"
    assert next_check == AS_OF


def test_checked_t1_without_evidence_parks() -> None:
    venue = _venue(
        crawl_result=CrawlResult.COMPLETE,
        evidence_status=EvidenceStatus.UNKNOWN,
        last_checked_at=AS_OF,
    )
    tier, next_check = scheduled_tier_and_next_check(venue, AS_OF)
    assert tier == "T1"
    assert next_check == date(2027, 6, 19)


def test_truncated_keeps_tier_and_is_due_tonight() -> None:
    venue = _venue(
        check_tier="T3",
        crawl_result=CrawlResult.TRUNCATED,
        evidence_status=EvidenceStatus.STEAK_NIGHT,
        last_checked_at=AS_OF,
        attempts=1,
    )
    tier, next_check = scheduled_tier_and_next_check(venue, AS_OF)
    assert tier == "T3"
    assert next_check == AS_OF


def test_second_consecutive_truncation_parks_for_review() -> None:
    venue = _venue(
        check_tier="T3",
        crawl_result=CrawlResult.TRUNCATED,
        evidence_status=EvidenceStatus.STEAK_NIGHT,
        last_checked_at=AS_OF,
        attempts=2,
    )
    tier, next_check = scheduled_tier_and_next_check(venue, AS_OF)
    assert tier == "T3"
    assert next_check == date(2027, 6, 19)


def test_blocked_and_error_use_attempt_backoff() -> None:
    blocked = _venue(
        check_tier="T2",
        crawl_result=CrawlResult.BLOCKED,
        evidence_status=EvidenceStatus.BLOCKED,
        attempts=2,
    )
    assert scheduled_tier_and_next_check(blocked, AS_OF) == (
        "T2",
        date(2026, 12, 28),
    )
    error = _venue(
        check_tier="T2",
        crawl_result=CrawlResult.ERROR,
        evidence_status=EvidenceStatus.ERROR,
        attempts=4,
    )
    assert scheduled_tier_and_next_check(error, AS_OF) == (
        "T2",
        date(2027, 6, 19),
    )


def test_derive_uses_as_of_for_blocked_next_check(tmp_path) -> None:
    from steakscout.config import Config
    from steakscout.derive import derive
    from steakscout.state import read_venues, write_venues

    config = Config.for_workspace(tmp_path)
    venue = _venue(
        publication_state=PublicationState.DRAFT,
        check_tier="T1",
        crawl_result=CrawlResult.BLOCKED,
        evidence_status=EvidenceStatus.BLOCKED,
        blocked_reason="robots",
        last_checked_at=AS_OF,
        attempts=1,
    )
    write_venues(config, [venue])

    derive(config, as_of=AS_OF)

    stored = read_venues(config)[venue.id]
    assert stored.check_tier == "T1"
    assert stored.next_check_at == date(2026, 12, 22)
    assert stored.publication_state == PublicationState.DRAFT


def test_derive_does_not_drift_next_check_from_last_checked(tmp_path) -> None:
    from steakscout.config import Config
    from steakscout.derive import derive
    from steakscout.state import read_venues, write_venues

    config = Config.for_workspace(tmp_path)
    venue = _venue(
        publication_state=PublicationState.PUBLISHED,
        check_tier="T3",
        crawl_result=CrawlResult.COMPLETE,
        evidence_status=EvidenceStatus.STEAK_NIGHT,
        last_checked_at=AS_OF,
    )
    write_venues(config, [venue])

    derive(config, as_of=date(2026, 12, 27))

    stored = read_venues(config)[venue.id]
    assert stored.next_check_at == date(2026, 12, 28)


def test_derive_truncated_does_not_drop_published_venue(tmp_path) -> None:
    from steakscout.config import Config
    from steakscout.derive import derive
    from steakscout.state import read_venues, write_venues

    config = Config.for_workspace(tmp_path)
    venue = _venue(
        publication_state=PublicationState.PUBLISHED,
        check_tier="T3",
        crawl_result=CrawlResult.TRUNCATED,
        evidence_status=EvidenceStatus.STEAK_NIGHT,
        last_checked_at=AS_OF,
        attempts=1,
    )
    write_venues(config, [venue])

    derive(config, as_of=AS_OF)

    stored = read_venues(config)[venue.id]
    assert stored.check_tier == "T3"
    assert stored.next_check_at == AS_OF
    assert stored.publication_state == PublicationState.PUBLISHED
