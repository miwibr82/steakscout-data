from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from steakscout.config import Config
from steakscout.models import AppCategory, Venue
from steakscout.state import write_venues
from tests.test_discover import (
    GLOBAL_BBOX,
    TRIAL_BBOX,
    _base_row,
    _state_records,
    _write_overture_rows,
)

FIRST_RUN = "2026-12-21"
SECOND_RUN = "2026-12-28"
THIRD_RUN = "2027-01-04"


def _discover(workspace: Path, run_cli, as_of: str, *, bbox: str = TRIAL_BBOX):
    return run_cli(
        "discover",
        "--offline",
        "--bbox",
        bbox,
        "--as-of",
        as_of,
        "--refresh-overture",
    )


def test_discover_merges_rows_on_normalised_phone_keeping_higher_confidence(
    workspace: Path, run_cli
) -> None:
    rows = [
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000201",
            name="Taylors Lakes Hotel",
            overture_confidence=0.80,
            phones=["(03) 9217 9500"],
            websites=["https://old.example/"],
            socials=["https://www.facebook.com/old"],
        ),
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000202",
            name="Taylors Lakes Hotel & Bistro",
            overture_confidence=0.95,
            phones=["+61 3 9217 9500"],
            websites=["https://new.example/"],
            socials=["https://www.instagram.com/new"],
        ),
    ]
    _write_overture_rows(workspace, rows)

    first = _discover(workspace, run_cli, FIRST_RUN)
    assert first.returncode == 0, first.stderr

    records = _state_records(workspace)
    assert len(records) == 1
    venue = records[0]
    assert venue["name"] == "Taylors Lakes Hotel & Bistro"
    assert venue["overture_id"] == "08f2f6f6-0000-7000-8000-000000000202"
    assert venue["overture_id_history"] == [
        "08f2f6f6-0000-7000-8000-000000000201",
        "08f2f6f6-0000-7000-8000-000000000202",
    ]
    assert venue["merged_overture_ids"] == [
        "08f2f6f6-0000-7000-8000-000000000201"
    ]
    assert venue["website"] == "https://new.example/"
    assert set(venue["websites"]) == {
        "https://new.example/",
        "https://old.example/",
    }
    assert set(venue["socials"]) == {
        "https://www.instagram.com/new",
        "https://www.facebook.com/old",
    }
    venue_id = venue["id"]

    second = _discover(workspace, run_cli, SECOND_RUN)
    assert second.returncode == 0, second.stderr
    records = _state_records(workspace)
    assert len(records) == 1
    assert records[0]["id"] == venue_id
    assert records[0]["merged_overture_ids"] == [
        "08f2f6f6-0000-7000-8000-000000000201"
    ]
    assert records[0]["overture_id_history"] == venue["overture_id_history"]


def test_discover_lower_confidence_duplicate_keeps_the_existing_venue_fields(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000251",
                name="Taylors Lakes Hotel",
                overture_confidence=0.95,
                phones=["+61 3 9000 0111"],
                websites=["https://primary.example/"],
                socials=["https://facebook.com/primary"],
                lat=-37.7010,
                lon=144.7980,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000252",
                name="Different Duplicate Name",
                overture_confidence=0.80,
                phones=["(03) 9000 0111"],
                websites=["https://secondary.example/"],
                socials=["https://instagram.com/secondary"],
                lat=-37.69,
                lon=144.81,
            ),
        ],
    )

    result = _discover(workspace, run_cli, FIRST_RUN)
    assert result.returncode == 0, result.stderr

    records = _state_records(workspace)
    assert len(records) == 1
    venue = records[0]
    assert venue["overture_id"] == "08f2f6f6-0000-7000-8000-000000000251"
    assert venue["name"] == "Taylors Lakes Hotel"
    assert venue["website"] == "https://primary.example/"
    assert venue["merged_overture_ids"] == [
        "08f2f6f6-0000-7000-8000-000000000252"
    ]
    assert set(venue["websites"]) == {
        "https://primary.example/",
        "https://secondary.example/",
    }
    assert set(venue["socials"]) == {
        "https://facebook.com/primary",
        "https://instagram.com/secondary",
    }


