"""Browser render escalation (SPEC §6.2, §6.1.1, §8.6; issue #9).

Only two documented static conditions escalate to a browser render:

- the page is a JS-rendered shell (a script/framework mount with no useful
  static text), or
- the static page text carries steak/day signals but the static pass produced
  no conclusive evidence for the page.

Static analysis happens before the browser is consulted. A Venue is rendered at
most once per run, through a bounded pool of Chromium headless-shell workers.
Screenshots and raw render bytes never leave scratch/cache; only the extracted
evidence and cache entries are kept.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sys
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Protocol
from urllib.parse import urlsplit

from selectolax.lexbor import LexborHTMLParser

from .config import Config
from .errors import OfflineNetworkError, SteakScoutError
from .menu import has_steak_subject, parse_weekdays

_BROWSER_WORKER_MIN = 2
_BROWSER_WORKER_MAX = 4
_ABORTED_RESOURCE_TYPES = frozenset({"media", "font"})
_JS_MOUNT_PATTERN = re.compile(
    r"(?:id|class)\s*=\s*['\"][^'\"]*(?:^|[\s_-])"
    r"(?:app|root|__next|__nuxt|mount|spa)(?:$|[\s_-])[^'\"]*['\"]",
    re.IGNORECASE,
)
_JS_FRAMEWORK_MARKERS = (
    "__next_data__",
    "__nuxt__",
    "data-reactroot",
    "ng-app",
    "ng-version",
    "__next",
    "__nuxt",
    "window.__initial_state__",
    "data-v-",
)


@dataclass(frozen=True)
class RenderCapture:
    html: str
    final_url: str
    status: int = 200


@dataclass(frozen=True)
class RenderResult:
    url: str
    final_url: str
    html: str
    renderer_version: str
    status: int = 200


def _normalise_space(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def visible_text(html: str) -> str:
    """Return static visible text with scripts/styles/noscript removed."""
    try:
        tree = LexborHTMLParser(html)
    except Exception:
        return _normalise_space(re.sub(r"<[^>]+>", " ", html))
    for node in tree.css("script, style, noscript, template"):
        try:
            node.decompose()
        except Exception:
            pass
    body = tree.body or tree.root
    if body is None:
        return ""
    return _normalise_space(body.text(separator=" ", strip=True) or "")


def _script_count(html: str) -> int:
    try:
        tree = LexborHTMLParser(html)
        return len(tree.css("script"))
    except Exception:
        return len(re.findall(r"<script\b", html, flags=re.IGNORECASE))


def is_js_rendered(html: str) -> bool:
    """Detect pages whose meaningful content is produced by client-side JS.

    A plain page that merely includes analytics/tracking scripts is not a JS
    shell: the static visible text must be sparse or framework mount markers
    must be present.
    """
    lowered = html.lower()
    text = visible_text(html)
    compact_length = len(re.sub(r"\s+", "", text))
    has_framework_marker = any(
        marker in lowered for marker in _JS_FRAMEWORK_MARKERS
    )
    has_mount = bool(_JS_MOUNT_PATTERN.search(html))
    scripts = _script_count(html)
    if has_framework_marker or (has_mount and scripts > 0):
        return compact_length < 300
    return scripts > 0 and compact_length < 30


_OFFER_CONTEXT_RE = re.compile(
    r"\b(?:special|specials|deal|deals|offer|offers|night|nights|"
    r"steak|menu|dining|dinner|lunch|what'?s\s+on|events?)\b"
)


def has_static_steak_day_signals(html: str) -> bool:
    """True when static text shows a steak signal or a day tied to an offer.

    A bare weekday token in opening hours ("Mon-Sun") is not a signal; the day
    must sit alongside steak/specials/menu context (SPEC §6.2).
    """
    text = visible_text(html)
    if not text:
        return False
    lowered = text.lower()
    if re.search(r"\bsteaks?\b", lowered) or has_steak_subject(text):
        return True
    if parse_weekdays(text) and _OFFER_CONTEXT_RE.search(lowered):
        return True
    return False


def escalation_reason(
    html: str,
    *,
    has_specials: bool = False,
    has_steak_item: bool = False,
) -> str | None:
    """Return the documented escalation trigger for one static page, if any.

    Confirmed steak-night evidence never escalates. A JS shell escalates even
    if it has little static text. Otherwise static text must carry steak/day
    signals while the static page produced no conclusive evidence.
    """
    if has_specials:
        return None
    if is_js_rendered(html):
        return "js_rendered"
    if has_steak_item:
        return None
    if has_static_steak_day_signals(html):
        return "static_signals_inconclusive"
    return None


def _url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def _safe_version(version: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", version.strip())
    return cleaned or "renderer"


def render_cache_path(
    config: Config, url: str, *, relaxed_tls: bool = False
) -> Path:
    """Render cache key: URL hash + renderer version (SPEC §8.6)."""
    base = (
        config.render_cache_dir
        / _safe_version(config.renderer_version)
        / f"{_url_hash(url)}.json"
    )
    if relaxed_tls:
        return base.with_name(f"{base.stem}.relaxed-tls.json")
    return base


def read_render_cache(
    config: Config, url: str, *, relaxed_tls: bool = False
) -> RenderResult | None:
    path = render_cache_path(config, url, relaxed_tls=relaxed_tls)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if data.get("url") != url:
        return None
    if data.get("renderer_version") != config.renderer_version:
        return None
    html = data.get("html")
    if not isinstance(html, str):
        return None
    return RenderResult(
        url=url,
        final_url=str(data.get("final_url") or url),
        html=html,
        renderer_version=config.renderer_version,
        status=int(data.get("status", 200)),
    )


def write_render_cache(
    config: Config,
    result: RenderResult,
    *,
    as_of: date | None = None,
    relaxed_tls: bool = False,
) -> Path:
    path = render_cache_path(config, result.url, relaxed_tls=relaxed_tls)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "url": result.url,
        "final_url": result.final_url,
        "html": result.html,
        "renderer_version": result.renderer_version,
        "status": result.status,
    }
    if as_of is not None:
        payload["rendered_at"] = as_of.isoformat()
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(
        json.dumps(payload, separators=(",", ":")), encoding="utf-8"
    )
    tmp_path.replace(path)
    return path


class FixtureRenderer:
    """Offline renderer backed by fixtures/render/responses.json."""

    def __init__(self, config: Config) -> None:
        self.config = config
        self._responses: dict[str, Any] = {}
        path = config.render_fixture
        if not path.exists():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SteakScoutError(
                f"Invalid render fixture manifest {path}: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise SteakScoutError("Render fixture manifest must be a JSON object")
        self._responses = data

    def render(self, url: str) -> RenderCapture:
        entry = self._responses.get(url)
        if entry is None:
            raise OfflineNetworkError(f"Offline: no recorded render fixture for {url}")
        if not isinstance(entry, dict):
            raise SteakScoutError("Render fixture entry must be a JSON object")
        if entry.get("error"):
            from .errors import exception_for_fixture_error

            raise exception_for_fixture_error(str(entry["error"]))
        body = entry.get("html")
        if body is None:
            body = entry.get("body")
        if body is None:
            body_file = entry.get("body_file")
            if body_file is not None:
                fixture_path = self.config.render_fixture.parent / str(body_file)
                body = fixture_path.read_text(encoding="utf-8")
        if body is None:
            body = ""
        status = int(entry.get("status", 200))
        return RenderCapture(
            html=str(body),
            final_url=str(entry.get("final_url") or url),
            status=status,
        )


class BrowserBackend(Protocol):
    """One browser process's rendering backend."""

    def render(
        self,
        url: str,
        *,
        timeout_ms: int,
        user_agent: str | None,
        ignore_https_errors: bool = False,
    ) -> RenderCapture: ...

    @property
    def rss_bytes(self) -> int: ...

    def close(self) -> None: ...


