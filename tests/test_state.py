from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from steakscout.config import Config
from steakscout.models import (
    AppCategory,
    CrawlResult,
    CrawlStats,
    EvidenceStatus,
    Venue,
)
from steakscout.state import (
    read_venues,
    update_run_record,
    write_venues,
)
from tests.test_crawl import _run_to_crawl
from tests.test_discover import (
    GLOBAL_BBOX,
    ULID_RE,
    _base_row,
    _state_records,
    _write_overture_rows,
)


def _venue(
    venue_id: str,
    *,
    state: str,
    overture_id: str | None = None,
    name: str = "The Royal Oak",
) -> Venue:
    return Venue(
        id=venue_id,
        overture_id=overture_id or venue_id,
        overture_id_history=[overture_id or venue_id],
        fingerprint="the-royal-oak|taylors-lakes|3038",
        name=name,
        category=AppCategory.PUB,
        lat=-37.70,
        lon=144.80,
        suburb="Taylors Lakes",
        postcode="3038",
        state=state,
        website="https://royaloak.example/",
        websites=["https://royaloak.example/"],
        socials=["https://facebook.com/royaloak"],
        merged_overture_ids=[],
        missing_runs=0,
        first_seen_at=date(2026, 12, 21),
    )


def test_state_is_sharded_by_state_sorted_by_id_with_unknown_shard(
    tmp_path: Path,
) -> None:
    config = Config.for_workspace(tmp_path)
    venues = [
        _venue("01J8Z6Q2M3N4P5R6S7T8V9W0ZZ", state="VIC"),
        _venue("01J8Z6Q2M3N4P5R6S7T8V9W0AA", state="VIC"),
        _venue("01J8Z6Q2M3N4P5R6S7T8V9W0BB", state="NSW"),
        _venue("01J8Z6Q2M3N4P5R6S7T8V9W0CC", state="UNKNOWN"),
    ]

    write_venues(config, venues)

    directory = config.venues_dir
    assert sorted(path.name for path in directory.glob("*.jsonl")) == [
        "NSW.jsonl",
        "VIC.jsonl",
        "_unknown.jsonl",
    ]
    vic_lines = (directory / "VIC.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["id"] for line in vic_lines] == [
        "01J8Z6Q2M3N4P5R6S7T8V9W0AA",
        "01J8Z6Q2M3N4P5R6S7T8V9W0ZZ",
    ]
    assert read_venues(config).keys() == {venue.id for venue in venues}


def test_round_trip_preserves_fields_and_removes_empty_shards(
    tmp_path: Path,
) -> None:
    config = Config.for_workspace(tmp_path)
    vic = _venue("01J8Z6Q2M3N4P5R6S7T8V9W0AA", state="VIC")
    nsw = _venue("01J8Z6Q2M3N4P5R6S7T8V9W0BB", state="NSW")
    write_venues(config, [vic, nsw])

    shard = config.venues_dir / "VIC.jsonl"
    first_line = shard.read_text(encoding="utf-8")
    first_keys = list(json.loads(first_line.strip()).keys())
    assert first_keys == list(Venue.model_fields)

    loaded = read_venues(config)
    assert loaded[vic.id] == vic
    assert loaded[nsw.id] == nsw

    write_venues(config, loaded.values())
    assert shard.read_text(encoding="utf-8") == first_line

    moved = vic.model_copy(update={"state": "NSW"})
    write_venues(config, [moved, nsw])
    assert not shard.exists()
    assert len(read_venues(config)) == 2


def test_read_venues_globs_every_shard_and_ignores_empty_lines(
    tmp_path: Path,
) -> None:
    config = Config.for_workspace(tmp_path)
    config.venues_dir.mkdir(parents=True, exist_ok=True)
    vic = _venue("01J8Z6Q2M3N4P5R6S7T8V9W0AA", state="VIC")
    nsw = _venue("01J8Z6Q2M3N4P5R6S7T8V9W0BB", state="NSW")
    (config.venues_dir / "VIC.jsonl").write_text(
        vic.model_dump_json(by_alias=True) + "\n\n", encoding="utf-8"
    )
    (config.venues_dir / "NSW.jsonl").write_text(
        nsw.model_dump_json(by_alias=True) + "\n", encoding="utf-8"
    )

    loaded = read_venues(config)
    assert set(loaded) == {vic.id, nsw.id}


