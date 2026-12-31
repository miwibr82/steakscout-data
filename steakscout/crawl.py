from __future__ import annotations

import hashlib
import heapq
import json
import re
import shutil
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Protocol
from urllib.parse import urljoin, urlsplit, urlunsplit

from protego import Protego
from selectolax.lexbor import LexborHTMLParser

from .config import Config
from .errors import OfflineNetworkError, SteakScoutError
from .models import (
    CrawlResult,
    CrawlStats,
    EvidenceStatus,
    PendingLink,
    PublicationState,
    Venue,
)
from .schedule import with_schedule
from .state import read_venues, update_run_record, write_venues

# SPEC §6.1.2: a truncated Venue resumes from pending_links with its caps
# raised 1.5x for that visit. Used in _crawl_venue when pending links exist.
TRUNCATED_RESUME_CAP_FACTOR = 1.5
# _score_link starts every link at 1.0, so a higher score means a priority
# link (specials/menu/day terms). When such a link is disallowed by robots.txt
# and left uninspected, SPEC §8.1.1 sets partial_block.
HIGH_PRIORITY_LINK_SCORE = 1.0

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


class Transport(Protocol):
    is_live: bool

    def get(
        self, url: str, headers: dict[str, str] | None = None
    ) -> PageResponse: ...


class FixtureTransport:
    """Offline transport backed by recorded fixtures/http/responses.json."""

    is_live = False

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

    def get(self, url: str, headers: dict[str, str] | None = None) -> PageResponse:
        del headers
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
        headers_out = {
            str(key).lower(): str(value)
            for key, value in (entry.get("headers") or {}).items()
        }
        return PageResponse(
            status=int(entry.get("status", 200)),
            headers=headers_out,
            body=str(body),
        )


class HttpTransport:
    """Live HTTP transport; never constructed when --offline is set."""

    is_live = True

    def __init__(self, config: Config) -> None:
        import httpx

        self._client = httpx.Client(
            headers={"User-Agent": config.user_agent},
            follow_redirects=True,
            timeout=10.0,
        )

    def get(self, url: str, headers: dict[str, str] | None = None) -> PageResponse:
        response = self._client.get(url, headers=headers)
        final_url = str(response.url)
        if domain_key(final_url) != domain_key(url):
            raise SteakScoutError(
                f"Cross-domain redirect rejected: {url} -> {final_url}"
            )
        return PageResponse(
            status=response.status_code,
            headers={key.lower(): value for key, value in response.headers.items()},
            body=response.text,
        )

    def close(self) -> None:
        self._client.close()


def domain_key(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


class DomainDelay:
    """Minimum delay per domain, shared across every Venue in a crawl run."""

    def __init__(
        self,
        min_delay_seconds: float = 1.0,
        *,
        clock=None,
        sleep=None,
    ) -> None:
        self.min_delay_seconds = float(min_delay_seconds)
        self._clock = clock or (lambda: time.monotonic())
        self._sleep = sleep or (lambda seconds: time.sleep(seconds))
        self._last_request: dict[str, float] = {}

    def wait(self, url: str) -> float:
        key = domain_key(url)
        now = self._clock()
        delay = 0.0
        last = self._last_request.get(key)
        if last is not None:
            if now < last:
                now = last
            elapsed = now - last
            if elapsed < self.min_delay_seconds:
                delay = self.min_delay_seconds - elapsed
                self._sleep(delay)
                now += delay
        self._last_request[key] = now
        return delay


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


def _conditional_headers(cached: PageResponse) -> dict[str, str]:
    headers: dict[str, str] = {}
    etag = cached.headers.get("etag") or cached.headers.get("ETag")
    if etag:
        headers["If-None-Match"] = etag
    modified = cached.headers.get("last-modified") or cached.headers.get(
        "Last-Modified"
    )
    if modified:
        headers["If-Modified-Since"] = modified
    return headers


def _fetch_page(
    config: Config,
    transport: Transport,
    url: str,
    *,
    refresh: bool,
    as_of: date,
    limiter: DomainDelay | None = None,
) -> PageResponse:
    cached = None if refresh else _read_page_cache(config, url)
    if cached is not None and not transport.is_live:
        return cached

    request_headers = _conditional_headers(cached) if cached is not None else {}
    if limiter is not None:
        limiter.wait(url)
    try:
        response = transport.get(url, headers=request_headers or None)
    except OfflineNetworkError:
        if cached is not None and not refresh:
            return cached
        raise

    if response.status == 304 and cached is not None:
        return cached
    _write_page_cache(config, url, response, as_of)
    return response


class RobotsPolicy:
    """Per-run robots.txt cache and enforcement for all Venues in a crawl run."""

    def __init__(
        self,
        transport: Transport,
        config: Config,
        *,
        limiter: DomainDelay,
    ) -> None:
        self._transport = transport
        self._config = config
        self._limiter = limiter
        self._policies: dict[str, tuple[str, object | None]] = {}

    def _origin(self, url: str) -> str:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))

    def _policy_for(self, origin: str) -> tuple[str, object | None]:
        cached = self._policies.get(origin)
        if cached is not None:
            return cached

        robots_url = f"{origin}/robots.txt"
        try:
            self._limiter.wait(robots_url)
            response = self._transport.get(robots_url)
        except OfflineNetworkError:
            raise
        except Exception:
            policy: tuple[str, object | None] = ("allow_all", None)
        else:
            body_lower = response.body.lower()
            if response.status == 200:
                try:
                    policy = ("parser", Protego.parse(response.body))
                except Exception:
                    policy = ("allow_all", None)
            elif response.status == 403 and (
                "accessdenied" in body_lower or "nosuchkey" in body_lower
            ):
                # S3-style robots 403 is "robots unavailable", not a blanket block.
                policy = ("allow_all", None)
            elif response.status in {401, 403}:
                policy = ("block_all", None)
            else:
                policy = ("allow_all", None)
        self._policies[origin] = policy
        return policy

    def allowed(self, url: str) -> bool:
        kind, parser = self._policy_for(self._origin(url))
        if kind == "allow_all":
            return True
        if kind == "block_all":
            return False
        assert parser is not None
        return bool(parser.can_fetch(url, self._config.user_agent))  # type: ignore[attr-defined]

    # NOTE: Protego has no exported parser protocol; the type ignore above is local.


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