def _process_tree_rss_bytes(pid: int) -> int:
    """RSS of the browser process plus its child processes on Linux."""
    if pid <= 0 or not sys.platform.startswith("linux"):
        return 0
    total = 0
    seen: set[int] = set()
    pending = [pid]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        try:
            status = Path(f"/proc/{current}/status").read_text(encoding="utf-8")
        except OSError:
            continue
        match = re.search(r"^VmRSS:\s+(\d+)\s+kB", status, re.MULTILINE)
        if match:
            total += int(match.group(1)) * 1024
        children_dir = Path(f"/proc/{current}/task")
        try:
            tasks = list(children_dir.iterdir())
        except OSError:
            tasks = []
        for task in tasks:
            try:
                raw_children = (task / "children").read_text(encoding="utf-8")
            except OSError:
                continue
            pending.extend(
                int(token)
                for token in raw_children.split()
                if token.isdigit()
            )
    return total


def _browser_pid(browser: Any) -> int:
    pid = getattr(browser, "pid", None)
    if isinstance(pid, int):
        return pid
    impl = getattr(browser, "_impl_obj", None)
    if impl is not None:
        process = getattr(impl, "_browser_process", None)
        if process is not None and isinstance(getattr(process, "pid", None), int):
            return int(process.pid)
        connection = getattr(impl, "_connection", None)
        transport = getattr(connection, "_transport", None)
        process = getattr(transport, "_proc", None)
        if process is not None and isinstance(getattr(process, "pid", None), int):
            return int(process.pid)
    return 0


