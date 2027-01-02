from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from steakscout.config import Config
from steakscout.crawl import DomainDelay, _fetch_page, crawl
from steakscout.derive import derive
from steakscout.extract import extract
from steakscout.models import (
    AppCategory,
    CrawlResult,
    EvidenceStatus,
    PublicationState,
    Special,
    Venue,
)
from steakscout.state import read_venues, write_venues
from tests.test_discover import TRIAL_BBOX, _state_records

HOME = "https://www.taylorslakeshotel.com.au/"
ROBOTS = f"{HOME}robots.txt"
VENUE_ID = "01J8Z6Q2M3N4P5R6S7T8V9W0A1"
AS_OF = date(2026, 12, 21)


def _venue(**overrides: object) -> Venue:
    data: dict = {
        "id": VENUE_ID,
        "overture_id": "ov-1",
        "fingerprint": "taylors-lakes-hotel|taylors-lakes|3038",
        "name": "Taylors Lakes Hotel",
        "category": AppCategory.PUB,
        "lat": -37.7017638,
        "lon": 144.7986194,
        "suburb": "Taylors Lakes",
        "postcode": "3038",
        "state": "VIC",
        "website": HOME,
        "first_seen_at": AS_OF,
    }
    data.update(overrides)
    return Venue(**data)


def _special(verified: date = AS_OF) -> Special:
    return Special(
        days=["tue"],
        deal="Every Tuesday night rump steak $25",
        source_url=f"{HOME}specials",
        source_label="Specials",
        source_kind="static_html",
        evidence="Every Tuesday night rump steak $25",
        last_verified_at=verified,
    )


def _html(body: str, title: str = "Home") -> dict:
    return {
        "status": 200,
        "headers": {"content-type": "text/html; charset=utf-8"},
        "body": f"<html><head><title>{title}</title></head><body>{body}</body></html>",
    }


def _prepare(
    workspace: Path,
    *,
    robots: dict | None = None,
    home: dict | None = None,
    pages: dict[str, dict] | None = None,
    renders: dict[str, dict] | None = None,
    config_kwargs: dict | None = None,
    venue: Venue | None = None,
) -> Config:
    http_dir = workspace / "fixtures" / "http"
    http_dir.mkdir(parents=True, exist_ok=True)
    responses: dict[str, object] = {
        ROBOTS: robots
        or {
            "status": 200,
            "headers": {"content-type": "text/plain"},
            "body": "User-agent: *\nAllow: /\n",
        },
        HOME: home or _html("<h1>Taylors Lakes Hotel</h1>"),
        **(pages or {}),
    }
    (http_dir / "responses.json").write_text(
        json.dumps(responses), encoding="utf-8"
    )
    render_dir = workspace / "fixtures" / "render"
    render_dir.mkdir(parents=True, exist_ok=True)
    (render_dir / "responses.json").write_text(
        json.dumps(renders or {}), encoding="utf-8"
    )
    config = Config(
        root=workspace,
        min_domain_delay_seconds=0.0,
        **(config_kwargs or {}),
    )
    active_venue = venue or _venue()
    write_venues(config, [active_venue])
    queue_path = config.plan_queue_path
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(
        json.dumps(
            {"as_of": AS_OF.isoformat(), "venue_ids": [active_venue.id]}
        ),
        encoding="utf-8",
    )
    return config


def _get_venue(config: Config) -> Venue:
    return read_venues(config)[VENUE_ID]


def _update_fixture(
    workspace: Path, url: str, entry: dict
) -> None:
    path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(path.read_text("utf-8"))
    responses[url] = entry
    path.write_text(json.dumps(responses), encoding="utf-8")


def _update_render_fixture(workspace: Path, url: str, entry: dict) -> None:
    path = workspace / "fixtures" / "render" / "responses.json"
    renders = json.loads(path.read_text("utf-8"))
    renders[url] = entry
    path.write_text(json.dumps(renders), encoding="utf-8")


