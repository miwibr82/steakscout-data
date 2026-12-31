from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import date
from pathlib import Path

from steakscout.config import Config
from steakscout.crawl import _extract_links, crawl, link_priority
from steakscout.derive import derive
from steakscout.extract import extract
from steakscout.models import AppCategory, CrawlResult, EvidenceStatus, Venue
from steakscout.state import read_venues, write_venues

HOME = "https://www.taylorslakeshotel.com.au/"


def _venue(
    venue_id: str = "01J8Z6Q2M3N4P5R6S7T8V9W0A1",
    website: str = HOME,
) -> Venue:
    return Venue(
        id=venue_id,
        overture_id=f"ov-{venue_id}",
        fingerprint="taylors-lakes-hotel|taylors-lakes|3038",
        name="Taylors Lakes Hotel",
        category=AppCategory.PUB,
        lat=-37.7017638,
        lon=144.7986194,
        suburb="Taylors Lakes",
        postcode="3038",
        state="VIC",
        website=website,
        first_seen_at=date(2026, 12, 21),
    )


def _prepare(
    workspace: Path,
    home_html: str,
    pages: Mapping[str, object],
    *,
    config_kwargs: dict | None = None,
) -> Config:
    http_dir = workspace / "fixtures" / "http"
    http_dir.mkdir(parents=True, exist_ok=True)
    (http_dir / "home.html").write_text(home_html, encoding="utf-8")
    responses: dict[str, object] = {
        "https://www.taylorslakeshotel.com.au/robots.txt": {
            "status": 200,
            "headers": {"content-type": "text/plain"},
            "body": "User-agent: *\nAllow: /\n",
        },
        HOME: {
            "status": 200,
            "headers": {"content-type": "text/html; charset=utf-8"},
            "body_file": "home.html",
        },
    }
    for url, body in pages.items():
        if isinstance(body, dict):
            responses[url] = body
        else:
            responses[url] = {
                "status": 200,
                "headers": {"content-type": "text/html; charset=utf-8"},
                "body": str(body),
            }
    (http_dir / "responses.json").write_text(
        json.dumps(responses), encoding="utf-8"
    )
    config = Config(
        root=workspace,
        min_domain_delay_seconds=0.0,
        **(config_kwargs or {}),
    )
    write_venues(config, [_venue()])
    queue_path = config.plan_queue_path
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(
        json.dumps({"as_of": "2026-12-21", "venue_ids": [_venue().id]}),
        encoding="utf-8",
    )
    return config


def _html(links: str, body: str = "") -> str:
    return f"<html><head><title>Home</title></head><body>{body}{links}</body></html>"


def _get_venue(config: Config) -> Venue:
    return next(iter(read_venues(config).values()))


def test_link_scoring_to_priorities_and_never_links() -> None:
    assert link_priority("https://example.com/", "Home") == "P0"
    assert link_priority("https://example.com/opening-hours", "Opening Hours") == "P0"
    assert link_priority("https://example.com/contact", "Contact & Hours") == "P0"
    assert link_priority("https://example.com/specials", "Weekly Specials") == "P1"
    assert link_priority("https://example.com/tuesday-specials", "Tuesday") == "P1"
    assert link_priority("https://example.com/steak-night", "Steak Night") == "P1"
    assert link_priority("https://example.com/menu", "Menu") == "P2"
    assert link_priority("https://example.com/food", "Food") == "P2"
    assert link_priority("https://example.com/sports-bar", "Sports Bar") == "P2"
    assert link_priority("https://example.com/about", "About Us") == "P3"
    assert link_priority("https://example.com/gallery", "Gallery") == "P3"

    for url, anchor in (
        ("https://example.com/privacy-policy", "Privacy"),
        ("https://example.com/terms", "Terms"),
        ("https://example.com/login", "Login"),
        ("https://example.com/cart", "Cart"),
        ("https://example.com/order", "Order"),
        ("https://example.com/careers", "Careers"),
        ("https://example.com/locations/richmond", "Richmond"),
        ("https://example.com/contact", "Contact"),
        ("https://example.com/book", "Book a table"),
    ):
        assert link_priority(url, anchor) is None, (url, anchor)
    assert link_priority(
        "https://example.com/menu.pdf", "Menu"
    ) == "P2"
    assert link_priority(
        "https://example.com/brochure.pdf", "Brochure"
    ) is None
    assert link_priority(
        "https://example.com/menu.pdf",
        "Download",
        page_url="https://example.com/menu",
    ) == "P2"

    html = (
        "<a href='/about'>About</a>"
        "<a href='/opening-hours'>Opening Hours</a>"
        "<a href='/specials'>Specials</a>"
        "<a href='/menu'>Menu</a>"
        "<a href='/privacy'>Privacy</a>"
        "<a href='/locations/richmond'>Other location</a>"
        "<a href='/brochure.pdf'>Brochure</a>"
        "<a href='/menu.pdf'>Dinner Menu</a>"
    )
    links = _extract_links(html, "https://example.com/")
    by_url = {url: score for url, _anchor, score in links}
    assert "https://example.com/privacy" not in by_url
    assert "https://example.com/locations/richmond" not in by_url
    assert "https://example.com/brochure.pdf" not in by_url
    assert "https://example.com/menu.pdf" in by_url
    assert by_url["https://example.com/opening-hours"] > by_url["https://example.com/specials"]
    assert by_url["https://example.com/specials"] > by_url["https://example.com/menu"]
    assert by_url["https://example.com/menu"] > by_url["https://example.com/about"]


