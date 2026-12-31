from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from steakscout.config import Config
from steakscout.crawl import (
    DomainDelay,
    HttpTransport,
    PageResponse,
    _fetch_page,
    crawl,
    page_cache_path,
)
from steakscout.models import AppCategory, PublicationState, Venue
from steakscout.state import write_venues
from tests.test_discover import TRIAL_BBOX, _state_records

AS_OF = "2026-12-21"


def _run_to_crawl(workspace: Path, run_cli) -> None:
    for args in (
        ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", AS_OF),
        ("plan", "--offline", "--as-of", AS_OF),
        ("crawl", "--offline", "--as-of", AS_OF),
    ):
        result = run_cli(*args)
        assert result.returncode == 0, result.stderr


def _set_fixture_response(
    workspace: Path, url: str, **entry: object
) -> None:
    path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(path.read_text("utf-8"))
    responses[url] = entry
    path.write_text(json.dumps(responses), encoding="utf-8")


def _venue(venue_id: str, **overrides: object) -> Venue:
    data: dict = {
        "id": venue_id,
        "overture_id": f"ov-{venue_id}",
        "fingerprint": f"venue-{venue_id}|taylors-lakes|3038",
        "name": f"Venue {venue_id[-2:]}",
        "category": AppCategory.PUB,
        "lat": -37.70,
        "lon": 144.80,
        "suburb": "Taylors Lakes",
        "postcode": "3038",
        "state": "VIC",
        "website": "https://royaloak.example/",
        "first_seen_at": date(2026, 12, 21),
    }
    data.update(overrides)
    return Venue(**data)


def test_domain_delay_is_at_least_one_second_and_shared_per_domain() -> None:
    clock = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds

    limiter = DomainDelay(1.0, clock=lambda: clock[0], sleep=sleep)

    assert limiter.wait("https://www.example.com/") == 0.0
    assert limiter.wait("https://example.com/about") == pytest.approx(1.0)
    assert limiter.wait("https://example.org/") == 0.0
    assert limiter.wait("https://example.com/menu") == pytest.approx(1.0)
    assert slept == pytest.approx([1.0, 1.0])


def test_domain_delay_does_not_wait_when_enough_time_has_passed() -> None:
    clock = [10.0]
    slept: list[float] = []
    limiter = DomainDelay(1.0, clock=lambda: clock[0], sleep=slept.append)

    limiter.wait("https://example.com/")
    clock[0] += 1.5
    assert limiter.wait("https://example.com/menu") == 0.0
    assert slept == []


def test_robots_s3_access_denied_is_robots_unavailable(
    workspace: Path, run_cli
) -> None:
    _set_fixture_response(
        workspace,
        "https://www.taylorslakeshotel.com.au/robots.txt",
        status=403,
        headers={"content-type": "application/xml"},
        body="<Error><Code>AccessDenied</Code></Error>",
    )
    _run_to_crawl(workspace, run_cli)

    venue = _state_records(workspace)[0]
    assert venue["crawl_result"] == "complete"
    assert venue["blocked_reason"] is None
    assert venue["crawl_stats"]["html"] == 2


def test_robots_s3_no_such_key_is_robots_unavailable(
    workspace: Path, run_cli
) -> None:
    _set_fixture_response(
        workspace,
        "https://www.taylorslakeshotel.com.au/robots.txt",
        status=403,
        headers={"content-type": "application/xml"},
        body="<Error><Code>NoSuchKey</Code></Error>",
    )
    _run_to_crawl(workspace, run_cli)

    venue = _state_records(workspace)[0]
    assert venue["crawl_result"] == "complete"
    assert venue["blocked_reason"] is None


def test_http_transport_sends_declared_user_agent(tmp_path: Path) -> None:
    config = Config.for_workspace(tmp_path)
    transport = HttpTransport(config)
    try:
        assert transport._client.headers["User-Agent"] == config.user_agent
    finally:
        transport.close()


