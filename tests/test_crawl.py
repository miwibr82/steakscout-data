from __future__ import annotations

import json
from pathlib import Path

from tests.test_discover import TRIAL_BBOX, _state_records


def _run_to_crawl(workspace: Path, run_cli) -> None:
    for args in (
        ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"),
        ("plan", "--offline", "--as-of", "2026-12-21"),
        ("crawl", "--offline", "--as-of", "2026-12-21"),
    ):
        result = run_cli(*args)
        assert result.returncode == 0, result.stderr


def test_plan_queues_discovered_venue_for_crawl(workspace: Path, run_cli) -> None:
    discover = run_cli(
        "discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"
    )
    assert discover.returncode == 0, discover.stderr
    venue_id = _state_records(workspace)[0]["id"]

    plan = run_cli("plan", "--offline", "--as-of", "2026-12-21")

    assert plan.returncode == 0, plan.stderr
    queue = json.loads((workspace / ".cache" / "plan.json").read_text("utf-8"))
    assert queue["venue_ids"] == [venue_id]


def test_crawl_fetches_fixture_pages_and_records_state(
    workspace: Path, run_cli
) -> None:
    _run_to_crawl(workspace, run_cli)

    venue = _state_records(workspace)[0]
    assert venue["last_checked_at"] == "2026-12-21"
    assert venue["attempts"] == 1
    assert venue["crawl_result"] == "complete"
    assert venue["crawl_stats"]["html"] == 2
    assert venue["content_hashes"]["homepage"].startswith("sha256:")

    cached = [
        json.loads(path.read_text("utf-8"))
        for path in (workspace / ".cache" / "http").glob("*.json")
    ]
    urls = {entry["url"] for entry in cached}
    assert urls == {
        "https://www.taylorslakeshotel.com.au/",
        "https://www.taylorslakeshotel.com.au/specials",
    }
    specials = next(
        entry
        for entry in cached
        if entry["url"] == "https://www.taylorslakeshotel.com.au/specials"
    )
    assert "Every Tuesday night" in specials["body"]

    crawl_index = json.loads(
        (workspace / ".cache" / "crawl" / f"{venue['id']}.json").read_text("utf-8")
    )
    assert [page["url"] for page in crawl_index["pages"]] == [
        "https://www.taylorslakeshotel.com.au/",
        "https://www.taylorslakeshotel.com.au/specials",
    ]
    assert crawl_index["pages"][1]["label"] == "Weekly Specials"


def test_crawl_offline_fails_fast_when_fixture_response_is_missing(
    workspace: Path, run_cli
) -> None:
    for args in (
        ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"),
        ("plan", "--offline", "--as-of", "2026-12-21"),
    ):
        assert run_cli(*args).returncode == 0

    responses_path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(responses_path.read_text("utf-8"))
    responses.pop("https://www.taylorslakeshotel.com.au/")
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    result = run_cli("crawl", "--offline", "--as-of", "2026-12-21")

    assert result.returncode == 1
    assert "no recorded fixture" in result.stderr


def test_crawl_offline_fails_fast_when_linked_fixture_is_missing(
    workspace: Path, run_cli
) -> None:
    for args in (
        ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", "2026-12-21"),
        ("plan", "--offline", "--as-of", "2026-12-21"),
    ):
        assert run_cli(*args).returncode == 0

    responses_path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(responses_path.read_text("utf-8"))
    responses.pop("https://www.taylorslakeshotel.com.au/specials")
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    result = run_cli("crawl", "--offline", "--as-of", "2026-12-21")

    assert result.returncode == 1
    assert "no recorded fixture" in result.stderr


def test_truncated_crawl_records_caps_and_does_not_become_no_steak(
    workspace: Path, run_cli
) -> None:
    home = workspace / "fixtures" / "http" / "taylors-lakes-home.html"
    links = "".join(
        f"<a href='/offers/page-{index}'>Offers Page {index}</a>"
        for index in range(1, 10)
    )
    home.write_text(
        f"<html><body><h1>Home</h1>{links}</body></html>", encoding="utf-8"
    )
    responses_path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(responses_path.read_text("utf-8"))
    for index in range(1, 10):
        responses[f"https://www.taylorslakeshotel.com.au/offers/page-{index}"] = {
            "status": 200,
            "headers": {"content-type": "text/html; charset=utf-8"},
            "body": f"<html><body><p>Offer page {index}.</p></body></html>",
        }
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    _run_to_crawl(workspace, run_cli)

    venue = _state_records(workspace)[0]
    assert venue["crawl_result"] == "truncated"
    assert venue["caps_hit"] == ["html_pages"]
    assert "crawl_truncated" in venue["quality_flags"]
    assert len(venue["pending_links"]) == 2
    assert venue["crawl_stats"]["html"] == 8

    extract = run_cli("extract", "--offline", "--as-of", "2026-12-21")
    assert extract.returncode == 0, extract.stderr
    assert _state_records(workspace)[0]["evidence_status"] == "unknown"


def test_link_extraction_rejects_lookalike_host() -> None:
    from steakscout.crawl import _extract_links

    html = (
        "<a href='https://inebar.com/specials'>Specials</a>"
        "<a href='https://www.winebar.com/menu'>Menu</a>"
    )
    links = _extract_links(html, "https://www.winebar.com/")
    assert [url for url, _, _ in links] == ["https://www.winebar.com/menu"]