def test_steak_night_stops_after_capturing_hours_page(workspace: Path) -> None:
    home = _html(
        "<a href='/about'>About Us</a>"
        "<a href='/menu'>Menu</a>"
        "<a href='/opening-hours'>Opening Hours</a>"
        "<a href='/specials'>Steak Night Specials</a>"
        "<a href='/gallery'>Gallery</a>"
    )
    pages = {
        "https://www.taylorslakeshotel.com.au/opening-hours": "<html><body><h1>Opening Hours</h1></body></html>",
        "https://www.taylorslakeshotel.com.au/specials": (
            "<html><body><h1>Specials</h1><p>Every Tuesday night, "
            "enjoy a 250g rump steak with chips for $25.</p></body></html>"
        ),
        "https://www.taylorslakeshotel.com.au/about": "<html><body>About</body></html>",
        "https://www.taylorslakeshotel.com.au/menu": "<html><body>Menu</body></html>",
        "https://www.taylorslakeshotel.com.au/gallery": "<html><body>Gallery</body></html>",
    }
    config = _prepare(workspace, home, pages)

    assert crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21)) == 1
    venue = _get_venue(config)
    assert venue.crawl_result is not None
    assert venue.crawl_result.value == "found"
    assert venue.crawl_stats.html == 3
    assert venue.caps_hit == []
    assert venue.pending_links == []
    assert "crawl_truncated" not in venue.quality_flags
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    assert [page["url"] for page in index["pages"]] == [
        HOME,
        "https://www.taylorslakeshotel.com.au/opening-hours",
        "https://www.taylorslakeshotel.com.au/specials",
    ]


def test_steak_night_discovers_hours_link_on_specials_page(workspace: Path) -> None:
    home = _html(
        "<a href='/about'>About Us</a>"
        "<a href='/specials'>Specials</a>"
    )
    pages = {
        "https://www.taylorslakeshotel.com.au/specials": (
            "<html><body><p>Every Tuesday night rump steak $25.</p>"
            "<a href='/hours'>Opening Hours</a></body></html>"
        ),
        "https://www.taylorslakeshotel.com.au/hours": "<html><body><h1>Hours</h1></body></html>",
        "https://www.taylorslakeshotel.com.au/about": "<html><body>About</body></html>",
    }
    config = _prepare(workspace, home, pages)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    assert [page["url"] for page in index["pages"]] == [
        HOME,
        "https://www.taylorslakeshotel.com.au/specials",
        "https://www.taylorslakeshotel.com.au/hours",
    ]
    assert venue.crawl_result is not None and venue.crawl_result.value == "found"