def test_robots_disallow_blocks_fetch_and_schedules_backoff(
    workspace: Path, run_cli
) -> None:
    _set_fixture_response(
        workspace,
        "https://www.taylorslakeshotel.com.au/robots.txt",
        status=200,
        headers={"content-type": "text/plain"},
        body="User-agent: *\nDisallow: /\n",
    )
    for args in (
        ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", AS_OF),
        ("plan", "--offline", "--as-of", AS_OF),
    ):
        assert run_cli(*args).returncode == 0
    crawl = run_cli("crawl", "--offline", "--as-of", AS_OF)
    assert crawl.returncode == 0, crawl.stderr

    venue = _state_records(workspace)[0]
    assert venue["crawl_result"] == "blocked"
    assert venue["blocked_reason"] == "robots"
    assert venue["evidence_status"] == "blocked"
    assert venue["last_error"] is None
    assert venue["attempts"] == 1
    assert venue["last_checked_at"] == AS_OF
    assert venue["next_check_at"] == "2026-12-22"
    assert not (workspace / ".cache" / "http").exists()
    assert not (workspace / ".cache" / "scratch").exists()

    same_day = run_cli("plan", "--offline", "--as-of", AS_OF)
    assert same_day.returncode == 0, same_day.stderr
    assert json.loads((workspace / ".cache" / "plan.json").read_text("utf-8"))[
        "venue_ids"
    ] == []

    next_day = run_cli("plan", "--offline", "--as-of", "2026-12-22")
    assert next_day.returncode == 0, next_day.stderr
    assert json.loads((workspace / ".cache" / "plan.json").read_text("utf-8"))[
        "venue_ids"
    ] == [venue["id"]]


def test_robots_disallowed_subpage_is_skipped_with_partial_block(
    workspace: Path, run_cli
) -> None:
    _set_fixture_response(
        workspace,
        "https://www.taylorslakeshotel.com.au/robots.txt",
        status=200,
        headers={"content-type": "text/plain"},
        body="User-agent: *\nDisallow: /specials\n",
    )
    _run_to_crawl(workspace, run_cli)

    venue = _state_records(workspace)[0]
    assert venue["crawl_result"] == "complete"
    assert venue["crawl_stats"]["html"] == 1
    assert "partial_block" in venue["quality_flags"]


def test_http_cache_is_url_hash_keyed_and_reused_until_refresh(
    workspace: Path, run_cli
) -> None:
    _run_to_crawl(workspace, run_cli)
    config = Config.for_workspace(workspace)
    home_url = "https://www.taylorslakeshotel.com.au/"
    expected_name = hashlib.sha256(home_url.encode("utf-8")).hexdigest() + ".json"
    cache_path = config.http_cache_dir / expected_name
    assert page_cache_path(config, home_url) == cache_path
    cached = json.loads(cache_path.read_text("utf-8"))
    assert cached["url"] == home_url
    assert cached["status"] == 200
    assert "Taylors Lakes Hotel" in cached["body"]

    _set_fixture_response(
        workspace,
        "https://www.taylorslakeshotel.com.au/specials",
        status=200,
        headers={"content-type": "text/html"},
        body="<html><body><h1>Changed Specials</h1></body></html>",
    )
    first_hash = next(
        record["content_hashes"][
            "https://www.taylorslakeshotel.com.au/specials"
        ]
        for record in _state_records(workspace)
    )

    second = run_cli("crawl", "--offline", "--as-of", AS_OF)
    assert second.returncode == 0, second.stderr
    assert (
        _state_records(workspace)[0]["content_hashes"][
            "https://www.taylorslakeshotel.com.au/specials"
        ]
        == first_hash
    )

    refreshed = run_cli("crawl", "--offline", "--as-of", AS_OF, "--refresh")
    assert refreshed.returncode == 0, refreshed.stderr
    assert (
        _state_records(workspace)[0]["content_hashes"][
            "https://www.taylorslakeshotel.com.au/specials"
        ]
        != first_hash
    )


