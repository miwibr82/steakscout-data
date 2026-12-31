from __future__ import annotations

import hashlib
import heapq
import json
import re
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from protego import Protego
from selectolax.lexbor import LexborHTMLParser

from .config import Config
from .errors import OfflineNetworkError, SteakScoutError
from .models import CrawlResult, CrawlStats, PublicationState, Venue
from .state import read_venues, update_run_record, write_venues

SKIP_PATH_WORDS = (
    "privacy",
    "terms",
    "login",
    "signin",
    "cart",
    "checkout",
    "careers",
    "jobs",
    "wp-admin",
    "account",
    "locations",
)

ASSET_SUFFIXES = (
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".css",
    ".js",
    ".zip",
    ".doc",
    ".docx",
)

SCORE_TERMS: tuple[tuple[tuple[str, ...], float], ...] = (
    (("steak",), 8.0),
    (
        (
            "special",
            "specials",
            "deal",
            "deals",
            "offer",
            "offers",
            "whats-on",
            "what's-on",
            "events",
            "nightly",
        ),
        6.0,
    ),
    (("menu", "menus", "dining", "food", "bistro", "sports-bar"), 4.0),
    (("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"), 3.0),
)

GENERIC_ANCHORS = {
    "here",
    "click here",
    "read more",
    "view",
    "view more",
    "more",
    "learn more",
    "see more",
    "details",
    "link",
    "this",
    "go",
}


@dataclass(frozen=True)
class PageResponse:
    status: int
    headers: dict[str, str]
    body: str


class FixtureTransport:
    """Offline transport backed by recorded fixtures/http/responses.json."""

    def __init__(self, config: Config) -> None:
        self.config = config
        path = config.http_fixture
        if not path.exists():
            raise SteakScoutError(
                f"Recorded HTTP fixture not found at {path}. "
                "Seed fixtures/http/responses.json in the workspace."
            )
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise SteakScoutError(f"Invalid HTTP fixture manifest {path}: {exc}") from exc
        if not isinstance(data, dict):
            raise SteakScoutError("HTTP fixture manifest must be a JSON object")
        self._responses: dict[str, dict] = data

    def get(self, url: str) -> PageResponse:
        entry = self._responses.get(url)
        if entry is None:
            raise OfflineNetworkError(f"Offline: no recorded fixture for {url}")
        body = entry.get("body")
        if body is None:
            body_file = entry.get("body_file")
            if body_file is None:
                body = ""
            else:
                fixture_path = self.config.http_fixture.parent / body_file
                body = fixture_path.read_text(
                    encoding=entry.get("encoding", "utf-8")
                )
        headers = {
            str(key).lower(): str(value)
            for key, value in (entry.get("headers") or {}).items()
        }
        return PageResponse(
            status=int(entry.get("status", 200)),
            headers=headers,
            body=str(body),
        )


class HttpTransport:
    """Live HTTP transport; never constructed when --offline is set."""

    def __init__(self, config: Config) -> None:
        import httpx

        self._client = httpx.Client(
            headers={"User-Agent": config.user_agent},
            follow_redirects=True,
            timeout=10.0,
        )

    def get(self, url: str) -> PageResponse:
        response = self._client.get(url)
        return PageResponse(
            status=response.status_code,
            headers={key.lower(): value for key, value in response.headers.items()},
            body=response.text,
        )

    def close(self) -> None:
        self._client.close()


def _url_hash(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8")).hexdigest()


def page_cache_path(config: Config, url: str) -> Path:
    return config.http_cache_dir / f"{_url_hash(url)}.json"


def _read_page_cache(config: Config, url: str) -> PageResponse | None:
    path = page_cache_path(config, url)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    if data.get("url") != url:
        return None
    return PageResponse(
        status=int(data.get("status", 200)),
        headers=dict(data.get("headers") or {}),
        body=str(data.get("body", "")),
    )


def _write_page_cache(
    config: Config, url: str, response: PageResponse, as_of: date
) -> None:
    path = page_cache_path(config, url)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "url": url,
                "status": response.status,
                "headers": response.headers,
                "body": response.body,
                "fetched_at": as_of.isoformat(),
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )


def _robots_allowed(transport: FixtureTransport | HttpTransport, url: str) -> bool:
    parts = urlsplit(url)
    robots_url = urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))
    try:
        response = transport.get(robots_url)
    except OfflineNetworkError:
        raise
    except Exception:
        return True
    if response.status != 200:
        return True
    parser = Protego.parse(response.body)
    return bool(parser.can_fetch(url, "SteakScoutBot"))