def test_steak_general_keeps_scanning_for_special(workspace: Path) -> None:
    home = _html(
        "<a href='/about'>About Us</a>"
        "<a href='/menu'>Menu</a>"
    )
    pages = {
        "https://www.taylorslakeshotel.com.au/menu": (
            "<html><head><title>Menu</title></head><body>"
            "<p>Rump steak $36</p>"
            "<a href='/steak-night'>Steak Night</a></body></html>"
        ),
        "https://www.taylorslakeshotel.com.au/steak-night": (
            "<html><body><p>Every Wednesday night scotch fillet $28.</p></body></html>"
        ),
        "https://www.taylorslakeshotel.com.au/about": "<html><body>About</body></html>",
    }
    config = _prepare(workspace, home, pages)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    assert [page["url"] for page in index["pages"]] == [
        HOME,
        "https://www.taylorslakeshotel.com.au/menu",
        "https://www.taylorslakeshotel.com.au/steak-night",
    ]
    assert venue.crawl_result is not None and venue.crawl_result.value == "found"


def test_pdf_cap_truncates_and_resume_raises_cap(workspace: Path) -> None:
    links = "".join(
        f"<a href='/menu-{index}.pdf'>Menu {index}</a>" for index in range(1, 12)
    )
    pages = {
        f"https://www.taylorslakeshotel.com.au/menu-{index}.pdf": {
            "status": 200,
            "headers": {"content-type": "application/pdf"},
            "body": "%PDF-1.4 text-only menu",
        }
        for index in range(1, 12)
    }
    config = _prepare(workspace, _html(links), pages)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    first = _get_venue(config)
    assert first.crawl_result is not None and first.crawl_result.value == "truncated"
    assert first.caps_hit == ["pdfs"]
    assert first.crawl_stats.pdfs == 5
    assert len(first.pending_links) == 6
    assert {link.kind for link in first.pending_links} == {"pdf"}
    assert "crawl_truncated" in first.quality_flags
    first_urls = {link.url for link in first.pending_links}

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 22))
    second = _get_venue(config)
    assert second.crawl_result is not None and second.crawl_result.value == "complete"
    # Resume fetches pending PDFs first, and the 1.5x cap (8) covers all six;
    # the base cap of five would have truncated again.
    assert second.crawl_stats.pdfs == 6
    assert second.pending_links == []
    assert second.attempts == 1
    assert len(second.pdf_menu_urls) == 11
    index = json.loads(
        (config.crawl_cache_dir / f"{second.id}.json").read_text(encoding="utf-8")
    )
    assert {asset["url"] for asset in index["assets"]} == first_urls


def test_image_cap_truncates(workspace: Path) -> None:
    links = "".join(
        f"<a href='/menu-photo-{index}.jpg'>Menu Photo {index}</a>"
        for index in range(1, 11)
    )
    pages = {
        f"https://www.taylorslakeshotel.com.au/menu-photo-{index}.jpg": {
            "status": 200,
            "headers": {"content-type": "image/jpeg"},
            "body": f"image-{index}",
        }
        for index in range(1, 11)
    }
    config = _prepare(workspace, _html(links), pages)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result is not None and venue.crawl_result.value == "truncated"
    assert venue.caps_hit == ["images"]
    assert venue.crawl_stats.images == 8
    assert len(venue.pending_links) == 2
    assert {link.kind for link in venue.pending_links} == {"image"}


def test_oversize_homepage_truncates_then_resumes_with_raised_cap(
    workspace: Path,
) -> None:
    home = _html("", "<p>" + ("x" * 120) + "</p>")
    size = len(home.encode("utf-8"))
    config = _prepare(
        workspace,
        home,
        {},
        config_kwargs={"max_html_bytes": size - 1},
    )

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    first = _get_venue(config)
    assert first.crawl_result is not None and first.crawl_result.value == "truncated"
    assert first.caps_hit == ["html_bytes"]
    assert first.crawl_stats.html == 0
    assert first.evidence_status.value == "unknown"
    assert [link.url for link in first.pending_links] == [HOME]

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 22))
    second = _get_venue(config)
    assert second.crawl_result is not None and second.crawl_result.value == "complete"
    assert second.crawl_stats.html == 1
    assert second.pending_links == []