def test_discover_merges_rows_when_a_non_first_phone_matches(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000241",
                name="First Listing",
                overture_confidence=0.80,
                phones=["+61 3 9000 0081", "+61 3 9000 0082"],
                lat=-37.7000,
                lon=144.8000,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000242",
                name="Second Listing",
                overture_confidence=0.95,
                phones=["(03) 9000 0082"],
                lat=-37.65,
                lon=144.90,
            ),
        ],
    )

    result = _discover(workspace, run_cli, FIRST_RUN)
    assert result.returncode == 0, result.stderr

    records = _state_records(workspace)
    assert len(records) == 1
    venue = records[0]
    assert venue["overture_id"] == "08f2f6f6-0000-7000-8000-000000000242"
    assert venue["merged_overture_ids"] == [
        "08f2f6f6-0000-7000-8000-000000000241"
    ]
    assert set(venue["phones"]) == {
        "+61 3 9000 0081",
        "+61 3 9000 0082",
        "(03) 9000 0082",
    }


def test_discover_merges_similar_names_within_30m_without_matching_phone(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000211",
                name="The Royal Oak Hotal",
                overture_confidence=0.85,
                phones=["+61 3 9000 0001"],
                lat=-37.7000,
                lon=144.8000,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000212",
                name="The Royal Oak Hotel",
                overture_confidence=0.95,
                phones=["+61 3 9000 0002"],
                lat=-37.6998,
                lon=144.8000,
            ),
        ],
    )

    result = _discover(workspace, run_cli, FIRST_RUN)
    assert result.returncode == 0, result.stderr

    records = _state_records(workspace)
    assert len(records) == 1
    assert records[0]["overture_id"] == "08f2f6f6-0000-7000-8000-000000000212"
    assert records[0]["merged_overture_ids"] == [
        "08f2f6f6-0000-7000-8000-000000000211"
    ]


def test_discover_does_not_merge_similar_names_beyond_30m(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000221",
                name="Taylors Lakes Hotel",
                phones=["+61 3 9000 0011"],
                lat=-37.7000,
                lon=144.8000,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000222",
                name="Taylors Lakes Hotel",
                phones=["+61 3 9000 0012"],
                lat=-37.6995,
                lon=144.8000,
            ),
        ],
    )

    result = _discover(workspace, run_cli, FIRST_RUN)
    assert result.returncode == 0, result.stderr
    assert len(_state_records(workspace)) == 2


def test_discover_does_not_merge_dissimilar_names_within_30m(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000231",
                name="Sushi Express",
                phones=["+61 3 9000 0021"],
                lat=-37.7000,
                lon=144.8000,
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000232",
                name="Royal Oak Hotel",
                phones=["+61 3 9000 0022"],
                lat=-37.7001,
                lon=144.8000,
            ),
        ],
    )

    result = _discover(workspace, run_cli, FIRST_RUN)
    assert result.returncode == 0, result.stderr
    assert len(_state_records(workspace)) == 2


def test_discover_relinks_overture_id_churn_by_fingerprint_within_50m(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000301",
                phones=["+61 3 9000 0031"],
            )
        ],
    )
    first = _discover(workspace, run_cli, FIRST_RUN)
    assert first.returncode == 0, first.stderr
    original = _state_records(workspace)[0]

    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000302",
                phones=["+61 3 9000 0032"],
                lat=-37.7015,
                lon=144.7988,
            )
        ],
    )
    second = _discover(workspace, run_cli, SECOND_RUN)
    assert second.returncode == 0, second.stderr

    records = _state_records(workspace)
    assert len(records) == 1
    venue = records[0]
    assert venue["id"] == original["id"]
    assert venue["overture_id"] == "08f2f6f6-0000-7000-8000-000000000302"
    assert venue["overture_id_history"] == [
        "08f2f6f6-0000-7000-8000-000000000301",
        "08f2f6f6-0000-7000-8000-000000000302",
    ]
    assert venue["merged_overture_ids"] == []
    assert venue["first_seen_at"] == FIRST_RUN
    assert venue["missing_runs"] == 0


