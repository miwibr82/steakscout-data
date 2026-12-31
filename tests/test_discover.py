from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
TRIAL_BBOX = "-37.82,144.75,-37.65,144.99"
GLOBAL_BBOX = "-90,-180,90,180"
DEFAULT_RELEASE = "2026-12-16.0"


def _base_row(**overrides: object) -> dict:
    overture_id = str(
        overrides.get("overture_id", "08f2f6f6-0000-7000-8000-000000000001")
    )
    suffix = int(overture_id[-3:]) if overture_id[-3:].isdigit() else 1
    phone = "+61 3 9217 9500" if suffix == 1 else f"+61 3 9217 {suffix:04d}"
    row = {
        "overture_id": overture_id,
        "name": "Taylors Lakes Hotel",
        "basic_category": "bar",
        "category_primary": "pub",
        "category_path": ["food_and_drink", "bar", "pub"],
        "overture_confidence": 0.93,
        "operating_status": "open",
        "websites": ["https://www.taylorslakeshotel.com.au/"],
        "socials": ["https://www.facebook.com/taylorslakeshotel"],
        "emails": ["info@taylorslakeshotel.com.au"],
        "phones": [phone],
        "brand_name": None,
        "brand_wikidata": None,
        "address_freeform": "7 Melton Highway",
        "locality": "Taylors Lakes",
        "region": "AU-VIC",
        "postcode": "3038",
        "lon": 144.7986194,
        "lat": -37.7017638,
    }
    row.update(overrides)
    return row


def _write_overture_rows(workspace: Path, rows: list[dict]) -> None:
    path = workspace / "fixtures" / "overture.jsonl"
    path.write_text(
        "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
    )


def _read_overture_rows(workspace: Path) -> list[dict]:
    path = workspace / "fixtures" / "overture.jsonl"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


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


def test_discover_accepts_state_selector_offline(
    workspace: Path, run_cli
) -> None:
    result = run_cli(
        "discover", "--offline", "--state", "VIC", "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    assert len(_state_records(workspace)) == 1


def test_discover_accepts_metro_selector_offline(
    workspace: Path, run_cli
) -> None:
    result = run_cli(
        "discover", "--offline", "--metro", "melbourne", "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    assert len(_state_records(workspace)) == 1


def test_discover_rejects_mutually_exclusive_selectors(
    workspace: Path, run_cli
) -> None:
    for extra in (
        ("--bbox", TRIAL_BBOX, "--state", "VIC"),
        ("--bbox", TRIAL_BBOX, "--metro", "melbourne"),
        ("--state", "VIC", "--metro", "melbourne"),
    ):
        result = run_cli("discover", "--offline", *extra, "--as-of", "2026-12-21")
        assert result.returncode != 0
        assert "not allowed" in result.stderr or "mutually exclusive" in result.stderr


def test_discover_rejects_unknown_selectors_and_release(
    workspace: Path, run_cli
) -> None:
    unknown_state = run_cli(
        "discover", "--offline", "--state", "XX", "--as-of", "2026-12-21"
    )
    assert unknown_state.returncode == 1
    assert "Unknown state selector" in unknown_state.stderr

    unknown_metro = run_cli(
        "discover", "--offline", "--metro", "sydney", "--as-of", "2026-12-21"
    )
    assert unknown_metro.returncode == 1
    assert "Unknown metro preset" in unknown_metro.stderr

    invalid_bbox = run_cli(
        "discover", "--offline", "--bbox", "1,2,3", "--as-of", "2026-12-21"
    )
    assert invalid_bbox.returncode == 1
    assert "bbox" in invalid_bbox.stderr

    invalid_release = run_cli(
        "discover",
        "--offline",
        "--bbox",
        TRIAL_BBOX,
        "--release",
        "../bad",
        "--as-of",
        "2026-12-21",
    )
    assert invalid_release.returncode == 1
    assert "release" in invalid_release.stderr.lower()


def test_discover_caches_filtered_extract_and_reuses_it_offline(
    workspace: Path, run_cli
) -> None:
    args = ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21")
    first = run_cli(*args)
    assert first.returncode == 0, first.stderr

    cache_files = list(
        (workspace / ".cache" / "overture" / DEFAULT_RELEASE).glob("*")
    )
    assert len(cache_files) == 1
    assert cache_files[0].stat().st_size > 0

    (workspace / "fixtures" / "overture.jsonl").unlink()

    cached = run_cli(*args)
    assert cached.returncode == 0, cached.stderr
    assert len(_state_records(workspace)) == 1


def test_discover_refresh_and_release_override_rebuild_the_extract(
    workspace: Path, run_cli
) -> None:
    args = ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21")
    assert run_cli(*args).returncode == 0

    rows = _read_overture_rows(workspace)
    rows.append(
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000002",
            name="Second Venue",
            lon=144.80,
            lat=-37.70,
        )
    )
    _write_overture_rows(workspace, rows)

    stale = run_cli(*args)
    assert stale.returncode == 0, stale.stderr
    assert len(_state_records(workspace)) == 1

    refreshed = run_cli(*args, "--refresh-overture")
    assert refreshed.returncode == 0, refreshed.stderr
    assert len(_state_records(workspace)) == 2

    rows.append(
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000003",
            name="Third Venue",
            lon=144.81,
            lat=-37.71,
        )
    )
    _write_overture_rows(workspace, rows)

    released = run_cli(*args, "--release", "2027-01-15.0")
    assert released.returncode == 0, released.stderr
    assert len(_state_records(workspace)) == 3
    assert list((workspace / ".cache" / "overture" / "2027-01-15.0").glob("*"))