def test_per_run_byte_cap_truncates_and_records_pending(workspace: Path) -> None:
    home = _html(
        "<a href='/menu'>Menu</a><a href='/about'>About</a>"
    )
    pages = {
        "https://www.taylorslakeshotel.com.au/menu": "<html><body><h1>Menu</h1>" + ("m" * 100) + "</body></html>",
        "https://www.taylorslakeshotel.com.au/about": "<html><body>About</body></html>",
    }
    home_size = len(home.encode("utf-8"))
    menu_size = len(pages["https://www.taylorslakeshotel.com.au/menu"].encode("utf-8"))
    config = _prepare(workspace, home, pages)
    max_bytes = home_size + menu_size - 1

    crawl(
        config,
        offline=True,
        refresh=False,
        as_of=date(2026, 12, 21),
        max_bytes=max_bytes,
    )
    venue = _get_venue(config)
    assert venue.crawl_result is not None and venue.crawl_result.value == "truncated"
    assert venue.caps_hit == ["bytes"]
    assert venue.crawl_stats.html == 1
    assert venue.pending_links
    assert venue.pending_links[0].url in {
        "https://www.taylorslakeshotel.com.au/menu",
        "https://www.taylorslakeshotel.com.au/about",
    }
    run_record = json.loads(
        (workspace / "state" / "runs" / "2026-12-21.json").read_text(encoding="utf-8")
    )
    assert run_record["budget"]["max_bytes"] == max_bytes
    assert run_record["budget"]["bytes"] == home_size
    assert run_record["cap_hits"] == {"bytes": 1}
    assert run_record["truncated_unknown"] == 1


def test_link_health_marks_404_and_drops_after_two_failures(
    workspace: Path,
) -> None:
    home = _html("<a href='/menu'>Menu</a>")
    log = []  # type: list[date]
    pages = {
        "https://www.taylorslakeshotel.com.au/menu": (
            "<html><head><title>Menu</title></head><body>"
            "<p>Rump steak $36</p></body></html>"
        )
    }
    config = _prepare(workspace, home, pages)
    menu_url = "https://www.taylorslakeshotel.com.au/menu"

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert [link.url for link in venue.menu_urls] == [menu_url]
    assert venue.menu_urls[0].http_status == 200
    assert venue.link_failures == {}

    responses_path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    responses[menu_url] = {
        "status": 404,
        "headers": {"content-type": "text/html"},
        "body": "<html><body>Not found</body></html>",
    }
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    crawl(config, offline=True, refresh=True, as_of=date(2026, 12, 22))
    first_failure = _get_venue(config)
    assert first_failure.crawl_result is not None
    assert first_failure.crawl_result.value != "error"
    assert [link.url for link in first_failure.menu_urls] == [menu_url]
    assert first_failure.menu_urls[0].http_status == 404
    assert first_failure.link_failures == {menu_url: 1}

    crawl(config, offline=True, refresh=True, as_of=date(2026, 12, 23))
    second_failure = _get_venue(config)
    assert second_failure.menu_urls == []
    assert second_failure.link_failures[menu_url] >= 2
    assert second_failure.id == _venue().id
    assert second_failure.publication_state.value != "excluded"

def test_link_scoring_uses_page_context_and_skips_icons() -> None:
    assert (
        link_priority(
            "https://example.com/contact", "Contact & Opening Hours"
        )
        == "P0"
    )
    assert link_priority("https://example.com/contact", "Contact Us") is None
    assert link_priority(
        "https://example.com/contact", "Contact Us", nearby="Opening hours"
    ) == "P0"

    html = (
        "<img src='/images/icon-menu.png' width='64' height='64' alt='Menu'>"
        "<img src='/images/menu-hero.jpg' width='800' height='400' alt='Hero'>"
        "<img src='/images/steak-special.jpg' width='800' height='600' "
        "alt='Steak Special'>"
        "<img src='/files/food.pdf' width='400' height='400' alt='Food Menu'>"
    )
    links = _extract_links(html, "https://example.com/")
    urls = [url for url, _anchor, _score in links]
    assert "https://example.com/images/icon-menu.png" not in urls
    assert "https://example.com/images/menu-hero.jpg" not in urls
    assert "https://example.com/images/steak-special.jpg" in urls
    assert "https://example.com/files/food.pdf" in urls