def test_id_churn_back_to_a_historical_id_does_not_record_a_merge(
    workspace: Path, run_cli
) -> None:
    first_row = _base_row(
        overture_id="08f2f6f6-0000-7000-8000-000000000331",
        phones=["+61 3 9000 0091"],
    )
    _write_overture_rows(workspace, [first_row])
    assert _discover(workspace, run_cli, FIRST_RUN).returncode == 0
    original = _state_records(workspace)[0]

    second_row = _base_row(
        overture_id="08f2f6f6-0000-7000-8000-000000000332",
        phones=["+61 3 9000 0092"],
        lat=-37.7015,
        lon=144.7988,
    )
    _write_overture_rows(workspace, [second_row])
    assert _discover(workspace, run_cli, SECOND_RUN).returncode == 0
    churned = _state_records(workspace)[0]
    assert churned["overture_id"] == second_row["overture_id"]
    assert churned["merged_overture_ids"] == []

    _write_overture_rows(workspace, [first_row])
    assert _discover(workspace, run_cli, THIRD_RUN).returncode == 0
    back = _state_records(workspace)[0]
    assert back["id"] == original["id"]
    assert back["overture_id"] == first_row["overture_id"]
    assert back["overture_id_history"] == [
        first_row["overture_id"],
        second_row["overture_id"],
    ]
    assert back["merged_overture_ids"] == []


def test_discover_reconciles_pre_existing_duplicate_venues(
    workspace: Path, run_cli
) -> None:
    config = Config.for_workspace(workspace)
    lower = Venue(
        id="01J8Z6Q2M3N4P5R6S7T8V9W0AA",
        overture_id="08f2f6f6-0000-7000-8000-000000000341",
        overture_id_history=["08f2f6f6-0000-7000-8000-000000000341"],
        fingerprint="taylors-lakes-hotel|taylors-lakes|3038",
        name="Taylors Lakes Hotel",
        category=AppCategory.PUB,
        lat=-37.7017638,
        lon=144.7986194,
        suburb="Taylors Lakes",
        postcode="3038",
        state="VIC",
        website="https://old.example/",
        websites=["https://old.example/"],
        socials=["https://facebook.com/old"],
        phone="+61 3 9000 0101",
        phones=["+61 3 9000 0101"],
        venue_confidence=0.80,
        first_seen_at=date(2026, 12, 1),
    )
    higher = Venue(
        id="01J8Z6Q2M3N4P5R6S7T8V9W0BB",
        overture_id="08f2f6f6-0000-7000-8000-000000000342",
        overture_id_history=["08f2f6f6-0000-7000-8000-000000000342"],
        fingerprint="taylors-lakes-hotel|taylors-lakes|3038",
        name="Taylors Lakes Hotel",
        category=AppCategory.PUB,
        lat=-37.7016,
        lon=144.7987,
        suburb="Taylors Lakes",
        postcode="3038",
        state="VIC",
        website="https://new.example/",
        websites=["https://new.example/"],
        socials=["https://instagram.com/new"],
        phone="+61 3 9000 0102",
        phones=["+61 3 9000 0102"],
        venue_confidence=0.95,
        first_seen_at=date(2026, 12, 8),
    )
    write_venues(config, [lower, higher])
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000341",
                phones=["+61 3 9000 0101"],
                websites=["https://old.example/"],
                socials=["https://facebook.com/old"],
                overture_confidence=0.95,
            )
        ],
    )

    result = _discover(workspace, run_cli, FIRST_RUN)
    assert result.returncode == 0, result.stderr

    records = _state_records(workspace)
    assert len(records) == 1
    merged = records[0]
    assert merged["id"] == higher.id
    assert merged["overture_id"] == higher.overture_id
    assert merged["merged_overture_ids"] == [
        "08f2f6f6-0000-7000-8000-000000000341"
    ]
    assert set(merged["websites"]) == {
        "https://new.example/",
        "https://old.example/",
    }
    assert set(merged["socials"]) == {
        "https://instagram.com/new",
        "https://facebook.com/old",
    }