def test_http_cache_revalidates_with_etag_and_last_modified(tmp_path: Path) -> None:
    config = Config.for_workspace(tmp_path)
    url = "https://example.com/menu"

    class FakeLiveTransport:
        is_live = True

        def __init__(self) -> None:
            self.calls: list[dict[str, str]] = []

        def get(
            self, url: str, headers: dict[str, str] | None = None
        ) -> PageResponse:
            self.calls.append(dict(headers or {}))
            if headers and headers.get("If-None-Match") == '"v1"':
                return PageResponse(status=304, headers={}, body="")
            if headers and headers.get("If-Modified-Since"):
                return PageResponse(status=304, headers={}, body="")
            return PageResponse(
                status=200,
                headers={"etag": '"v1"', "last-modified": "Mon, 01 Dec 2026 00:00:00 GMT"},
                body="<html>menu v1</html>",
            )

    transport = FakeLiveTransport()
    first = _fetch_page(
        config, transport, url, refresh=False, as_of=date(2026, 12, 21)
    )
    assert first.body == "<html>menu v1</html>"
    assert transport.calls[0] == {}

    second = _fetch_page(
        config, transport, url, refresh=False, as_of=date(2026, 12, 22)
    )
    assert transport.calls[1]["If-None-Match"] == '"v1"'
    assert transport.calls[1]["If-Modified-Since"] == "Mon, 01 Dec 2026 00:00:00 GMT"
    assert second.body == "<html>menu v1</html>"
    assert second.status == 200

    third = _fetch_page(
        config, transport, url, refresh=True, as_of=date(2026, 12, 23)
    )
    assert transport.calls[2] == {}
    assert third.status == 200


def test_scratch_is_cleaned_after_success_and_failure(
    workspace: Path, run_cli
) -> None:
    _run_to_crawl(workspace, run_cli)
    assert not (workspace / ".cache" / "scratch").exists()

    crawl_index = json.loads(
        (workspace / ".cache" / "crawl" / f"{_state_records(workspace)[0]['id']}.json").read_text(
            "utf-8"
        )
    )
    assert all("body" not in page for page in crawl_index["pages"])

    responses_path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(responses_path.read_text("utf-8"))
    responses.pop("https://www.taylorslakeshotel.com.au/specials")
    responses_path.write_text(json.dumps(responses), encoding="utf-8")
    (workspace / ".cache" / "http").rename(workspace / ".cache" / "http-old")

    failed = run_cli("crawl", "--offline", "--as-of", AS_OF)
    assert failed.returncode == 1
    assert "no recorded fixture" in failed.stderr
    assert not (workspace / ".cache" / "scratch").exists()


def test_homepage_http_error_records_error_and_schedules_backoff(
    workspace: Path, run_cli
) -> None:
    _set_fixture_response(
        workspace,
        "https://www.taylorslakeshotel.com.au/",
        status=500,
        headers={"content-type": "text/html"},
        body="server error",
    )
    for args in (
        ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", AS_OF),
        ("plan", "--offline", "--as-of", AS_OF),
    ):
        assert run_cli(*args).returncode == 0
    crawl = run_cli("crawl", "--offline", "--as-of", AS_OF)
    assert crawl.returncode == 0, crawl.stderr

    venue = _state_records(workspace)[0]
    assert venue["crawl_result"] == "error"
    assert venue["evidence_status"] == "error"
    assert venue["http_status"] == 500
    assert "http_500" in venue["last_error"]
    assert venue["attempts"] == 1
    assert venue["next_check_at"] == "2026-12-22"
    assert venue["last_checked_at"] == AS_OF
    assert not (workspace / ".cache" / "scratch").exists()