def _clean_text(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def _truncate_words(text: str, limit: int = 40) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.strip() or text[:limit]


def derive_label(anchor: str | None, url: str, default: str | None = None) -> str:
    if anchor:
        cleaned = _clean_text(anchor)
        if cleaned and cleaned.lower() not in GENERIC_ANCHORS:
            return _truncate_words(cleaned)
    parsed = urlsplit(url)
    last = parsed.path.rstrip("/").rsplit("/", 1)[-1]
    last = re.sub(r"\.[A-Za-z0-9]+$", "", last)
    label = re.sub(r"[-_]+", " ", last)
    label = _clean_text(label)
    if label:
        if label.islower() or label.isupper():
            label = label.title()
        return _truncate_words(label)
    if default:
        return _truncate_words(default)
    host = (parsed.hostname or "").removeprefix("www.")
    return _truncate_words(host or url)


def _score_link(url: str, anchor: str) -> float:
    parsed = urlsplit(url)
    haystack = f"{parsed.path} {parsed.query} {anchor}".lower()
    score = 1.0
    for terms, weight in SCORE_TERMS:
        if any(term in haystack for term in terms):
            score += weight
    return score


def _extract_links(html: str, base_url: str) -> list[tuple[str, str, float]]:
    tree = LexborHTMLParser(html)
    base_host = urlsplit(base_url).hostname or ""
    seen: set[str] = set()
    links: list[tuple[str, str, float]] = []
    for node in tree.css("a[href]"):
        href = (node.attributes.get("href") or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        absolute = urljoin(base_url, href)
        parsed = urlsplit(absolute)
        if parsed.scheme not in {"http", "https"}:
            continue
        host = (parsed.hostname or "").lower()
        if (
            not base_host
            or host.removeprefix("www.") != base_host.removeprefix("www.")
        ):
            continue
        path_lower = parsed.path.lower()
        if any(word in path_lower for word in SKIP_PATH_WORDS):
            continue
        if path_lower.endswith(ASSET_SUFFIXES):
            continue
        clean_url = urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, "")
        )
        if clean_url in seen or clean_url == base_url:
            continue
        seen.add(clean_url)
        anchor = _clean_text(node.text(strip=True))
        links.append((clean_url, anchor, _score_link(clean_url, anchor)))
    return links


def _fetch_page(
    config: Config,
    transport: FixtureTransport | HttpTransport,
    url: str,
    *,
    refresh: bool,
    as_of: date,
) -> PageResponse:
    if not refresh:
        cached = _read_page_cache(config, url)
        if cached is not None:
            return cached
    response = transport.get(url)
    _write_page_cache(config, url, response, as_of)
    return response


def _record_failure(
    venue: Venue,
    *,
    as_of: date,
    result: CrawlResult,
    last_error: str | None,
    http_status: int | None = None,
    blocked_reason: str | None = None,
) -> Venue:
    return venue.model_copy(
        update={
            "last_checked_at": as_of,
            "attempts": venue.attempts + 1,
            "crawl_result": result,
            "last_error": last_error,
            "http_status": http_status,
            "blocked_reason": blocked_reason,
        }
    )