def test_discover_does_not_relink_matching_fingerprint_beyond_50m(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000311",
                phones=["+61 3 9000 0041"],
            )
        ],
    )
    first = _discover(workspace, run_cli, FIRST_RUN)
    assert first.returncode == 0, first.stderr
    original = _state_records(workspace)[0]

    _write_overture_rows(
        workspace,
        [
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000312",
                phones=["+61 3 9000 0042"],
                lat=-37.6980,
                lon=144.7988,
            )
        ],
    )
    second = _discover(workspace, run_cli, SECOND_RUN)
    assert second.returncode == 0, second.stderr

    records = _state_records(workspace)
    assert len(records) == 2
    old = next(record for record in records if record["id"] == original["id"])
    assert old["overture_id"] == "08f2f6f6-0000-7000-8000-000000000311"
    assert old["missing_runs"] == 1
    assert old["publication_state"] == "draft"


def test_discover_closes_venue_after_two_consecutive_missing_runs_and_plan_skips_it(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace, [_base_row(phones=["+61 3 9000 0051"])]
    )
    first = _discover(workspace, run_cli, FIRST_RUN)
    assert first.returncode == 0, first.stderr
    original = _state_records(workspace)[0]

    _write_overture_rows(workspace, [])
    missing_once = _discover(workspace, run_cli, SECOND_RUN)
    assert missing_once.returncode == 0, missing_once.stderr
    once = _state_records(workspace)[0]
    assert once["id"] == original["id"]
    assert once["missing_runs"] == 1
    assert once["publication_state"] == "draft"

    missing_twice = _discover(workspace, run_cli, THIRD_RUN)
    assert missing_twice.returncode == 0, missing_twice.stderr
    closed = _state_records(workspace)[0]
    assert closed["id"] == original["id"]
    assert closed["missing_runs"] == 2
    assert closed["publication_state"] == "closed"
    assert closed["check_tier"] == "T0"
    assert closed["next_check_at"] is None

    plan = run_cli("plan", "--offline", "--as-of", THIRD_RUN)
    assert plan.returncode == 0, plan.stderr
    assert "plan: 0 venue(s) queued" in plan.stdout
    queue = json.loads(
        (workspace / ".cache" / "plan.json").read_text(encoding="utf-8")
    )
    assert queue["venue_ids"] == []


def test_discover_resets_missing_run_count_when_venue_reappears(
    workspace: Path, run_cli
) -> None:
    row = _base_row(phones=["+61 3 9000 0061"])
    _write_overture_rows(workspace, [row])
    assert _discover(workspace, run_cli, FIRST_RUN).returncode == 0
    original = _state_records(workspace)[0]

    _write_overture_rows(workspace, [])
    assert _discover(workspace, run_cli, SECOND_RUN).returncode == 0
    assert _state_records(workspace)[0]["missing_runs"] == 1

    _write_overture_rows(workspace, [row])
    assert _discover(workspace, run_cli, THIRD_RUN).returncode == 0
    back = _state_records(workspace)[0]
    assert back["id"] == original["id"]
    assert back["missing_runs"] == 0
    assert back["publication_state"] == "draft"


def test_discover_reopens_closed_venue_when_it_reappears(
    workspace: Path, run_cli
) -> None:
    row = _base_row(
        overture_id="08f2f6f6-0000-7000-8000-000000000321",
        phones=["+61 3 9000 0071"],
    )
    _write_overture_rows(workspace, [row])
    assert _discover(workspace, run_cli, FIRST_RUN).returncode == 0
    original = _state_records(workspace)[0]

    _write_overture_rows(workspace, [])
    assert _discover(workspace, run_cli, SECOND_RUN).returncode == 0
    assert _discover(workspace, run_cli, THIRD_RUN).returncode == 0
    assert _state_records(workspace)[0]["publication_state"] == "closed"

    _write_overture_rows(workspace, [row])
    assert _discover(workspace, run_cli, "2027-01-11").returncode == 0
    reappeared = _state_records(workspace)[0]
    assert reappeared["id"] == original["id"]
    assert reappeared["publication_state"] == "draft"
    assert reappeared["missing_runs"] == 0