def test_robots_disallow_all_records_hash_and_robots_blocked_review(
    workspace: Path,
) -> None:
    config = _prepare(
        workspace,
        robots={
            "status": 200,
            "headers": {"content-type": "text/plain"},
            "body": "User-agent: *\nDisallow: /\n",
        },
    )

    assert crawl(config, offline=True, refresh=False, as_of=AS_OF) == 1
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.BLOCKED
    assert venue.evidence_status == EvidenceStatus.BLOCKED
    assert venue.blocked_reason == "robots"
    assert venue.last_error is None
    assert venue.attempts == 1
    assert venue.next_check_at == date(2026, 12, 22)
    assert "robots_blocked" in venue.review_reasons
    assert venue.content_hashes["robots"].startswith("sha256:")
    assert not (workspace / ".cache" / "http").exists()

    # When robots.txt later allows access, the next visit resumes automatically.
    _update_fixture(
        workspace,
        ROBOTS,
        {
            "status": 200,
            "headers": {"content-type": "text/plain"},
            "body": "User-agent: *\nAllow: /\n",
        },
    )
    _update_fixture(
        workspace,
        HOME,
        _html("<p>Every Tuesday night rump steak $25.</p>"),
    )
    assert (
        crawl(
            config,
            offline=True,
            refresh=False,
            as_of=date(2026, 12, 22),
        )
        == 1
    )
    resumed = _get_venue(config)
    assert resumed.crawl_result == CrawlResult.FOUND
    assert resumed.blocked_reason is None
    assert "robots_blocked" not in resumed.review_reasons
    assert resumed.attempts == 1
    assert resumed.content_hashes["robots"] != venue.content_hashes["robots"]


def test_robots_disallowed_high_priority_subpage_sets_partial_block(
    workspace: Path,
) -> None:
    config = _prepare(
        workspace,
        robots={
            "status": 200,
            "headers": {"content-type": "text/plain"},
            "body": "User-agent: *\nDisallow: /menu\n",
        },
        home=_html("<a href='/menu'>Dinner Menu</a>"),
        pages={f"{HOME}menu": _html("<p>Rump steak $35</p>")},
    )

    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.COMPLETE
    assert venue.evidence_status != EvidenceStatus.BLOCKED
    assert "partial_block" in venue.quality_flags
    assert venue.blocked_reason == "robots"
    assert venue.crawl_stats.html == 1


def test_http_401_is_blocked_with_reason_and_status(workspace: Path) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 401,
            "headers": {"content-type": "text/html"},
            "body": "<html><body>Unauthorised</body></html>",
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.BLOCKED
    assert venue.evidence_status == EvidenceStatus.BLOCKED
    assert venue.blocked_reason == "http_401"
    assert venue.http_status == 401
    assert venue.last_error is None