def test_frontier_exhausts_p0_p1_p2_before_p3(workspace: Path) -> None:
    home = _html(
        "<a href='/about'>About Us</a>"
        "<a href='/menu'>Menu</a>"
        "<a href='/opening-hours'>Opening Hours</a>"
        "<a href='/specials'>Weekly Specials</a>"
    )
    pages = {
        "https://www.taylorslakeshotel.com.au/about": "<html><body>About</body></html>",
        "https://www.taylorslakeshotel.com.au/menu": "<html><body>Menu</body></html>",
        "https://www.taylorslakeshotel.com.au/opening-hours": "<html><body>Hours</body></html>",
        "https://www.taylorslakeshotel.com.au/specials": "<html><body>Offers</body></html>",
    }
    config = _prepare(workspace, home, pages)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    assert [page["url"] for page in index["pages"]] == [
        HOME,
        "https://www.taylorslakeshotel.com.au/opening-hours",
        "https://www.taylorslakeshotel.com.au/specials",
        "https://www.taylorslakeshotel.com.au/menu",
        "https://www.taylorslakeshotel.com.au/about",
    ]
    assert venue.crawl_result is not None and venue.crawl_result.value == "complete"


def test_ocr_page_cap_truncates_and_records_stats(workspace: Path) -> None:
    links = "".join(
        f"<a href='/menu-{index}.pdf'>Menu {index}</a>" for index in range(1, 6)
    )
    scanned_pdf = "%PDF-1.4\n/Type /Page\n/Type /Page\n"
    pages = {
        f"https://www.taylorslakeshotel.com.au/menu-{index}.pdf": {
            "status": 200,
            "headers": {"content-type": "application/pdf"},
            "body": scanned_pdf,
        }
        for index in range(1, 6)
    }
    config = _prepare(workspace, _html(links), pages)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result is not None and venue.crawl_result.value == "truncated"
    assert venue.caps_hit == ["ocr_pages"]
    assert venue.crawl_stats.pdfs == 5
    assert venue.crawl_stats.ocr_pages == 8
    assert [link.kind for link in venue.pending_links] == ["pdf"]


def test_render_time_cap_truncates(workspace: Path) -> None:
    home = _html("<a href='/menu'>Menu</a>")
    pages = {
        "https://www.taylorslakeshotel.com.au/menu": "<html><body>Menu</body></html>"
    }
    config = _prepare(
        workspace, home, pages, config_kwargs={"max_render_ms": 0}
    )

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result is not None and venue.crawl_result.value == "truncated"
    assert venue.caps_hit == ["render_ms"]
    assert [link.url for link in venue.pending_links] == [
        "https://www.taylorslakeshotel.com.au/menu"
    ]


def test_html_cap_stores_at_most_ten_pending_links(workspace: Path) -> None:
    links = "".join(
        f"<a href='/specials/page-{index}'>Specials {index}</a>"
        for index in range(1, 21)
    )
    pages = {
        f"https://www.taylorslakeshotel.com.au/specials/page-{index}": (
            f"<html><body>Specials {index}</body></html>"
        )
        for index in range(1, 21)
    }
    config = _prepare(workspace, _html(links), pages)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result is not None and venue.crawl_result.value == "truncated"
    assert venue.caps_hit == ["html_pages"]
    assert venue.crawl_stats.html == 8
    assert len(venue.pending_links) == 10
    scores = [link.score for link in venue.pending_links]
    assert scores == sorted(scores, reverse=True)