def _write_scratch_page(scratch_dir: Path, index: int, body: str) -> None:
    (scratch_dir / f"page-{index}.html").write_text(body, encoding="utf-8")


def _record_page(
    scratch_dir: Path,
    pages: list[dict],
    *,
    url: str,
    label: str,
    response: PageResponse,
) -> None:
    body_sha = hashlib.sha256(response.body.encode("utf-8")).hexdigest()
    _write_scratch_page(scratch_dir, len(pages), response.body)
    pages.append(
        {
            "url": url,
            "label": label,
            "http_status": response.status,
            "sha256": body_sha,
            "body": response.body,
        }
    )


def _cleanup_scratch(scratch_dir: Path) -> None:
    shutil.rmtree(scratch_dir, ignore_errors=True)
    try:
        scratch_dir.parent.rmdir()
    except OSError:
        pass


def _record_failure(
    venue: Venue,
    *,
    as_of: date,
    result: CrawlResult,
    last_error: str | None,
    http_status: int | None = None,
    blocked_reason: str | None = None,
) -> Venue:
    previous_failed = venue.crawl_result in {
        CrawlResult.BLOCKED,
        CrawlResult.ERROR,
    }
    attempts = venue.attempts + 1 if previous_failed else 1
    evidence_status = (
        EvidenceStatus.BLOCKED
        if result == CrawlResult.BLOCKED
        else EvidenceStatus.ERROR
    )
    updated = venue.model_copy(
        update={
            "last_checked_at": as_of,
            "attempts": attempts,
            "crawl_result": result,
            "evidence_status": evidence_status,
            "last_error": last_error,
            "http_status": http_status,
            "blocked_reason": blocked_reason,
        }
    )
    return with_schedule(updated, as_of)