def _crawl_venue(
    config: Config,
    venue: Venue,
    transport: FixtureTransport | HttpTransport,
    *,
    refresh: bool,
    as_of: date,
) -> Venue:
    homepage = venue.website
    assert homepage is not None  # active Venues always originate with a website
    if not _robots_allowed(transport, homepage):
        return _record_failure(
            venue,
            as_of=as_of,
            result=CrawlResult.BLOCKED,
            last_error=None,
            blocked_reason="robots",
        )

    try:
        home_response = _fetch_page(
            config, transport, homepage, refresh=refresh, as_of=as_of
        )
    except OfflineNetworkError:
        raise
    except Exception as exc:  # network/HTTP errors become venue error state
        return _record_failure(
            venue,
            as_of=as_of,
            result=CrawlResult.ERROR,
            last_error=f"{type(exc).__name__}: {exc}",
        )

    if home_response.status >= 400:
        return _record_failure(
            venue,
            as_of=as_of,
            result=CrawlResult.ERROR,
            last_error=f"http_{home_response.status}",
            http_status=home_response.status,
        )

    pages: list[dict] = []
    home_sha = hashlib.sha256(home_response.body.encode("utf-8")).hexdigest()
    pages.append(
        {
            "url": homepage,
            "label": "Home",
            "http_status": home_response.status,
            "sha256": home_sha,
            "body": home_response.body,
        }
    )

    queue: list[tuple[float, str, str]] = []
    visited = {homepage}
    for link_url, anchor, score in _extract_links(home_response.body, homepage):
        if link_url not in visited:
            heapq.heappush(queue, (-score, link_url, anchor))
            visited.add(link_url)

    while queue and len(pages) < config.max_html_pages:
        neg_score, link_url, anchor = heapq.heappop(queue)
        try:
            response = _fetch_page(
                config, transport, link_url, refresh=refresh, as_of=as_of
            )
        except OfflineNetworkError:
            raise
        except Exception:
            continue
        if response.status >= 400:
            continue
        body_sha = hashlib.sha256(response.body.encode("utf-8")).hexdigest()
        pages.append(
            {
                "url": link_url,
                "label": derive_label(anchor, link_url),
                "http_status": response.status,
                "sha256": body_sha,
                "body": response.body,
            }
        )
        for next_url, next_anchor, next_score in _extract_links(
            response.body, link_url
        ):
            if next_url not in visited:
                heapq.heappush(queue, (-next_score, next_url, next_anchor))
                visited.add(next_url)

    truncated = bool(queue)
    index_path = config.crawl_cache_dir / f"{venue.id}.json"
    index_path.parent.mkdir(parents=True, exist_ok=True)
    index_path.write_text(
        json.dumps(
            {
                "venue_id": venue.id,
                "as_of": as_of.isoformat(),
                "pages": [
                    {key: value for key, value in page.items() if key != "body"}
                    for page in pages
                ],
            },
            separators=(",", ":"),
        ),
        encoding="utf-8",
    )

    content_hashes: dict[str, str] = {}
    for index, page in enumerate(pages):
        key = "homepage" if index == 0 else page["url"]
        content_hashes[key] = f"sha256:{page['sha256']}"

    if truncated:
        pending = [
            {
                "url": link_url,
                "kind": "page",
                "score": round(-neg_score, 2),
            }
            for neg_score, link_url, _anchor in sorted(queue)[:10]
        ]
        quality_flags = list(venue.quality_flags)
        if "crawl_truncated" not in quality_flags:
            quality_flags.append("crawl_truncated")
        return venue.model_copy(
            update={
                "last_checked_at": as_of,
                "attempts": venue.attempts + 1,
                "crawl_result": CrawlResult.TRUNCATED,
                "last_error": None,
                "blocked_reason": None,
                "http_status": home_response.status,
                "content_hashes": content_hashes,
                "crawl_stats": CrawlStats(html=len(pages), render_ms=0),
                "caps_hit": ["html_pages"],
                "pending_links": pending,
                "quality_flags": quality_flags,
            }
        )

    return venue.model_copy(
        update={
            "last_checked_at": as_of,
            "attempts": venue.attempts + 1,
            "crawl_result": CrawlResult.COMPLETE,
            "last_error": None,
            "blocked_reason": None,
            "http_status": home_response.status,
            "content_hashes": content_hashes,
            "crawl_stats": CrawlStats(html=len(pages), render_ms=0),
            "caps_hit": [],
            "pending_links": [],
        }
    )


def _read_plan_queue(config: Config) -> list[str]:
    path = config.plan_queue_path
    if not path.exists():
        raise SteakScoutError("No crawl queue found; run 'plan' first")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SteakScoutError(f"Invalid crawl queue {path}: {exc}") from exc
    venue_ids = data.get("venue_ids")
    if not isinstance(venue_ids, list):
        raise SteakScoutError("Crawl queue is missing venue_ids")
    return [str(value) for value in venue_ids]


def crawl(
    config: Config,
    *,
    offline: bool,
    refresh: bool,
    as_of: date,
    max_venues: int | None = None,
    max_browser_minutes: int | None = None,
    max_bytes: int | None = None,
) -> int:
    # Browser/byte budgets are applied in later milestones; record the limits.
    started_at = time.perf_counter()
    budget = {
        "max_venues": max_venues,
        "max_browser_minutes": max_browser_minutes,
        "max_bytes": max_bytes,
    }
    venue_ids = _read_plan_queue(config)
    venues = read_venues(config)
    targets = [
        venues[venue_id]
        for venue_id in venue_ids
        if venue_id in venues
        and venues[venue_id].publication_state
        not in {PublicationState.CLOSED, PublicationState.EXCLUDED}
    ]
    if max_venues is not None:
        if max_venues < 0:
            raise SteakScoutError("--max-venues must be non-negative")
        targets = targets[:max_venues]
    if not targets:
        update_run_record(
            config,
            as_of=as_of,
            stage="crawl",
            duration_ms=(time.perf_counter() - started_at) * 1000,
            budget=budget,
        )
        return 0

    transport: FixtureTransport | HttpTransport
    transport = FixtureTransport(config) if offline else HttpTransport(config)
    try:
        for venue in targets:
            updated = _crawl_venue(
                config,
                venue,
                transport,
                refresh=refresh,
                as_of=as_of,
            )
            venues[venue.id] = updated
        write_venues(config, venues.values())
    finally:
        if isinstance(transport, HttpTransport):
            transport.close()
    update_run_record(
        config,
        as_of=as_of,
        stage="crawl",
        duration_ms=(time.perf_counter() - started_at) * 1000,
        budget=budget,
    )
    return len(targets)