def test_discover_writes_run_record_with_funnel_timings_errors_and_budget(
    workspace: Path, run_cli
) -> None:
    _write_overture_rows(
        workspace,
        [
            _base_row(),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000111",
                name="No Website Pub",
                websites=[],
            ),
            _base_row(
                overture_id="08f2f6f6-0000-7000-8000-000000000112",
                name="Closed Pub",
                operating_status="permanently_closed",
            ),
        ],
    )

    result = run_cli(
        "discover",
        "--offline",
        "--bbox",
        GLOBAL_BBOX,
        "--as-of",
        "2026-12-21",
    )
    assert result.returncode == 0, result.stderr

    run_file = workspace / "state" / "runs" / "2026-12-21.json"
    assert run_file.exists()
    record = json.loads(run_file.read_text(encoding="utf-8"))
    assert record["date"] == "2026-12-21"
    assert record["funnel"]["discovered"] == 3
    assert record["funnel"]["excluded"]["no_website"] == 1
    assert record["funnel"]["excluded"]["permanently_closed"] == 1
    assert record["funnel"]["plausible"] == 1
    assert record["funnel"]["crawled"] == 0
    assert record["funnel"]["evidence_found"] == 0
    assert record["funnel"]["published"] == 0
    assert isinstance(record["timings"]["discover"], (int, float))
    assert record["timings"]["discover"] >= 0
    assert record["error_counts"]["error"] == 0
    assert record["error_counts"]["blocked"] == 0
    assert "budget" in record
    for venue in _state_records(workspace):
        assert ULID_RE.match(venue["id"])


def test_run_record_caps_and_errors_only_count_venues_checked_that_day(
    tmp_path: Path,
) -> None:
    config = Config.for_workspace(tmp_path)
    previous = _venue("01J8Z6Q2M3N4P5R6S7T8V9W0AA", state="VIC").model_copy(
        update={
            "last_checked_at": date(2026, 12, 20),
            "crawl_result": CrawlResult.TRUNCATED,
            "evidence_status": EvidenceStatus.UNKNOWN,
            "caps_hit": ["html_pages"],
            "crawl_stats": CrawlStats(html=5),
            "last_error": "old failure",
        }
    )
    today = _venue("01J8Z6Q2M3N4P5R6S7T8V9W0BB", state="VIC").model_copy(
        update={
            "last_checked_at": date(2026, 12, 21),
            "crawl_result": CrawlResult.TRUNCATED,
            "evidence_status": EvidenceStatus.UNKNOWN,
            "caps_hit": ["pdfs"],
            "crawl_stats": CrawlStats(html=8, pdfs=1),
        }
    )
    write_venues(config, [previous, today])

    record = update_run_record(
        config,
        as_of=date(2026, 12, 21),
        stage="crawl",
        duration_ms=12.5,
    )

    assert record["cap_hits"] == {"pdfs": 1}
    assert record["truncated_unknown"] == 1
    assert record["error_counts"]["with_last_error"] == 0
    assert record["budget"]["venues_crawled"] == 1
    assert record["budget"]["html_pages"] == 8
    assert record["budget"]["pdfs"] == 1


def test_full_chain_merges_stage_timings_into_one_run_record(
    workspace: Path, run_cli
) -> None:
    _run_to_crawl(workspace, run_cli)
    for stage in ("extract", "derive"):
        result = run_cli(stage, "--offline", "--as-of", "2026-12-21")
        assert result.returncode == 0, result.stderr
    result = run_cli(
        "publish",
        "--offline",
        "--as-of",
        "2026-12-21",
        "--out",
        "dist",
        "--store",
        "local",
    )
    assert result.returncode == 0, result.stderr

    record = json.loads(
        (workspace / "state" / "runs" / "2026-12-21.json").read_text(
            encoding="utf-8"
        )
    )
    assert set(record["timings"]) >= {
        "discover",
        "plan",
        "crawl",
        "extract",
        "derive",
        "publish",
    }
    assert record["funnel"]["discovered"] == 1
    assert record["funnel"]["plausible"] == 1
    assert record["funnel"]["crawled"] == 1
    assert record["funnel"]["evidence_found"] == 1
    assert record["funnel"]["published"] == 1
    assert record["budget"]["venues_crawled"] == 1
    assert record["budget"]["html_pages"] == 2
