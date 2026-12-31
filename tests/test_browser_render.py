from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import pytest

from steakscout.config import Config
from steakscout.errors import OfflineNetworkError, SteakScoutError
from steakscout.crawl import crawl
from steakscout.extract import extract
from steakscout.models import AppCategory, CrawlResult, EvidenceStatus, Venue
from steakscout.render import (
    PlaywrightBrowserBackend,
    RenderPool,
    RenderWorker,
    read_render_cache,
    render_cache_path,
    write_render_cache,
)
from steakscout.state import read_venues, write_venues

HOME = "https://www.taylorslakeshotel.com.au/"


def _venue(venue_id: str = "01J8Z6Q2M3N4P5R6S7T8V9W0A1") -> Venue:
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
        website=HOME,
        first_seen_at=date(2026, 12, 21),
    )


def _prepare(
    workspace: Path,
    home_html: str,
    *,
    pages: dict[str, str] | None = None,
    renders: dict[str, str] | None = None,
    config_kwargs: dict | None = None,
) -> Config:
    http_dir = workspace / "fixtures" / "http"
    http_dir.mkdir(parents=True, exist_ok=True)
    (http_dir / "home.html").write_text(home_html, encoding="utf-8")
    responses: dict[str, object] = {
        f"{HOME}robots.txt": {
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
    for url, body in (pages or {}).items():
        responses[url] = {
            "status": 200,
            "headers": {"content-type": "text/html; charset=utf-8"},
            "body": body,
        }
    (http_dir / "responses.json").write_text(
        json.dumps(responses), encoding="utf-8"
    )
    render_dir = workspace / "fixtures" / "render"
    render_dir.mkdir(parents=True, exist_ok=True)
    (render_dir / "responses.json").write_text(
        json.dumps(
            {
                url: {"status": 200, "html": html}
                for url, html in (renders or {}).items()
            }
        ),
        encoding="utf-8",
    )
    config = Config(
        root=workspace,
        min_domain_delay_seconds=0.0,
        **(config_kwargs or {}),
    )
    venue = _venue()
    write_venues(config, [venue])
    queue_path = config.plan_queue_path
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(
        json.dumps({"as_of": "2026-12-21", "venue_ids": [venue.id]}),
        encoding="utf-8",
    )
    return config


def _get_venue(config: Config) -> Venue:
    return next(iter(read_venues(config).values()))


def test_ambiguous_static_signals_escalate_and_rendered_dom_feeds_extraction(
    workspace: Path,
) -> None:
    home = (
        "<html><head><title>Home</title></head><body>"
        "<h1>Steak Night</h1><p>Ask our team for details.</p>"
        "</body></html>"
    )
    rendered = (
        "<html><body><p>Every Tuesday night, 250g rump steak with chips "
        "for $25.</p></body></html>"
    )
    config = _prepare(workspace, home, renders={HOME: rendered})

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result.value == "found"
    assert venue.crawl_stats.html == 1
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    assert index["pages"][0]["source_kind"] == "browser"

    extract(config, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.evidence_status == EvidenceStatus.STEAK_NIGHT
    assert len(venue.specials) == 1
    assert venue.specials[0].source_kind == "browser"
    assert venue.specials[0].days == ["tue"]


def test_plain_page_without_signals_does_not_escalate(workspace: Path) -> None:
    home = (
        "<html><head><title>Taylors Lakes Hotel</title></head><body>"
        "<h1>Taylors Lakes Hotel</h1><p>Your local pub in Taylors Lakes.</p>"
        "</body></html>"
    )
    config = _prepare(workspace, home)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.COMPLETE
    assert not config.render_cache_dir.exists()


def test_js_shell_escalates_without_static_text_signals(workspace: Path) -> None:
    home = (
        "<html><head><script src='/assets/app.js'></script></head>"
        "<body><div id='app'></div><noscript>Enable JavaScript</noscript>"
        "</body></html>"
    )
    rendered = (
        "<html><body><h1>Steak Night</h1>"
        "<p>Every Thursday night, porterhouse steak $29.</p></body></html>"
    )
    config = _prepare(workspace, home, renders={HOME: rendered})

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    assert index["pages"][0]["source_kind"] == "browser"
    extract(config, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert [special.days for special in venue.specials] == [["thu"]]
    assert venue.specials[0].source_kind == "browser"


def test_browser_escalation_is_attempted_at_most_once_per_venue(
    workspace: Path,
) -> None:
    home = (
        "<html><body><h1>Steak Night</h1>"
        "<a href='/specials'>Specials</a></body></html>"
    )
    specials_url = f"{HOME}specials"
    pages = {
        specials_url: (
            "<html><body><h1>Specials</h1>"
            "<p>Ask our team about steak night.</p></body></html>"
        )
    }
    rendered = (
        "<html><body><h1>Steak Night</h1>"
        "<p>Ask our team for this week's details.</p></body></html>"
    )
    # Only the homepage has a render fixture: a second render attempt would
    # raise OfflineNetworkError and fail the crawl.
    config = _prepare(workspace, home, pages=pages, renders={HOME: rendered})

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    assert index["pages"][0]["source_kind"] == "browser"
    by_url = {page["url"]: page for page in index["pages"]}
    assert by_url[HOME]["source_kind"] == "browser"
    assert by_url[specials_url]["source_kind"] == "static_html"


def test_rendered_links_are_discovered_and_followed(workspace: Path) -> None:
    home = (
        "<html><head><script src='/app.js'></script></head>"
        "<body><div id='root'></div></body></html>"
    )
    rendered_home = (
        "<html><body><p>Steak night details are on our specials page.</p>"
        "<a href='/steak-night'>Steak Night</a></body></html>"
    )
    pages = {
        f"{HOME}steak-night": (
            "<html><body><p>Every Wednesday night rump steak $25.</p></body></html>"
        )
    }
    config = _prepare(
        workspace, home, pages=pages, renders={HOME: rendered_home}
    )

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    assert [(page["url"], page["source_kind"]) for page in index["pages"]] == [
        (HOME, "browser"),
        (f"{HOME}steak-night", "static_html"),
    ]
    extract(config, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.evidence_status == EvidenceStatus.STEAK_NIGHT
    assert venue.specials[0].days == ["wed"]


def test_low_scratch_disk_defers_venue_as_error_for_next_run(
    workspace: Path,
) -> None:
    home = (
        "<html><head><title>Home</title></head><body>"
        "<h1>Taylors Lakes Hotel</h1></body></html>"
    )
    config = _prepare(
        workspace,
        home,
        config_kwargs={"min_scratch_free_bytes": 10**18},
    )
    first = _get_venue(config)
    second = _venue("01J8Z6Q2M3N4P5R6S7T8V9W0B2").model_copy(
        update={"website": "https://second.example/"}
    )
    write_venues(config, [first, second])
    config.plan_queue_path.write_text(
        json.dumps(
            {"as_of": "2026-12-21", "venue_ids": [first.id, second.id]}
        ),
        encoding="utf-8",
    )

    assert crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21)) == 0
    for venue in read_venues(config).values():
        assert venue.crawl_result == CrawlResult.ERROR
        assert venue.evidence_status == EvidenceStatus.ERROR
        assert venue.last_error == "scratch_free_space_low"
        assert venue.next_check_at == date(2026, 12, 21)
        assert venue.last_checked_at is None
        assert venue.attempts == 0
    assert not (workspace / ".cache" / "http").exists()


def test_render_failure_on_js_shell_records_error(workspace: Path) -> None:
    home = (
        "<html><head><script src='/app.js'></script></head>"
        "<body><div id='app'></div></body></html>"
    )
    config = _prepare(workspace, home)
    render_path = workspace / "fixtures" / "render" / "responses.json"
    render_path.write_text(
        json.dumps(
            {
                HOME: {
                    "status": 500,
                    "body": "<html><body>render error</body></html>",
                }
            }
        ),
        encoding="utf-8",
    )

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.ERROR
    assert venue.evidence_status == EvidenceStatus.ERROR
    assert "HTTP 500" in (venue.last_error or "")


def test_render_cache_key_uses_url_hash_and_renderer_version(tmp_path: Path) -> None:
    config_v1 = Config(root=tmp_path, renderer_version="renderer-v1")
    config_v2 = Config(root=tmp_path, renderer_version="renderer-v2")
    url = "https://example.com/steak-night"
    path_v1 = render_cache_path(config_v1, url)
    path_v2 = render_cache_path(config_v2, url)

    assert path_v1.name == hashlib.sha256(url.encode("utf-8")).hexdigest() + ".json"
    assert path_v1.parent.name == "renderer-v1"
    assert path_v2.parent.name == "renderer-v2"
    assert path_v1 != path_v2

    from steakscout.render import RenderResult

    write_render_cache(
        config_v1,
        RenderResult(
            url=url,
            final_url=url,
            html="<html><body>Tuesday rump $25</body></html>",
            renderer_version="renderer-v1",
        ),
    )
    assert read_render_cache(config_v1, url) is not None
    assert read_render_cache(config_v2, url) is None


def test_refresh_render_invalidates_cache_via_cli(
    workspace: Path, run_cli
) -> None:
    home = (
        "<html><body><h1>Steak Night</h1>"
        "<p>Ask our team for details.</p></body></html>"
    )
    first_render = (
        "<html><body><p>Every Tuesday night rump steak $25.</p></body></html>"
    )
    second_render = (
        "<html><body><p>Every Wednesday night rump steak $30.</p></body></html>"
    )
    config = _prepare(workspace, home, renders={HOME: first_render})

    def crawl_and_extract(*extra: str) -> Venue:
        crawl_result = run_cli(
            "crawl", "--offline", "--as-of", "2026-12-21", *extra
        )
        assert crawl_result.returncode == 0, crawl_result.stderr
        extract_result = run_cli(
            "extract", "--offline", "--as-of", "2026-12-21"
        )
        assert extract_result.returncode == 0, extract_result.stderr
        return _get_venue(config)

    assert crawl_and_extract().specials[0].days == ["tue"]
    assert render_cache_path(config, HOME).exists()

    render_path = workspace / "fixtures" / "render" / "responses.json"
    render_path.write_text(
        json.dumps({HOME: {"status": 200, "html": second_render}}),
        encoding="utf-8",
    )
    cached = crawl_and_extract()
    assert cached.specials[0].days == ["tue"]

    refreshed = crawl_and_extract("--refresh-render")
    assert refreshed.specials[0].days == ["wed"]


def _fake_playwright() -> tuple[object, dict]:
    record: dict = {
        "launches": [],
        "contexts": [],
        "route_actions": [],
        "timeouts": [],
        "closed_contexts": 0,
    }

    class FakeRoute:
        def __init__(self, resource_type: str) -> None:
            self.request = type(
                "Request", (), {"resource_type": resource_type}
            )()

        def abort(self) -> None:
            record["route_actions"].append(
                (self.request.resource_type, "abort")
            )

        def continue_(self) -> None:
            record["route_actions"].append(
                (self.request.resource_type, "continue")
            )

    class FakePage:
        def __init__(self, url: str) -> None:
            self.url = url
            self.actions: list = []

        def set_default_timeout(self, value: int) -> None:
            self.actions.append(("set_default_timeout", value))
            record["timeouts"].append(value)

        def goto(self, url: str, timeout: int, wait_until: str) -> None:
            self.actions.append(("goto", url, timeout, wait_until))
            record["timeouts"].append(timeout)
            self.url = url

        def evaluate(self, script: str, arg: object) -> None:
            self.actions.append(("evaluate", script, arg))

        def wait_for_timeout(self, value: int) -> None:
            self.actions.append(("wait_for_timeout", value))

        def content(self) -> str:
            return f"<html><body>rendered {self.url}</body></html>"

    class FakeContext:
        def __init__(self) -> None:
            self.page = FakePage("about:blank")
            self.handler = None

        def route(self, pattern: str, handler) -> None:
            self.handler = handler
            record["route_actions"].append(("route", pattern))

        def new_page(self) -> FakePage:
            return self.page

        def close(self) -> None:
            record["closed_contexts"] += 1

    class FakeBrowser:
        def __init__(self) -> None:
            self.closed = False

        def new_context(self, user_agent=None) -> FakeContext:
            context = FakeContext()
            record["contexts"].append((user_agent, context))
            return context

        def close(self) -> None:
            self.closed = True

    class FakeChromium:
        def launch(self, **kwargs):
            record["launches"].append(kwargs)
            browser = FakeBrowser()
            record["browser"] = browser
            return browser

    class FakePlaywright:
        chromium = FakeChromium()

    record["route_cls"] = FakeRoute
    return FakePlaywright(), record


def test_playwright_backend_uses_headless_shell_fresh_contexts_and_aborts_media() -> None:
    fake_playwright, record = _fake_playwright()
    backend = PlaywrightBrowserBackend(
        playwright_factory=lambda: fake_playwright
    )
    timeout = Config().render_timeout_ms
    assert timeout == 20_000

    first = backend.render(
        "https://example.com/one", timeout_ms=timeout, user_agent="TestBot/1.0"
    )
    backend.render(
        "https://example.com/two", timeout_ms=timeout, user_agent="TestBot/1.0"
    )

    assert first.html == "<html><body>rendered https://example.com/one</body></html>"
    assert len(record["launches"]) == 1
    launch = record["launches"][0]
    assert launch["headless"] is True
    assert launch["channel"] == "chromium-headless-shell"

    # One fresh context per URL, each given the declared user agent, all on
    # the same single browser process.
    assert len(record["contexts"]) == 2
    assert all(agent == "TestBot/1.0" for agent, _ in record["contexts"])
    contexts = [context for _, context in record["contexts"]]
    assert contexts[0] is not contexts[1]
    assert record["closed_contexts"] == 2
    assert record["browser"].closed is False

    # Route handler aborts media/font requests and continues documents.
    for context in contexts:
        assert callable(context.handler)
        for resource_type in ("media", "font", "image", "document"):
            context.handler(record["route_cls"](resource_type))
    actions = record["route_actions"]
    assert ("media", "abort") in actions
    assert ("font", "abort") in actions
    assert ("image", "continue") in actions
    assert ("document", "continue") in actions

    # The 20s render timeout is applied to navigation and page defaults.
    assert record["timeouts"].count(timeout) >= 4
    assert contexts[0].page.actions[0] == ("set_default_timeout", timeout)
    goto = [a for a in contexts[0].page.actions if a[0] == "goto"][0]
    assert goto[2] == timeout
    backend.close()
    assert record["browser"].closed is True


class _FakeBackend:
    def __init__(self, *, rss: int = 0) -> None:
        self.rss = rss
        self.closed = False
        self.rendered: list[str] = []

    def render(self, url: str, *, timeout_ms: int, user_agent: str | None):
        from steakscout.render import RenderCapture

        self.rendered.append(url)
        return RenderCapture(
            html=f"<html><body>{url}</body></html>", final_url=url
        )

    @property
    def rss_bytes(self) -> int:
        return self.rss

    def close(self) -> None:
        self.closed = True


def test_worker_pool_is_bounded_and_one_browser_per_worker() -> None:
    created: list[_FakeBackend] = []

    def factory() -> _FakeBackend:
        backend = _FakeBackend()
        created.append(backend)
        return backend

    pool = RenderPool(
        Config(browser_workers=2), backend_factory=factory
    )
    for index in range(5):
        pool.render(f"https://example.com/{index}")
    assert len(pool.workers) == 2
    # One browser process per worker, not one per URL.
    assert len(created) == 2
    assert [len(backend.rendered) for backend in created] == [3, 2]
    pool.close()
    assert all(backend.closed for backend in created)

    for bad_count in (1, 5):
        with pytest.raises(SteakScoutError):
            RenderPool(
                Config(browser_workers=bad_count), backend_factory=factory
            )


def test_worker_recycles_browser_after_n_pages_or_excess_rss() -> None:
    created: list[_FakeBackend] = []

    def factory() -> _FakeBackend:
        backend = _FakeBackend()
        created.append(backend)
        return backend

    worker = RenderWorker(
        0,
        Config(render_recycle_pages=2, render_max_rss_bytes=10_000),
        backend_factory=factory,
    )
    worker.render("https://example.com/1")
    worker.render("https://example.com/2")
    assert created[0].closed is True
    assert worker.stats.launches == 1
    assert worker.stats.recycles == 1
    worker.render("https://example.com/3")
    assert len(created) == 2
    assert worker.stats.launches == 2
    worker.close()
    assert created[1].closed is True

    rss_created: list[_FakeBackend] = []

    def rss_factory() -> _FakeBackend:
        backend = _FakeBackend(rss=10_000)
        rss_created.append(backend)
        return backend

    rss_worker = RenderWorker(
        0,
        Config(render_recycle_pages=100, render_max_rss_bytes=9_000),
        backend_factory=rss_factory,
    )
    rss_worker.render("https://example.com/high-rss")
    assert rss_created[0].closed is True
    assert rss_worker.stats.recycles == 1
    rss_worker.close()


def test_opening_hours_weekday_text_does_not_escalate(workspace: Path) -> None:
    home = (
        "<html><head><title>Home</title></head><body>"
        "<h1>Taylors Lakes Hotel</h1>"
        "<p>Opening hours: Monday - Sunday, 11am until late.</p>"
        "</body></html>"
    )
    config = _prepare(workspace, home)

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.crawl_result == CrawlResult.COMPLETE
    assert not config.render_cache_dir.exists()


def test_missing_render_cache_falls_back_to_static_source_kind(
    workspace: Path,
) -> None:
    home = (
        "<html><body><h1>Steak Night</h1>"
        "<p>Ask our team for details.</p></body></html>"
    )
    rendered = (
        "<html><body><p>Every Tuesday night rump steak $25.</p></body></html>"
    )
    config = _prepare(workspace, home, renders={HOME: rendered})

    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    render_cache_path(config, HOME).unlink()
    extract(config, as_of=date(2026, 12, 21))
    venue = _get_venue(config)
    assert venue.specials == []