def test_truncated_venue_stays_unknown_through_extract_and_derive(
    workspace: Path,
) -> None:
    links = "".join(
        f"<a href='/offers/page-{index}'>Offers Page {index}</a>"
        for index in range(1, 12)
    )
    pages = {
        f"https://www.taylorslakeshotel.com.au/offers/page-{index}": (
            f"<html><body><p>Offers {index}</p></body></html>"
        )
        for index in range(1, 12)
    }
    config = _prepare(workspace, _html(links), pages)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    extract(config, as_of=date(2026, 12, 21))
    derive(config, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result is not None and venue.crawl_result.value == "truncated"
    assert venue.evidence_status.value == "unknown"
    assert venue.publication_state.value == "draft"
    assert venue.check_tier == "T1"
    assert "crawl_truncated" in venue.quality_flags
    assert venue.next_check_at == date(2026, 12, 21)


def test_soft_404_marks_link_and_success_resets_failures(
    workspace: Path,
) -> None:
    menu_url = "https://www.taylorslakeshotel.com.au/menu"
    pages = {
        menu_url: (
            "<html><head><title>Menu</title></head><body>"
            "<p>Rump steak $36</p></body></html>"
        )
    }
    config = _prepare(workspace, _html("<a href='/menu'>Menu</a>"), pages)
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    assert _get_venue(config).link_failures == {}

    responses_path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    responses[menu_url] = {
        "status": 200,
        "headers": {"content-type": "text/html"},
        "body": "<html><head><title>Page Not Found</title></head><body>Sorry</body></html>",
    }
    responses_path.write_text(json.dumps(responses), encoding="utf-8")
    crawl(config, offline=True, refresh=True, as_of=date(2026, 12, 22))
    failed = _get_venue(config)
    assert [link.url for link in failed.menu_urls] == [menu_url]
    assert failed.menu_urls[0].http_status == 404
    assert failed.link_failures == {menu_url: 1}

    responses[menu_url] = {
        "status": 200,
        "headers": {"content-type": "text/html"},
        "body": "<html><head><title>Menu</title></head><body><p>Rump steak $38</p></body></html>",
    }
    responses_path.write_text(json.dumps(responses), encoding="utf-8")
    crawl(config, offline=True, refresh=True, as_of=date(2026, 12, 23))
    recovered = _get_venue(config)
    assert recovered.link_failures == {}
    assert recovered.menu_urls[0].http_status == 200


def test_crawl_honours_max_venues_and_browser_budget(workspace: Path) -> None:
    http_dir = workspace / "fixtures" / "http"
    http_dir.mkdir(parents=True, exist_ok=True)
    responses = {}
    for host in ("one.example", "two.example"):
        responses[f"https://{host}/robots.txt"] = {
            "status": 200,
            "headers": {"content-type": "text/plain"},
            "body": "User-agent: *\nAllow: /\n",
        }
        responses[f"https://{host}/"] = {
            "status": 200,
            "headers": {"content-type": "text/html"},
            "body": "<html><body><a href='/menu'>Menu</a></body></html>",
        }
        responses[f"https://{host}/menu"] = {
            "status": 200,
            "headers": {"content-type": "text/html"},
            "body": "<html><body>Menu</body></html>",
        }
    (http_dir / "responses.json").write_text(
        json.dumps(responses), encoding="utf-8"
    )
    config = Config(root=workspace, min_domain_delay_seconds=0.0)
    venue_one = _venue(
        "01J8Z6Q2M3N4P5R6S7T8V9W0A1", website="https://one.example/"
    )
    venue_two = _venue(
        "01J8Z6Q2M3N4P5R6S7T8V9W0B2", website="https://two.example/"
    )
    write_venues(config, [venue_one, venue_two])
    queue_path = config.plan_queue_path
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(
        json.dumps(
            {
                "as_of": "2026-12-21",
                "venue_ids": [venue_one.id, venue_two.id],
            }
        ),
        encoding="utf-8",
    )

    assert crawl(
        config,
        offline=True,
        refresh=False,
        as_of=date(2026, 12, 21),
        max_venues=1,
    ) == 1
    venues = read_venues(config)
    assert venues[venue_one.id].last_checked_at == date(2026, 12, 21)
    assert venues[venue_two.id].last_checked_at is None

    # A zero browser-minute budget truncates a venue before subpages.
    venue_one = venue_one.model_copy(update={"pending_links": []})
    write_venues(config, [venue_one, venue_two])
    assert crawl(
        config,
        offline=True,
        refresh=True,
        as_of=date(2026, 12, 22),
        max_venues=1,
        max_browser_minutes=0,
    ) == 1
    truncated = read_venues(config)[venue_one.id]
    assert truncated.crawl_result is not None
    assert truncated.crawl_result.value == "truncated"
    assert truncated.caps_hit == ["browser_minutes"]
    assert truncated.pending_links


def test_page_context_and_negative_terms_affect_priority() -> None:
    assert (
        link_priority(
            "https://example.com/download",
            "Download",
            page_context="Weekly Specials",
        )
        == "P1"
    )
    assert (
        link_priority(
            "https://example.com/download",
            "Download",
            page_context="Dinner Menu",
        )
        == "P2"
    )
    assert (
        link_priority(
            "https://example.com/wedding-specials", "Wedding Specials"
        )
        == "P3"
    )
    assert (
        link_priority("https://example.com/specials", "Kids Menu") == "P3"
    )
    # A page heading is enough context for an otherwise generic link.
    links = _extract_links(
        "<h1>Weekly Specials</h1><a href='/download'>Download</a>",
        "https://example.com/specials",
    )
    assert [url for url, _anchor, _score in links] == [
        "https://example.com/download"
    ]
    score = links[0][2]
    assert score >= 30.0


def test_discovered_link_is_rescored_in_priority_queue(
    workspace: Path,
) -> None:
    home = _html(
        "<a href='/menu'>Menu</a>"
        "<a href='/about'>About Us</a>"
        "<a href='/zebra'>Details</a>"
    )
    pages = {
        "https://www.taylorslakeshotel.com.au/menu": (
            "<html><body><a href='/zebra'>Steak Night</a></body></html>"
        ),
        "https://www.taylorslakeshotel.com.au/about": (
            "<html><body>About</body></html>"
        ),
        "https://www.taylorslakeshotel.com.au/zebra": (
            "<html><body>Landing</body></html>"
        ),
    }
    config = _prepare(workspace, home, pages)
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    # Without re-scoring, /about would be fetched before /zebra by tie-break.
    assert [page["url"] for page in index["pages"]] == [
        HOME,
        "https://www.taylorslakeshotel.com.au/menu",
        "https://www.taylorslakeshotel.com.au/zebra",
        "https://www.taylorslakeshotel.com.au/about",
    ]


def test_steak_general_sets_evidence_status(workspace: Path) -> None:
    home = _html("<a href='/menu'>Menu</a>")
    pages = {
        "https://www.taylorslakeshotel.com.au/menu": (
            "<html><body><p>Rump steak $36</p></body></html>"
        )
    }
    config = _prepare(workspace, home, pages)
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.FOUND
    assert venue.evidence_status == EvidenceStatus.STEAK_GENERAL


def test_second_truncation_parks_venue(workspace: Path) -> None:
    links = "".join(
        f"<a href='/specials/page-{index}'>Specials {index}</a>"
        for index in range(1, 26)
    )
    pages = {
        f"https://www.taylorslakeshotel.com.au/specials/page-{index}": (
            f"<html><body><p>Specials {index}</p></body></html>"
        )
        for index in range(1, 26)
    }
    config = _prepare(workspace, _html(links), pages)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    first = _get_venue(config)
    assert first.crawl_result == CrawlResult.TRUNCATED
    assert first.attempts == 1
    assert first.next_check_at == date(2026, 12, 21)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 22))
    second = _get_venue(config)
    assert second.crawl_result == CrawlResult.TRUNCATED
    assert second.attempts == 2
    assert second.evidence_status == EvidenceStatus.UNKNOWN
    assert "crawl_truncated" in second.quality_flags
    assert second.next_check_at == date(2027, 6, 20)