def _crawl_venue(
    config: Config,
    venue: Venue,
    transport: Transport,
    *,
    refresh: bool,
    as_of: date,
    limiter: DomainDelay,
    robots: RobotsPolicy,
) -> Venue:
    homepage = venue.website
    assert homepage is not None  # active Venues always originate with a website
    scratch_dir = config.scratch_root / venue.id
    scratch_dir.mkdir(parents=True, exist_ok=True)
    try:
        if not robots.allowed(homepage):
            return _record_failure(
                venue,
                as_of=as_of,
                result=CrawlResult.BLOCKED,
                last_error=None,
                blocked_reason="robots",
            )

        try:
            home_response = _fetch_page(
                config,
                transport,
                homepage,
                refresh=refresh,
                as_of=as_of,
                limiter=limiter,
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

        status = home_response.status
        if status in {401, 403}:
            return _record_failure(
                venue,
                as_of=as_of,
                result=CrawlResult.BLOCKED,
                last_error=None,
                http_status=status,
                blocked_reason=f"http_{status}",
            )
        if status == 429:
            return _record_failure(
                venue,
                as_of=as_of,
                result=CrawlResult.ERROR,
                last_error="http_429",
                http_status=status,
                blocked_reason="rate_limited",
            )
        if not 200 <= status < 300:
            return _record_failure(
                venue,
                as_of=as_of,
                result=CrawlResult.ERROR,
                last_error=f"http_{status}",
                http_status=status,
            )

        pages: list[dict] = []
        _record_page(
            scratch_dir,
            pages,
            url=homepage,
            label="Home",
            response=home_response,
        )

        queue: list[tuple[float, str, str]] = []
        visited = {homepage}
        # A truncated visit resumes from its pending links first, with a raised
        # per-Venue cap (SPEC §6.1.2).
        pending_links = list(venue.pending_links)
        max_pages = config.max_html_pages
        if pending_links:
            max_pages = max(
                max_pages,
                int(config.max_html_pages * TRUNCATED_RESUME_CAP_FACTOR),
            )
            for pending in pending_links:
                visited.add(pending.url)
        for link_url, anchor, score in _extract_links(
            home_response.body, homepage
        ):
            if link_url not in visited:
                heapq.heappush(queue, (-score, link_url, anchor))
                visited.add(link_url)

        partial_block = False
        while (pending_links or queue) and len(pages) < max_pages:
            if pending_links:
                pending = pending_links.pop(0)
                link_url = pending.url
                anchor = ""
                link_score = pending.score
                link_kind = pending.kind
            else:
                neg_score, link_url, anchor = heapq.heappop(queue)
                link_score = round(-neg_score, 2)
                link_kind = "page"
            if not robots.allowed(link_url):
                if link_score > HIGH_PRIORITY_LINK_SCORE:
                    partial_block = True
                continue
            try:
                response = _fetch_page(
                    config,
                    transport,
                    link_url,
                    refresh=refresh,
                    as_of=as_of,
                    limiter=limiter,
                )
            except OfflineNetworkError:
                raise
            except Exception:
                continue
            if not 200 <= response.status < 300:
                continue
            _record_page(
                scratch_dir,
                pages,
                url=link_url,
                label=derive_label(anchor, link_url),
                response=response,
            )
            for next_url, next_anchor, next_score in _extract_links(
                response.body, link_url
            ):
                if next_url not in visited:
                    heapq.heappush(queue, (-next_score, next_url, next_anchor))
                    visited.add(next_url)

        truncated = bool(pending_links or queue)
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

        quality_flags = [
            flag
            for flag in venue.quality_flags
            if flag not in {"crawl_truncated", "partial_block"}
        ]
        if truncated:
            quality_flags.append("crawl_truncated")
        if partial_block:
            quality_flags.append("partial_block")

        evidence_status = venue.evidence_status
        if evidence_status in {EvidenceStatus.BLOCKED, EvidenceStatus.ERROR}:
            evidence_status = EvidenceStatus.UNKNOWN

        if truncated:
            attempts = (
                venue.attempts + 1
                if venue.crawl_result == CrawlResult.TRUNCATED
                else 1
            )
        else:
            attempts = 1

        common_updates: dict = {
            "last_checked_at": as_of,
            "attempts": attempts,
            "evidence_status": evidence_status,
            "last_error": None,
            "blocked_reason": None,
            "http_status": home_response.status,
            "content_hashes": content_hashes,
            "crawl_stats": CrawlStats(html=len(pages), render_ms=0),
            "quality_flags": quality_flags,
        }

        if truncated:
            pending = [
                PendingLink(
                    url=pending_link.url,
                    kind=pending_link.kind,
                    score=round(pending_link.score, 2),
                )
                for pending_link in pending_links
            ]
            for neg_score, link_url, _anchor in sorted(queue):
                pending.append(
                    PendingLink(
                        url=link_url,
                        kind="page",
                        score=round(-neg_score, 2),
                    )
                )
            pending.sort(key=lambda item: item.score, reverse=True)
            common_updates.update(
                {
                    "crawl_result": CrawlResult.TRUNCATED,
                    "caps_hit": ["html_pages"],
                    "pending_links": pending[:10],
                }
            )
        else:
            common_updates.update(
                {
                    "crawl_result": CrawlResult.COMPLETE,
                    "caps_hit": [],
                    "pending_links": [],
                }
            )

        updated = venue.model_copy(update=common_updates)
        return with_schedule(updated, as_of)
    finally:
        _cleanup_scratch(scratch_dir)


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
    if max_venues is not None and max_venues < 0:
        raise SteakScoutError("--max-venues must be non-negative")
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
    limiter = DomainDelay(config.min_domain_delay_seconds)
    robots = RobotsPolicy(transport, config, limiter=limiter)
    try:
        for venue in targets:
            updated = _crawl_venue(
                config,
                venue,
                transport,
                refresh=refresh,
                as_of=as_of,
                limiter=limiter,
                robots=robots,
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