class PlaywrightBrowserBackend:
    """Chromium headless-shell browser process driven by Playwright."""

    def __init__(
        self,
        *,
        playwright_factory: Callable[[], Any] | None = None,
        launch_kwargs: dict[str, Any] | None = None,
    ) -> None:
        self._playwright_factory = playwright_factory
        self._launch_kwargs: dict[str, Any] = {
            "channel": "chromium-headless-shell",
        }
        if launch_kwargs:
            self._launch_kwargs.update(launch_kwargs)
        self._playwright: Any = None
        self._browser: Any = None

    def _ensure_started(self) -> Any:
        if self._browser is not None:
            return self._browser
        if self._playwright is None:
            if self._playwright_factory is not None:
                self._playwright = self._playwright_factory()
            else:
                from playwright.sync_api import sync_playwright

                self._playwright = sync_playwright().start()
        options = {"headless": True, **self._launch_kwargs}
        # With `playwright install --only-shell`, headless=True launches
        # chromium-headless-shell rather than full Chromium.
        self._browser = self._playwright.chromium.launch(**options)
        return self._browser

    def render(
        self,
        url: str,
        *,
        timeout_ms: int,
        user_agent: str | None,
        ignore_https_errors: bool = False,
    ) -> RenderCapture:
        browser = self._ensure_started()
        context_kwargs: dict[str, Any] = {}
        if user_agent:
            context_kwargs["user_agent"] = user_agent
        if ignore_https_errors:
            # TLS relaxation is confined to the browser (SPEC §6.2.1); static
            # httpx requests always keep strict certificate verification.
            context_kwargs["ignore_https_errors"] = True
        context = browser.new_context(**context_kwargs)
        try:
            initial_host = (urlsplit(url).hostname or "").lower().removeprefix(
                "www."
            )

            def _handle_route(route: Any) -> None:
                request = getattr(route, "request", None)
                resource_type = getattr(request, "resource_type", None)
                if resource_type is None and callable(request):
                    try:
                        request = request()
                        resource_type = request.resource_type
                    except Exception:
                        resource_type = None
                request_url = getattr(request, "url", "") or ""
                request_host = (
                    (urlsplit(str(request_url)).hostname or "")
                    .lower()
                    .removeprefix("www.")
                )
                cross_domain_document = (
                    resource_type == "document"
                    and bool(request_host)
                    and bool(initial_host)
                    and request_host != initial_host
                )
                if (
                    resource_type in _ABORTED_RESOURCE_TYPES
                    or cross_domain_document
                ):
                    route.abort()
                else:
                    route.continue_()

            route = getattr(context, "route", None)
            if callable(route):
                route("**/*", _handle_route)
            page = context.new_page()
            set_timeout = getattr(page, "set_default_timeout", None)
            if callable(set_timeout):
                set_timeout(timeout_ms)
            response = page.goto(
                url, timeout=timeout_ms, wait_until="domcontentloaded"
            )

            # Scroll to trigger lazy content before capturing the DOM.
            scroll = getattr(page, "evaluate", None)
            if callable(scroll):
                try:
                    scroll(
                        "(f) => window.scrollTo(0, "
                        "(document.body ? document.body.scrollHeight : 0) * f)",
                        1.0,
                    )
                except Exception:
                    pass
            wait = getattr(page, "wait_for_timeout", None)
            if callable(wait):
                try:
                    wait(50)
                except Exception:
                    pass
            html = page.content()
            final_url = str(getattr(page, "url", None) or url)
            status = int(getattr(response, "status", 200) or 200)
            return RenderCapture(
                html=str(html), final_url=final_url, status=status
            )
        finally:
            context.close()

    @property
    def rss_bytes(self) -> int:
        return _process_tree_rss_bytes(_browser_pid(self._browser))

    def close(self) -> None:
        browser = self._browser
        self._browser = None
        if browser is not None:
            try:
                browser.close()
            except Exception:
                pass
        playwright = self._playwright
        self._playwright = None
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass


@dataclass
class WorkerStats:
    launches: int = 0
    recycles: int = 0
    pages_rendered: int = 0


class RenderWorker:
    """A bounded browser worker; recycles its process after N pages or RSS cap."""

    def __init__(
        self,
        worker_id: int,
        config: Config,
        *,
        backend_factory: Callable[[], BrowserBackend],
    ) -> None:
        self.worker_id = worker_id
        self.config = config
        self._backend_factory = backend_factory
        self._backend: BrowserBackend | None = None
        self.stats = WorkerStats()
        self.pages_since_launch = 0

    def _start(self) -> BrowserBackend:
        backend = self._backend_factory()
        self._backend = backend
        self.stats.launches += 1
        self.pages_since_launch = 0
        return backend

    def _backend_rss(self, backend: BrowserBackend) -> int:
        try:
            return int(backend.rss_bytes)
        except Exception:
            return 0

    def _recycle(self) -> None:
        backend = self._backend
        self._backend = None
        self.pages_since_launch = 0
        if backend is not None:
            try:
                backend.close()
            except Exception:
                pass
            self.stats.recycles += 1

    def render(
        self,
        url: str,
        *,
        timeout_ms: int | None = None,
        ignore_https_errors: bool = False,
    ) -> RenderCapture:
        backend = self._backend if self._backend is not None else self._start()
        try:
            kwargs: dict[str, Any] = {
                "timeout_ms": (
                    self.config.render_timeout_ms
                    if timeout_ms is None
                    else timeout_ms
                ),
                "user_agent": self.config.user_agent,
            }
            if ignore_https_errors:
                kwargs["ignore_https_errors"] = True
            capture = backend.render(url, **kwargs)
        except Exception:
            self.stats.pages_rendered += 1
            self._recycle()
            raise
        self.stats.pages_rendered += 1
        self.pages_since_launch += 1
        if (
            self.pages_since_launch >= self.config.render_recycle_pages
            or self._backend_rss(backend) >= self.config.render_max_rss_bytes
        ):
            self._recycle()
        return capture

    def close(self) -> None:
        backend = self._backend
        self._backend = None
        self.pages_since_launch = 0
        if backend is not None:
            try:
                backend.close()
            except Exception:
                pass