def test_pdf_link_health_drops_after_two_consecutive_failures(
    workspace: Path,
) -> None:
    pdf_url = "https://www.taylorslakeshotel.com.au/menu.pdf"
    config = _prepare(
        workspace,
        _html("<a href='/menu.pdf'>Dinner Menu</a>"),
        {
            pdf_url: {
                "status": 200,
                "headers": {"content-type": "application/pdf"},
                "body": "%PDF-1.4\n/Type /Page\n(text) Tj\n",
            }
        },
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    assert [link.url for link in _get_venue(config).pdf_menu_urls] == [pdf_url]

    responses_path = workspace / "fixtures" / "http" / "responses.json"
    responses = json.loads(responses_path.read_text(encoding="utf-8"))
    responses[pdf_url] = {
        "status": 404,
        "headers": {"content-type": "text/html"},
        "body": "Not found",
    }
    responses_path.write_text(json.dumps(responses), encoding="utf-8")

    crawl(config, offline=True, refresh=True, as_of=date(2026, 12, 22))
    first_failure = _get_venue(config)
    assert first_failure.link_failures == {pdf_url: 1}
    assert len(first_failure.pdf_menu_urls) == 1

    crawl(config, offline=True, refresh=True, as_of=date(2026, 12, 23))
    dropped = _get_venue(config)
    assert dropped.link_failures == {pdf_url: 2}
    assert dropped.pdf_menu_urls == []
    # The Venue itself is retained despite the dead menu link.
    assert dropped.last_checked_at == date(2026, 12, 23)