def test_http_403_uses_one_browser_fallback_and_can_recover(
    workspace: Path,
) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 403,
            "headers": {"content-type": "text/html"},
            "body": "<html><body>Forbidden</body></html>",
        },
        renders={
            HOME: {
                "status": 200,
                "html": (
                    "<html><body><p>Every Tuesday night rump steak $25."
                    "</p></body></html>"
                ),
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.FOUND
    assert venue.blocked_reason is None
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text("utf-8")
    )
    assert index["pages"][0]["source_kind"] == "browser"
    extract(config, as_of=AS_OF)
    assert _get_venue(config).evidence_status == EvidenceStatus.STEAK_NIGHT


def test_http_403_still_challenged_is_blocked_http_403(workspace: Path) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 403,
            "headers": {"content-type": "text/html"},
            "body": "<html><body>Forbidden</body></html>",
        },
        renders={
            HOME: {
                "status": 403,
                "html": "<html><body>Forbidden</body></html>",
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.BLOCKED
    assert venue.blocked_reason == "http_403"
    assert venue.http_status == 403


def test_waf_challenge_after_browser_fallback_is_waf_challenge(
    workspace: Path,
) -> None:
    waf = {
        "status": 403,
        "headers": {"content-type": "text/html", "cf-ray": "abc-SYD"},
        "body": (
            "<html><head><title>Just a moment...</title></head>"
            "<body>Checking your browser before accessing.</body></html>"
        ),
    }
    config = _prepare(
        workspace,
        home=waf,
        renders={
            HOME: {
                "status": 403,
                "html": waf["body"],
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.BLOCKED
    assert venue.evidence_status == EvidenceStatus.BLOCKED
    assert venue.blocked_reason == "waf_challenge"
    assert venue.http_status == 403


def test_waf_503_can_recover_with_one_browser_render(workspace: Path) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 503,
            "headers": {"content-type": "text/html"},
            "body": (
                "<html><head><title>Just a moment...</title></head>"
                "<body>Checking your browser.</body></html>"
            ),
        },
        renders={
            HOME: {
                "status": 200,
                "html": (
                    "<html><body><p>Every Wednesday night rump steak $25."
                    "</p></body></html>"
                ),
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.FOUND
    assert venue.blocked_reason is None


def test_captcha_interstitial_is_blocked_and_never_rendered_or_solved(
    workspace: Path,
) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 200,
            "headers": {"content-type": "text/html"},
            "body": (
                "<html><head><title>Captcha</title></head><body>"
                "<p>Please complete the CAPTCHA to verify you are human.</p>"
                "</body></html>"
            ),
        },
        renders={
            HOME: {
                "status": 200,
                "html": "<html><body>Every Tuesday night rump steak $25</body></html>",
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.BLOCKED
    assert venue.evidence_status == EvidenceStatus.BLOCKED
    assert venue.blocked_reason == "captcha"
    assert venue.http_status == 200
    assert not config.render_cache_dir.exists()


def test_429_honours_retry_after_raises_delay_and_persists_to_error(
    workspace: Path,
) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 429,
            "headers": {"retry-after": "172800"},
            "body": "Too many requests",
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    first = _get_venue(config)
    assert first.blocked_reason == "rate_limited"
    assert first.http_status == 429
    assert first.evidence_status == EvidenceStatus.UNKNOWN
    assert first.crawl_result == CrawlResult.ERROR
    assert first.next_check_at == date(2026, 12, 23)
    assert first.attempts == 1

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 23))
    second = _get_venue(config)
    assert second.evidence_status == EvidenceStatus.UNKNOWN
    assert second.attempts == 2

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 25))
    third = _get_venue(config)
    assert third.evidence_status == EvidenceStatus.ERROR
    assert third.blocked_reason == "rate_limited"
    assert third.attempts == 3


def test_domain_delay_raise_after_rate_limit_is_per_domain() -> None:
    clock = [0.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        clock[0] += seconds

    limiter = DomainDelay(1.0, clock=lambda: clock[0], sleep=sleep)
    limiter.raise_delay("https://a.example/", 2.0)
    limiter.wait("https://a.example/")
    assert limiter.wait("https://a.example/menu") == pytest.approx(2.0)
    # Another domain keeps the original minimum delay.
    limiter.wait("https://b.example/")
    clock[0] += 1.0
    assert limiter.wait("https://b.example/menu") == 0.0
    assert slept[0] == pytest.approx(2.0)


def test_derive_preserves_retry_after_date_for_rate_limited(
    workspace: Path,
) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 429,
            "headers": {"retry-after": "172800"},
            "body": "Too many requests",
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    assert _get_venue(config).next_check_at == date(2026, 12, 23)

    derive(config, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.next_check_at == date(2026, 12, 23)
    assert venue.blocked_reason == "rate_limited"


def test_partial_block_without_prior_evidence_stays_unknown(
    workspace: Path,
) -> None:
    menu_url = f"{HOME}menu"
    config = _prepare(
        workspace,
        home=_html("<a href='/menu'>Dinner Menu</a>"),
        pages={
            menu_url: {
                "status": 403,
                "headers": {"content-type": "text/html"},
                "body": "Forbidden",
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    extract(config, as_of=AS_OF)
    venue = _get_venue(config)
    assert "partial_block" in venue.quality_flags
    assert venue.evidence_status == EvidenceStatus.UNKNOWN
    assert venue.evidence_status != EvidenceStatus.NO_STEAK

    derive(config, as_of=AS_OF)
    derived = _get_venue(config)
    assert derived.check_tier != "T5"
    assert derived.publication_state != PublicationState.PUBLISHED


def test_subpage_403_uses_one_browser_fallback(workspace: Path) -> None:
    menu_url = f"{HOME}menu"
    config = _prepare(
        workspace,
        home=_html("<a href='/menu'>Dinner Menu</a>"),
        pages={
            menu_url: {
                "status": 403,
                "headers": {"content-type": "text/html"},
                "body": "Forbidden",
            }
        },
        renders={
            menu_url: {
                "status": 200,
                "html": (
                    "<html><body><p>Every Tuesday night rump steak $25."
                    "</p></body></html>"
                ),
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.FOUND
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text("utf-8")
    )
    by_url = {page["url"]: page for page in index["pages"]}
    assert by_url[menu_url]["source_kind"] == "browser"
    extract(config, as_of=AS_OF)
    assert _get_venue(config).evidence_status == EvidenceStatus.STEAK_NIGHT


def test_recaptcha_widget_on_normal_page_is_not_a_captcha_interstitial(
    workspace: Path,
) -> None:
    body = (
        "<form><div class='g-recaptcha' data-sitekey='x'></div></form>"
        "<p>" + ("Welcome to our pub. " * 100) + "</p>"
    )
    config = _prepare(workspace, home=_html(body))
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.COMPLETE
    assert venue.blocked_reason is None


def test_second_truncation_queues_crawl_truncated_review_reason(
    workspace: Path,
) -> None:
    links = "".join(
        f"<a href='/offers/page-{index}'>Offers Page {index}</a>"
        for index in range(1, 21)
    )
    pages = {
        f"{HOME}offers/page-{index}": _html(f"<p>Offers {index}</p>")
        for index in range(1, 21)
    }
    config = _prepare(workspace, home=_html(links), pages=pages)
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    first = _get_venue(config)
    assert first.crawl_result == CrawlResult.TRUNCATED
    assert "crawl_truncated" not in first.review_reasons

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 22))
    second = _get_venue(config)
    assert second.crawl_result == CrawlResult.TRUNCATED
    assert second.attempts == 2
    assert "crawl_truncated" in second.review_reasons


def test_stale_in_review_venue_stays_in_review(workspace: Path) -> None:
    venue = _venue(
        evidence_status=EvidenceStatus.STEAK_NIGHT,
        publication_state=PublicationState.IN_REVIEW,
        check_tier="T3",
        last_checked_at=AS_OF,
        last_verified_at=AS_OF,
        specials=[_special(AS_OF)],
    )
    config = _prepare(workspace, venue=venue)
    derive(config, as_of=date(2027, 1, 20))
    stored = _get_venue(config)
    assert stored.publication_state == PublicationState.IN_REVIEW
    assert "stale_evidence" in stored.review_reasons


def test_dns_failure_tries_www_and_scheme_variants_once(workspace: Path) -> None:
    variant = "https://taylorslakeshotel.com.au/"
    config = _prepare(
        workspace,
        home={"error": "dns"},
        pages={variant: _html("<p>Every Tuesday night rump steak $25.</p>")},
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.FOUND
    assert venue.last_error is None
    assert venue.attempts == 1


def test_dns_failure_without_variant_fixtures_records_venue_error(
    workspace: Path,
) -> None:
    config = _prepare(workspace, home={"error": "dns"})
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.ERROR
    assert venue.evidence_status == EvidenceStatus.ERROR
    assert "dns" in (venue.last_error or "").lower()


def test_dns_failure_persisting_three_attempts_queues_site_unreachable(
    workspace: Path,
) -> None:
    dns_error = {"error": "dns"}
    variant_www = "https://taylorslakeshotel.com.au/"
    variant_http_www = "http://www.taylorslakeshotel.com.au/"
    variant_http = "http://taylorslakeshotel.com.au/"
    config = _prepare(
        workspace,
        home=dns_error,
        pages={
            variant_www: dns_error,
            variant_http_www: dns_error,
            variant_http: dns_error,
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    first = _get_venue(config)
    assert first.crawl_result == CrawlResult.ERROR
    assert first.evidence_status == EvidenceStatus.ERROR
    assert "dns" in (first.last_error or "").lower()
    assert first.attempts == 1
    assert "site_unreachable" not in first.review_reasons

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 22))
    second = _get_venue(config)
    assert second.attempts == 2
    assert "site_unreachable" not in second.review_reasons

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 29))
    third = _get_venue(config)
    assert third.attempts == 3
    assert "site_unreachable" in third.review_reasons


def test_tls_error_retries_in_browser_with_relaxed_certificates_only(
    workspace: Path,
) -> None:
    config = _prepare(
        workspace,
        home={"error": "tls"},
        renders={
            HOME: {
                "status": 200,
                "html": (
                    "<html><body><p>Every Thursday night porterhouse $29."
                    "</p></body></html>"
                ),
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.FOUND
    assert "tls_error" in venue.quality_flags
    assert venue.last_error is None
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text("utf-8")
    )
    assert index["pages"][0]["source_kind"] == "browser"
    assert index["pages"][0]["relaxed_tls"] is True
    extract(config, as_of=AS_OF)
    extracted = _get_venue(config)
    assert extracted.evidence_status == EvidenceStatus.STEAK_NIGHT
    assert [special.days for special in extracted.specials] == [["thu"]]
    # Relaxed TLS captures are not served from the ordinary render cache key.
    from steakscout.render import read_render_cache

    assert read_render_cache(config, HOME) is None


def test_static_timeout_retries_once_with_doubled_timeout(
    workspace: Path,
) -> None:
    calls: list[float | None] = []

    class TimeoutTransport:
        is_live = True

        def get(self, url: str, headers=None, timeout=None):
            calls.append(timeout)
            raise TimeoutError(f"timed out: {url}")

    config = Config(
        root=workspace,
        http_timeout_seconds=10.0,
        http_timeout_retry_seconds=20.0,
    )
    with pytest.raises(TimeoutError):
        _fetch_page(
            config,
            TimeoutTransport(),
            "https://example.com/",
            refresh=True,
            as_of=AS_OF,
        )
    assert calls == [10.0, 20.0]

    config = _prepare(workspace, home={"error": "timeout"})
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.ERROR
    assert "timeout" in (venue.last_error or "").lower()


def test_http_5xx_is_error_and_records_status(workspace: Path) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 500,
            "headers": {"content-type": "text/html"},
            "body": "server error",
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.ERROR
    assert venue.evidence_status == EvidenceStatus.ERROR
    assert venue.http_status == 500
    assert venue.last_error == "http_500"
    assert venue.attempts == 1


def test_soft_404_homepage_is_error_but_subpage_does_not_override(
    workspace: Path,
) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 200,
            "headers": {"content-type": "text/html"},
            "body": "<html><head><title>Page Not Found</title></head><body>Sorry</body></html>",
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.ERROR
    assert venue.last_error == "soft_404"


def test_malformed_html_falls_back_to_browser_then_error(
    workspace: Path,
) -> None:
    malformed = {
        "status": 200,
        "headers": {"content-type": "text/html"},
        "body": "\x00\x01\x02not html",
    }
    config = _prepare(
        workspace,
        home=malformed,
        renders={
            HOME: {
                "status": 200,
                "html": (
                    "<html><body><p>Every Tuesday night rump steak $25."
                    "</p></body></html>"
                ),
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.FOUND
    assert venue.last_error is None
    extract(config, as_of=AS_OF)
    assert _get_venue(config).evidence_status == EvidenceStatus.STEAK_NIGHT

    # Without a render, malformed HTML is an error rather than a crash.
    import shutil

    shutil.rmtree(config.render_cache_dir, ignore_errors=True)
    config2 = _prepare(
        workspace,
        home=malformed,
        renders={},
    )
    crawl(config2, offline=True, refresh=False, as_of=AS_OF)
    failed = _get_venue(config2)
    assert failed.crawl_result == CrawlResult.ERROR
    assert failed.last_error == "malformed_html"


def test_failed_high_priority_subpage_marks_partial_block_not_error(
    workspace: Path,
) -> None:
    menu_url = f"{HOME}menu"
    config = _prepare(
        workspace,
        home=_html("<a href='/menu'>Dinner Menu</a>"),
        pages={
            menu_url: {
                "status": 403,
                "headers": {"content-type": "text/html"},
                "body": "Forbidden",
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=AS_OF)
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.COMPLETE
    assert venue.evidence_status == EvidenceStatus.UNKNOWN
    assert "partial_block" in venue.quality_flags
    assert venue.blocked_reason == "http_403"
    assert venue.http_status == 403


def test_failed_subpage_preserves_live_evidence_and_ages_under_staleness(
    workspace: Path,
) -> None:
    menu_url = f"{HOME}menu"
    published = _venue(
        evidence_status=EvidenceStatus.STEAK_NIGHT,
        publication_state=PublicationState.PUBLISHED,
        check_tier="T3",
        last_checked_at=AS_OF,
        last_verified_at=AS_OF,
        specials=[_special(AS_OF)],
        content_hashes={"homepage": "sha256:old"},
    )
    config = _prepare(
        workspace,
        venue=published,
        home=_html("<a href='/menu'>Dinner Menu</a>"),
        pages={
            menu_url: {
                "status": 403,
                "headers": {"content-type": "text/html"},
                "body": "Forbidden",
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 22))
    after_crawl = _get_venue(config)
    assert after_crawl.crawl_result == CrawlResult.COMPLETE
    assert after_crawl.evidence_status == EvidenceStatus.STEAK_NIGHT
    assert after_crawl.specials
    assert after_crawl.last_verified_at == AS_OF
    assert "partial_block" in after_crawl.quality_flags

    extract(config, as_of=date(2026, 12, 22))
    after_extract = _get_venue(config)
    assert after_extract.evidence_status == EvidenceStatus.STEAK_NIGHT
    assert after_extract.specials
    assert after_extract.last_verified_at == AS_OF

    derive(config, as_of=date(2026, 12, 22))
    still_live = _get_venue(config)
    assert still_live.publication_state == PublicationState.PUBLISHED
    assert "stale_evidence" not in still_live.review_reasons

    derive(config, as_of=date(2027, 1, 20))
    stale = _get_venue(config)
    assert stale.publication_state == PublicationState.UNPUBLISHED
    assert "stale_evidence" in stale.review_reasons


def test_blocked_recheck_never_unpublishes_live_venue_until_stale(
    workspace: Path,
) -> None:
    published = _venue(
        evidence_status=EvidenceStatus.STEAK_NIGHT,
        publication_state=PublicationState.PUBLISHED,
        check_tier="T3",
        last_checked_at=AS_OF,
        last_verified_at=AS_OF,
        specials=[_special(AS_OF)],
    )
    config = _prepare(
        workspace,
        venue=published,
        home={
            "status": 500,
            "headers": {"content-type": "text/html"},
            "body": "server error",
        },
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 22))
    checked = _get_venue(config)
    assert checked.crawl_result == CrawlResult.ERROR
    assert checked.evidence_status == EvidenceStatus.STEAK_NIGHT
    assert checked.last_verified_at == AS_OF

    derive(config, as_of=date(2026, 12, 22))
    assert _get_venue(config).publication_state == PublicationState.PUBLISHED

    derive(config, as_of=date(2027, 1, 22))
    stale = _get_venue(config)
    assert stale.publication_state == PublicationState.UNPUBLISHED
    assert "stale_evidence" in stale.review_reasons


def test_backoff_sequence_one_seven_thirty_then_park(workspace: Path) -> None:
    config = _prepare(
        workspace,
        home={
            "status": 500,
            "headers": {"content-type": "text/html"},
            "body": "server error",
        },
    )
    dates = [
        date(2026, 12, 21),
        date(2026, 12, 22),
        date(2026, 12, 29),
        date(2027, 1, 28),
        date(2027, 7, 27),
    ]
    expected = [
        date(2026, 12, 22),
        date(2026, 12, 29),
        date(2027, 1, 28),
        date(2027, 7, 27),
        date(2028, 1, 23),
    ]
    for run_date, expected_next in zip(dates, expected, strict=True):
        crawl(config, offline=True, refresh=False, as_of=run_date)
        venue = _get_venue(config)
        assert venue.next_check_at == expected_next
        assert venue.attempts == dates.index(run_date) + 1
    assert _get_venue(config).attempts == 5


def test_change_signal_robots_hash_wakes_parked_venue(workspace: Path) -> None:
    disallow_body = "User-agent: *\nDisallow: /\n"
    parked = _venue(
        crawl_result=CrawlResult.BLOCKED,
        evidence_status=EvidenceStatus.BLOCKED,
        blocked_reason="robots",
        attempts=4,
        last_checked_at=AS_OF,
        next_check_at=date(2027, 6, 19),
        check_tier="T1",
        content_hashes={
            "robots": "sha256:"
            + hashlib.sha256(disallow_body.encode("utf-8")).hexdigest()
        },
    )
    allow_body = "User-agent: *\nAllow: /\n"
    config = _prepare(
        workspace,
        venue=parked,
        robots={
            "status": 200,
            "headers": {"content-type": "text/plain"},
            "body": allow_body,
        },
        home=_html("<p>Every Tuesday night rump steak $25.</p>"),
    )
    # Queue is intentionally empty: the parked Venue must wake on its own.
    config.plan_queue_path.write_text(
        json.dumps({"as_of": "2026-12-22", "venue_ids": []}),
        encoding="utf-8",
    )

    assert (
        crawl(
            config,
            offline=True,
            refresh=False,
            as_of=date(2026, 12, 22),
        )
        == 1
    )
    venue = _get_venue(config)
    assert venue.last_checked_at == date(2026, 12, 22)
    assert venue.crawl_result == CrawlResult.FOUND
    assert venue.blocked_reason is None
    assert venue.content_hashes["robots"] != parked.content_hashes["robots"]


@pytest.mark.parametrize("signal", ["sitemap", "menu_hash"])
def test_content_hash_change_signals_wake_parked_venue(
    workspace: Path, signal: str
) -> None:
    menu_url = f"{HOME}menu"
    old_body = "<html><body>Old menu</body></html>"
    parked = _venue(
        crawl_result=CrawlResult.COMPLETE,
        evidence_status=EvidenceStatus.NO_STEAK,
        check_tier="T5",
        last_checked_at=AS_OF,
        next_check_at=date(2027, 6, 19),
        content_hashes={
            "homepage": "sha256:home",
            "sitemap" if signal == "sitemap" else menu_url: (
                "sha256:"
                + hashlib.sha256(
                    (
                        "<html><body>Old sitemap</body></html>"
                        if signal == "sitemap"
                        else old_body
                    ).encode("utf-8")
                ).hexdigest()
            ),
        },
    )
    pages = {
        menu_url: _html("<p>Every Tuesday night rump steak $25.</p>"),
    }
    if signal == "sitemap":
        pages[f"{HOME}sitemap.xml"] = _html(
            "<urlset><url><loc>https://www.taylorslakeshotel.com.au/menu</loc></url></urlset>"
        )
    config = _prepare(
        workspace,
        venue=parked,
        home=_html("<p>Home</p>"),
        pages=pages,
    )
    config.plan_queue_path.write_text(
        json.dumps({"as_of": "2026-12-22", "venue_ids": []}),
        encoding="utf-8",
    )

    assert (
        crawl(
            config,
            offline=True,
            refresh=False,
            as_of=date(2026, 12, 22),
        )
        == 1
    )
    venue = _get_venue(config)
    assert venue.last_checked_at == date(2026, 12, 22)
    assert venue.next_check_at != parked.next_check_at


def test_website_url_or_domain_change_wakes_parked_venue_via_discover(
    workspace: Path, run_cli
) -> None:
    assert (
        run_cli(
            "discover",
            "--offline",
            "--bbox",
            TRIAL_BBOX,
            "--as-of",
            AS_OF.isoformat(),
        ).returncode
        == 0
    )
    config = Config.for_workspace(workspace)
    venues = read_venues(config)
    venue = next(iter(venues.values()))
    parked = venue.model_copy(
        update={
            "evidence_status": EvidenceStatus.NO_STEAK,
            "check_tier": "T5",
            "crawl_result": CrawlResult.COMPLETE,
            "last_checked_at": AS_OF,
            "next_check_at": date(2027, 6, 19),
        }
    )
    write_venues(config, [parked])

    row_path = workspace / "fixtures" / "overture.jsonl"
    row = json.loads(row_path.read_text("utf-8").splitlines()[0])
    row["websites"] = ["https://new-domain.example/"]
    row_path.write_text(json.dumps(row) + "\n", encoding="utf-8")

    result = run_cli(
        "discover",
        "--offline",
        "--bbox",
        TRIAL_BBOX,
        "--as-of",
        "2026-12-22",
        "--refresh-overture",
    )
    assert result.returncode == 0, result.stderr
    updated = read_venues(Config.for_workspace(workspace))[venue.id]
    assert updated.website == "https://new-domain.example/"
    assert updated.next_check_at == date(2026, 12, 22)

    plan = run_cli("plan", "--offline", "--as-of", "2026-12-22")
    assert plan.returncode == 0, plan.stderr
    queued = json.loads(
        (workspace / ".cache" / "plan.json").read_text("utf-8")
    )["venue_ids"]
    assert venue.id in queued