class RenderPool:
    """Bounded pool of browser workers (2-4), one browser process per worker."""

    def __init__(
        self,
        config: Config,
        *,
        backend_factory: Callable[[], BrowserBackend] | None = None,
        worker_count: int | None = None,
    ) -> None:
        count = config.browser_workers if worker_count is None else worker_count
        if not _BROWSER_WORKER_MIN <= count <= _BROWSER_WORKER_MAX:
            raise SteakScoutError(
                f"Browser worker count must be {_BROWSER_WORKER_MIN}-"
                f"{_BROWSER_WORKER_MAX} (got {count})"
            )
        factory = backend_factory or (
            lambda: PlaywrightBrowserBackend()
        )
        self.workers = [
            RenderWorker(index, config, backend_factory=factory)
            for index in range(count)
        ]
        self._next = 0
        self._lock = threading.Lock()

    def _choose_worker(self) -> RenderWorker:
        with self._lock:
            worker = self.workers[self._next % len(self.workers)]
            self._next += 1
            return worker

    def render(
        self,
        url: str,
        *,
        timeout_ms: int | None = None,
        ignore_https_errors: bool = False,
    ) -> RenderResult:
        worker = self._choose_worker()
        capture = worker.render(
            url,
            timeout_ms=timeout_ms,
            ignore_https_errors=ignore_https_errors,
        )
        return RenderResult(
            url=url,
            final_url=capture.final_url,
            html=capture.html,
            renderer_version=worker.config.renderer_version,
            status=capture.status,
        )

    @property
    def stats(self) -> dict[str, int]:
        return {
            "launches": sum(worker.stats.launches for worker in self.workers),
            "recycles": sum(worker.stats.recycles for worker in self.workers),
            "pages_rendered": sum(
                worker.stats.pages_rendered for worker in self.workers
            ),
        }

    def close(self) -> None:
        for worker in self.workers:
            worker.close()


class Renderer:
    """Render cache + offline fixtures / bounded Playwright pool."""

    def __init__(
        self,
        config: Config,
        *,
        offline: bool,
        refresh_render: bool = False,
        pool: RenderPool | None = None,
        fixture_renderer: FixtureRenderer | None = None,
    ) -> None:
        self.config = config
        self.offline = offline
        self.refresh_render = refresh_render
        self._pool = pool
        self._fixture_renderer = fixture_renderer
        self.pages_rendered = 0
        self.cache_hits = 0

    def render(
        self,
        url: str,
        *,
        as_of: date | None = None,
        timeout_ms: int | None = None,
        ignore_https_errors: bool = False,
    ) -> RenderResult:
        if not self.refresh_render and not ignore_https_errors:
            cached = read_render_cache(self.config, url)
            if cached is not None:
                self.cache_hits += 1
                return cached
        if self.offline:
            if self._fixture_renderer is None:
                self._fixture_renderer = FixtureRenderer(self.config)
            capture = self._fixture_renderer.render(url)
            result = RenderResult(
                url=url,
                final_url=capture.final_url,
                html=capture.html,
                renderer_version=self.config.renderer_version,
                status=capture.status,
            )
        else:
            if self._pool is None:
                self._pool = RenderPool(self.config)
            result = self._pool.render(
                url,
                timeout_ms=timeout_ms,
                ignore_https_errors=ignore_https_errors,
            )
        self.pages_rendered += 1
        # Relaxed-TLS captures live under a separate cache key so ordinary
        # renders never serve them (SPEC §6.2.1).
        write_render_cache(
            self.config,
            result,
            as_of=as_of,
            relaxed_tls=ignore_https_errors,
        )
        return result

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()


def _existing_path(path: Path) -> Path:
    current = path
    while not current.exists():
        parent = current.parent
        if parent == current:
            break
        current = parent
    return current


def scratch_free_bytes(config: Config) -> int:
    """Free bytes on the volume holding the crawl scratch directory."""
    path = _existing_path(config.scratch_root)
    try:
        return int(shutil.disk_usage(path).free)
    except OSError:
        return 0


def has_min_free_disk(config: Config) -> bool:
    return scratch_free_bytes(config) >= config.min_scratch_free_bytes