def test_discover_records_hard_exclusions_as_tombstones(
    workspace: Path, run_cli
) -> None:
    rows = [
        _base_row(),
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000101",
            name="Closed Pub",
            operating_status="permanently_closed",
        ),
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000102",
            name="Low Confidence Pub",
            overture_confidence=0.59,
        ),
        {
            "overture_id": "08f2f6f6-0000-7000-8000-000000000103",
            "name": "Missing Coordinates Pub",
            "basic_category": "bar",
            "category_primary": "pub",
            "category_path": ["food_and_drink", "bar", "pub"],
            "overture_confidence": 0.9,
            "operating_status": "open",
            "websites": ["https://missing.example/"],
            "region": "AU-VIC",
        },
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000104",
            name="London Pub",
            lat=51.5074,
            lon=-0.1278,
            region="AU-VIC",
        ),
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000105",
            name="Socials Only Cafe",
            websites=[],
            socials=["https://www.facebook.com/socialsonly"],
        ),
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000106",
            name="Social Website Cafe",
            websites=["https://www.instagram.com/socialwebsite"],
            socials=[],
        ),
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000107",
            name="Sakura",
            basic_category="restaurant",
            category_primary="sushi_restaurant",
            category_path=["food_and_drink", "restaurant", "sushi_restaurant"],
        ),
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000108",
            name="Corner Kitchen",
            basic_category="restaurant",
            category_primary="restaurant",
            category_path=["food_and_drink", "restaurant"],
        ),
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000109",
            name="The Steak Grill",
            basic_category="restaurant",
            category_primary="restaurant",
            category_path=["food_and_drink", "restaurant"],
        ),
        _base_row(
            overture_id="08f2f6f6-0000-7000-8000-000000000110",
            name="The Local",
        ),
    ]
    _write_overture_rows(workspace, rows)

    result = run_cli(
        "discover", "--offline", "--bbox", GLOBAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr

    records = {record["name"]: record for record in _state_records(workspace)}
    expected_reasons = {
        "Closed Pub": "permanently_closed",
        "Low Confidence Pub": "low_confidence",
        "Missing Coordinates Pub": "missing_coordinates",
        "London Pub": "outside_australia",
        "Socials Only Cafe": "no_website",
        "Social Website Cafe": "no_website",
        "Sakura": "irrelevant_category",
        "Corner Kitchen": "name_no_signal",
    }
    for name, reason in expected_reasons.items():
        record = records[name]
        assert record["publication_state"] == "excluded"
        assert record["check_tier"] == "T0"
        assert record["exclusion_reason"] == reason

    assert records["Socials Only Cafe"]["website"] is None
    assert records["Missing Coordinates Pub"]["lat"] is None
    assert records["Missing Coordinates Pub"]["lon"] is None

    for name in ("Taylors Lakes Hotel", "The Steak Grill", "The Local"):
        assert records[name]["publication_state"] == "draft"
        assert records[name]["check_tier"] == "T1"
        assert records[name]["exclusion_reason"] is None
        assert ULID_RE.match(records[name]["id"])

    assert records["The Steak Grill"]["category"] == "restaurant"
    assert records["The Steak Grill"]["category_raw"] == "restaurant"


def test_discover_retains_raw_primary_category_in_state(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(
                basic_category="bar",
                category_primary="gastropub",
                category_path=["food_and_drink", "bar", "gastropub"],
            )
        ],
    )

    result = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert result.returncode == 0, result.stderr
    venue = _state_records(workspace)[0]
    assert venue["category"] == "pub"
    assert venue["category_raw"] == "gastropub"
