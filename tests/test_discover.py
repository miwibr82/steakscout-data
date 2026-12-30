from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
TRIAL_BBOX = "-37.82,144.75,-37.65,144.99"


def _state_records(workspace: Path) -> list[dict]:
    records = []
    for shard in sorted((workspace / "state" / "venues").glob("*.jsonl")):
        for line in shard.read_text(encoding="utf-8").splitlines():
            if line.strip():
                records.append(json.loads(line))
    return records


def test_discover_turns_recorded_overture_row_into_durable_venue(
    workspace: Path, run_cli
) -> None:
    result = run_cli(
        "discover",
        "--offline",
        "--bbox",
        TRIAL_BBOX,
        "--as-of",
        "2026-12-21",
    )

    assert result.returncode == 0, result.stderr

    shards = sorted(p.name for p in (workspace / "state" / "venues").glob("*.jsonl"))
    assert shards == ["VIC.jsonl"]

    records = _state_records(workspace)
    assert len(records) == 1
    venue = records[0]

    assert ULID_RE.match(venue["id"])
    assert venue["overture_id"] == "08f2f6f6-0000-7000-8000-000000000001"
    assert venue["name"] == "Taylors Lakes Hotel"
    assert venue["category"] == "pub"
    assert venue["street"] == "7 Melton Highway"
    assert venue["suburb"] == "Taylors Lakes"
    assert venue["postcode"] == "3038"
    assert venue["state"] == "VIC"
    assert venue["lat"] == pytest.approx(-37.7017638)
    assert venue["lon"] == pytest.approx(144.7986194)
    assert venue["website"] == "https://www.taylorslakeshotel.com.au/"
    assert venue["phone"] == "+61 3 9217 9500"
    assert venue["evidence_status"] == "unknown"
    assert venue["publication_state"] == "draft"
    assert venue["first_seen_at"] == "2026-12-21"


def test_discover_is_idempotent_for_the_same_overture_id(
    workspace: Path, run_cli
) -> None:
    args = ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21")
    assert run_cli(*args).returncode == 0
    first_id = _state_records(workspace)[0]["id"]

    second = run_cli(*args)

    assert second.returncode == 0, second.stderr
    records = _state_records(workspace)
    assert len(records) == 1
    assert records[0]["id"] == first_id


def test_discover_filters_rows_outside_requested_bbox(
    workspace: Path, run_cli
) -> None:
    result = run_cli(
        "discover",
        "--offline",
        "--bbox",
        "-33.9,151.0,-33.7,151.3",
        "--as-of",
        "2026-12-21",
    )

    assert result.returncode == 0, result.stderr
    assert _state_records(workspace) == []