def test_second_truncation_parks_and_keeps_pending_scores_bounded(
    workspace: Path, run_cli
) -> None:
    home = workspace / "fixtures" / "http" / "taylors-lakes-home.html"
    links = "".join(
        f"<a href='/offers/page-{index}'>Offers Page {index}</a>"
        for index in range(1, 21)
    )
    home.write_text(
        f"<html><body><h1>Home</h1>{links}</body></html>", encoding="utf-8"
    )
    responses_path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(responses_path.read_text("utf-8"))
    for index in range(1, 21):
        responses[f"https://www.taylorslakeshotel.com.au/offers/page-{index}"] = {
            "status": 200,
            "headers": {"content-type": "text/html; charset=utf-8"},
            "body": f"<html><body><p>Offer page {index}.</p></body></html>",
        }
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    for args in (
        ("discover", "--offline", "--bbox", TRIAL_BBOX, "--as-of", AS_OF),
        ("plan", "--offline", "--as-of", AS_OF),
    ):
        assert run_cli(*args).returncode == 0

    config = Config(root=workspace, min_domain_delay_seconds=0.0)
    assert crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21)) == 1
    first = _state_records(workspace)[0]
    assert first["crawl_result"] == "truncated"
    assert first["attempts"] == 1
    assert max(item["score"] for item in first["pending_links"]) < 100.0

    assert crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 22)) == 1
    second = _state_records(workspace)[0]
    assert second["crawl_result"] == "truncated"
    assert second["attempts"] == 2
    assert second["next_check_at"] == "2027-06-20"
    assert max(item["score"] for item in second["pending_links"]) < 100.0


def test_crawl_success_schedules_t1_park_after_static_pass(
    workspace: Path, run_cli
) -> None:
    _run_to_crawl(workspace, run_cli)
    venue = _state_records(workspace)[0]
    assert venue["check_tier"] == "T1"
    assert venue["next_check_at"] == "2027-06-19"
    assert venue["last_checked_at"] == AS_OF
    assert venue["attempts"] == 1
    assert venue["last_error"] is None


def test_plan_honours_tier_next_check_budget_and_as_of(
    workspace: Path, run_cli
) -> None:
    config = Config.for_workspace(workspace)
    venues = [
        _venue(
            "01J8Z6Q2M3N4P5R6S7T8V9W0A1",
            check_tier="T3",
            next_check_at=date(2026, 12, 20),
        ),
        _venue(
            "01J8Z6Q2M3N4P5R6S7T8V9W0B2",
            check_tier="T3",
            next_check_at=date(2026, 12, 22),
        ),
        _venue(
            "01J8Z6Q2M3N4P5R6S7T8V9W0C3",
            check_tier="T4",
            next_check_at=date(2026, 12, 21),
        ),
        _venue(
            "01J8Z6Q2M3N4P5R6S7T8V9W0D4",
            check_tier="T0",
            publication_state=PublicationState.EXCLUDED,
            next_check_at=None,
        ),
        _venue(
            "01J8Z6Q2M3N4P5R6S7T8V9W0E5",
            publication_state=PublicationState.CLOSED,
        ),
    ]
    write_venues(config, venues)

    def queue_for(*args: str) -> list[str]:
        result = run_cli("plan", *args)
        assert result.returncode == 0, result.stderr
        return json.loads((workspace / ".cache" / "plan.json").read_text("utf-8"))[
            "venue_ids"
        ]

    assert queue_for("--offline", "--as-of", "2026-12-21") == [
        "01J8Z6Q2M3N4P5R6S7T8V9W0A1",
        "01J8Z6Q2M3N4P5R6S7T8V9W0C3",
    ]
    assert queue_for("--offline", "--as-of", "2026-12-21", "--tier", "t3") == [
        "01J8Z6Q2M3N4P5R6S7T8V9W0A1",
    ]
    assert queue_for(
        "--offline", "--as-of", "2026-12-21", "--max-venues", "1"
    ) == ["01J8Z6Q2M3N4P5R6S7T8V9W0A1"]
    assert queue_for("--offline", "--as-of", "2026-12-22", "--tier", "T3") == [
        "01J8Z6Q2M3N4P5R6S7T8V9W0A1",
        "01J8Z6Q2M3N4P5R6S7T8V9W0B2",
    ]
    negative = run_cli("plan", "--offline", "--as-of", "2026-12-21", "--max-venues", "-1")
    assert negative.returncode == 1
