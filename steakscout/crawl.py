from __future__ import annotations

import hashlib
import heapq
import json
import math
import re
import shutil
import time
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from protego import Protego
from selectolax.lexbor import LexborHTMLParser, LexborNode

from .assets import (
    REVIEW_OCR_FAILED,
    REVIEW_PDF_UNREADABLE,
    OcrOverride,
    process_image,
    process_pdf,
)
from .config import Config
from .errors import OfflineNetworkError, SteakScoutError
from .menu import (
    extract_specials_from_html,
    extract_specials_from_text,
    has_steak_subject,
)
from .models import (
    CrawlResult,
    CrawlStats,
    EvidenceStatus,
    MenuLink,
    PendingLink,
    PublicationState,
    SourceKind,
    Venue,
)
from .render import Renderer, escalation_reason, has_min_free_disk, visible_text
from .schedule import with_schedule
from .state import read_venues, update_run_record, write_venues

# SPEC §6.1.2: a truncated Venue resumes from pending_links with its caps
# raised 1.5x for that visit. Used in _crawl_venue when pending links exist.
TRUNCATED_RESUME_CAP_FACTOR = 1.5

# SPEC §6.1.2 frontier priorities. Scores sit in 10-point bands so a higher
# priority always outranks a lower one, while relevance breaks ties within a
# band. Rejected links score 0.0 and never enter the frontier.
PRIORITY_SCORES: dict[str, float] = {
    "P0": 40.0,
    "P1": 30.0,
    "P2": 20.0,
    "P3": 10.0,
}
# Any P0-P2 link disallowed by robots.txt marks partial_block (SPEC §8.1.1).
HIGH_PRIORITY_LINK_SCORE = PRIORITY_SCORES["P2"]

# SPEC §6.1.2 "Never" paths: access/account/policy/careers/order/booking and
# other-location paths. Booking platforms are never scraped (SPEC §7.4).
NEVER_PATH_TOKENS = frozenset(
    {
        "privacy",
        "terms",
        "tos",
        "login",
        "signin",
        "auth",
        "oauth",
        "authenticate",
        "sign-in",
        "logout",
        "register",
        "account",
        "cart",
        "checkout",
        "order",
        "orders",
        "ordering",
        "careers",
        "career",
        "jobs",
        "job",
        "wp-admin",
        "locations",
        "location",
        "branches",
        "branch",
        "stores",
        "booking",
        "bookings",
        "book",
        "reserve",
        "reservation",
        "reservations",
        "social",
        "socials",
        "facebook",
        "instagram",
        "twitter",
        "tiktok",
        "youtube",
        "linkedin",
        "pinterest",
        "linktree",
        "threads",
    }
)
NEVER_ANCHOR_PHRASES = (
    "privacy",
    "terms",
    "terms and conditions",
    "login",
    "log in",
    "sign in",
    "signin",
    "register",
    "my account",
    "account",
    "cart",
    "checkout",
    "order",
    "order online",
    "order now",
    "careers",
    "jobs",
    "other locations",
    "locations",
    "location",
    "view location",
    "book",
    "book a table",
    "book now",
    "booking",
    "reserve",
    "reservations",
    "facebook",
    "instagram",
    "twitter",
    "tiktok",
    "youtube",
    "linkedin",
    "pinterest",
    "linktree",
    "threads",
)
SOCIAL_HOSTS = frozenset(
    {
        "facebook.com",
        "instagram.com",
        "twitter.com",
        "x.com",
        "tiktok.com",
        "youtube.com",
        "linkedin.com",
        "pinterest.com",
        "linktr.ee",
        "threads.net",
    }
)

PDF_SUFFIXES = (".pdf",)
IMAGE_SUFFIXES = (
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".webp",
    ".svg",
    ".bmp",
    ".avif",
)
OTHER_ASSET_SUFFIXES = (
    ".css",
    ".js",
    ".mjs",
    ".json",
    ".xml",
    ".zip",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ico",
    ".mp3",
    ".mp4",
    ".mov",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
)

SPECIAL_TERMS = (
    "steak",
    "special",
    "specials",
    "deal",
    "deals",
    "offer",
    "offers",
    "whats on",
    "what's on",
    "events",
    "event",
    "nightly",
    "daily",
    "weekly",
    "night",
)
DAY_TERMS = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
    "mon",
    "tue",
    "tues",
    "wed",
    "weds",
    "thu",
    "thur",
    "thurs",
    "fri",
    "sat",
    "sun",
)
MENU_TERMS = (
    "menu",
    "menus",
    "dining",
    "food",
    "bistro",
    "sports bar",
    "sports-bar",
    "sportsbar",
    "lunch",
    "dinner",
    "mains",
)
HOURS_TERMS = (
    "hours",
    "opening hours",
    "trading hours",
    "opening times",
    "trading times",
    "opening-hours",
    "trading-hours",
)
NEGATIVE_TERMS = (
    "drinks",
    "drink",
    "wine",
    "wines",
    "beer",
    "beers",
    "cocktail",
    "cocktails",
    "dessert",
    "desserts",
    "kids",
    "kid",
    "gallery",
    "functions",
    "function",
    "weddings",
    "wedding",
    "shop",
    "news",
    "blog",
    "blogs",
)
IMAGE_SKIP_TERMS = (
    "icon",
    "icons",
    "logo",
    "logos",
    "favicon",
    "hero",
    "banner",
    "decor",
    "decoration",
    "decorative",
    "sprite",
    "spacer",
    "placeholder",
    "avatar",
    "background",
    "pattern",
    "texture",
    "divider",
    "arrow",
    "button",
    "social",
    "payment",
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
    content: bytes | None = None
    metadata: dict | None = None

    def raw_bytes(self) -> bytes:
        if self.content is not None:
            return self.content
        return self.body.encode("utf-8", errors="surrogateescape")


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
        content: bytes | None = None
        body: str
        if "body_base64" in entry:
            import base64

            content = base64.b64decode(str(entry["body_base64"]))
            body = content.decode("utf-8", errors="replace")
        else:
            body_value = entry.get("body")
            if body_value is None:
                body_file = entry.get("body_file")
                if body_file is None:
                    body = ""
                else:
                    fixture_path = self.config.http_fixture.parent / body_file
                    binary = bool(entry.get("binary")) or fixture_path.suffix.lower() in {
                        ".pdf",
                        ".jpg",
                        ".jpeg",
                        ".png",
                        ".gif",
                        ".webp",
                        ".bmp",
                    }
                    if binary:
                        content = fixture_path.read_bytes()
                        body = content.decode("utf-8", errors="replace")
                    else:
                        body = fixture_path.read_text(
                            encoding=entry.get("encoding", "utf-8")
                        )
            else:
                body = str(body_value)
        headers_out = {
            str(key).lower(): str(value)
            for key, value in (entry.get("headers") or {}).items()
        }
        return PageResponse(
            status=int(entry.get("status", 200)),
            headers=headers_out,
            body=str(body),
            content=content,
            metadata=entry,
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
            content=response.content,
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
    is_binary = link_kind(url) in {"pdf", "image"} or str(
        response.headers.get("content-type", "")
    ).lower().startswith(("application/pdf", "image/"))
    if not is_binary:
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


def _normalise_text(value: str) -> str:
    value = value.lower().replace("'", "").replace("\u2019", "")
    return re.sub(r"[^a-z0-9]+", " ", value).strip()


def _has_term(text: str, terms: tuple[str, ...]) -> bool:
    form = _normalise_text(text)
    if not form:
        return False
    padded = f" {form} "
    compact = form.replace(" ", "")
    for term in terms:
        normalised = _normalise_text(term)
        if not normalised:
            continue
        if f" {normalised} " in padded:
            return True
        if len(normalised) >= 5 and normalised.replace(" ", "") in compact:
            return True
    return False


def _has_any_phrase(text: str, phrases: tuple[str, ...]) -> bool:
    """Strict whole-word/phrase match for never-priority anchors."""
    form = _normalise_text(text)
    if not form:
        return False
    padded = f" {form} "
    return any(
        f" {_normalise_text(phrase)} " in padded
        for phrase in phrases
        if _normalise_text(phrase)
    )


def _path_tokens(path: str) -> set[str]:
    decoded = unquote(path).lower()
    return {token for token in re.split(r"[/._\-\s]+", decoded) if token}


def _is_never_link(path: str, anchor: str) -> bool:
    decoded = unquote(path).lower()
    if "wp-admin" in decoded:
        return True
    if _path_tokens(path) & NEVER_PATH_TOKENS:
        return True
    if _has_any_phrase(anchor, NEVER_ANCHOR_PHRASES):
        return True
    return False


def link_kind(url: str) -> str:
    """Return the frontier kind for a URL: page, pdf, image, or other asset."""
    path = unquote(urlsplit(url).path).lower()
    if path.endswith(PDF_SUFFIXES):
        return "pdf"
    if path.endswith(IMAGE_SUFFIXES):
        return "image"
    if path.endswith(OTHER_ASSET_SUFFIXES):
        return "asset"
    return "page"


def link_priority(
    url: str,
    anchor: str = "",
    *,
    page_url: str = "",
    page_context: str = "",
    nearby: str = "",
) -> str | None:
    """Classify a same-domain link into P0-P3, or None for a never-fetch link.

    Scoring combines anchor text, URL path/query and surrounding/page context.
    """
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        return None
    path = unquote(parsed.path or "/")
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host in SOCIAL_HOSTS:
        return None
    if _is_never_link(path, anchor):
        return None
    is_contact = bool(_path_tokens(path) & {"contact", "contacts"}) or _has_any_phrase(
        anchor, ("contact", "contacts")
    )
    if is_contact and not _has_term(f"{path} {anchor} {nearby}", HOURS_TERMS):
        return None

    kind = link_kind(url)
    if kind == "asset":
        return None

    hay = f"{path} {unquote(parsed.query)} {anchor} {nearby}"
    source_path = unquote(urlsplit(page_url).path) if page_url else ""
    source_context = f"{source_path} {page_context}"

    if kind in {"pdf", "image"}:
        if kind == "image" and _has_term(f"{hay} {source_path}", IMAGE_SKIP_TERMS):
            return None
        asset_context = f"{hay} {source_context}"
        has_special = _has_term(asset_context, SPECIAL_TERMS) or _has_term(
            asset_context, DAY_TERMS
        )
        has_menu = _has_term(asset_context, MENU_TERMS)
        if not (has_special or has_menu):
            return None
        return "P1" if has_special else "P2"

    if path.strip("/") == "":
        return "P0"
    if _negative_term_count(f"{path} {anchor}"):
        return "P3"
    if _has_term(hay, HOURS_TERMS):
        return "P0"
    if _has_term(hay, SPECIAL_TERMS) or _has_term(hay, DAY_TERMS):
        return "P1"
    if _has_term(hay, MENU_TERMS):
        return "P2"
    context_priority = _context_priority(page_context)
    if context_priority is not None:
        return context_priority
    return "P3"


def _negative_term_count(text: str) -> int:
    padded = f" {_normalise_text(text)} "
    return sum(
        1
        for term in NEGATIVE_TERMS
        if f" {_normalise_text(term)} " in padded
    )


def _context_priority(context: str) -> str | None:
    if not context:
        return None
    if _has_term(context, HOURS_TERMS):
        return "P0"
    if _has_term(context, SPECIAL_TERMS) or _has_term(context, DAY_TERMS):
        return "P1"
    if _has_term(context, MENU_TERMS):
        return "P2"
    return None


def priority_for_score(score: float) -> str:
    if score >= PRIORITY_SCORES["P0"]:
        return "P0"
    if score >= PRIORITY_SCORES["P1"]:
        return "P1"
    if score >= PRIORITY_SCORES["P2"]:
        return "P2"
    return "P3"


def _score_link(
    url: str,
    anchor: str,
    *,
    page_url: str = "",
    page_context: str = "",
    nearby: str = "",
) -> float:
    priority = link_priority(
        url,
        anchor,
        page_url=page_url,
        page_context=page_context,
        nearby=nearby,
    )
    if priority is None:
        return 0.0
    parsed = urlsplit(url)
    if link_kind(url) in {"pdf", "image"}:
        # Asset relevance also comes from the page on which it was linked.
        source_path = unquote(urlsplit(page_url).path) if page_url else ""
        hay = (
            f"{unquote(parsed.path)} {unquote(parsed.query)} {anchor} "
            f"{nearby} {source_path} {page_context}"
        )
    else:
        hay = f"{unquote(parsed.path)} {unquote(parsed.query)} {anchor} {nearby}"
    positive_groups = (
        SPECIAL_TERMS,
        DAY_TERMS,
        MENU_TERMS,
        HOURS_TERMS,
        ("opening", "trading", "contact"),
    )
    positives = sum(1 for group in positive_groups if _has_term(hay, group))
    if page_context:
        positives += sum(
            1 for group in positive_groups if _has_term(page_context, group)
        )
    negatives = _negative_term_count(hay)
    bonus = max(0.0, min(9.0, positives * 0.75 - negatives * 1.25))
    return PRIORITY_SCORES[priority] + bonus


def _nearby_context(node: object, anchor: str) -> str:
    """Short surrounding text used for anchor-adjacent scoring (SPEC §6.1.2)."""
    allowed_tags = {"li", "p", "td", "th", "dd", "dt", "figcaption", "span", "div", "section"}
    parts: list[str] = []
    try:
        prev = getattr(node, "prev", None)
        if prev is not None:
            prev_tag = (getattr(prev, "tag", "") or "").lower()
            if prev_tag and prev_tag not in {"script", "style", "a", "button", "nav"}:
                previous_text = prev.text(separator=" ", strip=True) or ""
                if previous_text:
                    parts.append(previous_text[:160])
    except Exception:
        pass
    try:
        parent = getattr(node, "parent", None)
        if parent is not None:
            parent_tag = (getattr(parent, "tag", "") or "").lower()
            if parent_tag in allowed_tags:
                # Only use a container's text when this is its sole link.
                try:
                    link_count = len(parent.css("a"))
                except Exception:
                    link_count = 1
                if link_count <= 1:
                    parent_text = parent.text(separator=" ", strip=True) or ""
                    if parent_text:
                        parts.append(parent_text[:240])
    except Exception:
        pass
    context = _clean_text(" ".join(parts))
    if anchor and context:
        # Drop a duplicated anchor from the surrounding text.
        context = context.replace(anchor, " ", 1)
    return _clean_text(context)[:240]


def _parse_dimension(value: str | None) -> int | None:
    if not value:
        return None
    match = re.match(r"\s*(\d+)", value)
    return int(match.group(1)) if match else None


def _is_tiny_image(node: LexborNode) -> bool:
    attrs = getattr(node, "attributes", {}) or {}
    width = _parse_dimension(attrs.get("width"))
    height = _parse_dimension(attrs.get("height"))
    if width is not None and width < 300:
        return True
    if height is not None and height < 300:
        return True
    return False


def _extract_links(
    html: str, base_url: str, *, page_context: str = ""
) -> list[tuple[str, str, float]]:
    tree = LexborHTMLParser(html)
    base_host = urlsplit(base_url).hostname or ""
    title_node = tree.css_first("title")
    title = _clean_text(title_node.text(strip=True)) if title_node else ""
    heading_node = tree.css_first("h1")
    heading = _clean_text(heading_node.text(strip=True)) if heading_node else ""
    # Headings describe the page's purpose more reliably than a site-wide
    # <title>, so use the title only when no heading exists.
    context = _clean_text(f"{page_context} {heading or title}")[:240]
    seen: set[str] = set()
    links: list[tuple[str, str, float]] = []

    candidates: list[tuple[LexborNode, str, str]] = []
    for node in tree.css("a[href]"):
        candidates.append((node, "href", ""))
    for node in tree.css("img[src]"):
        if _is_tiny_image(node):
            continue
        attrs = node.attributes or {}
        alt = _clean_text(str(attrs.get("alt") or attrs.get("title") or ""))
        candidates.append((node, "src", alt))

    for node, attr, fallback_anchor in candidates:
        href = (node.attributes.get(attr) or "").strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:", "data:")):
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
        if host.removeprefix("www.") in SOCIAL_HOSTS:
            continue
        clean_url = urlunsplit(
            (parsed.scheme, parsed.netloc, parsed.path or "/", parsed.query, "")
        )
        if clean_url == base_url:
            continue
        anchor = fallback_anchor or _clean_text(node.text(strip=True))
        nearby = _nearby_context(node, anchor)
        priority = link_priority(
            clean_url,
            anchor,
            page_url=base_url,
            page_context=context,
            nearby=nearby,
        )
        if priority is None:
            continue
        if clean_url in seen:
            continue
        seen.add(clean_url)
        score = _score_link(
            clean_url,
            anchor,
            page_url=base_url,
            page_context=context,
            nearby=nearby,
        )
        links.append((clean_url, anchor, score))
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
    source_kind: str = "static_html",
) -> None:
    body_sha = hashlib.sha256(response.body.encode("utf-8")).hexdigest()
    _write_scratch_page(scratch_dir, len(pages), response.body)
    pages.append(
        {
            "url": url,
            "label": label,
            "http_status": response.status,
            "sha256": body_sha,
            "source_kind": source_kind,
            "body": response.body,
        }
    )


def _record_rendered_page(
    scratch_dir: Path,
    pages: list[dict],
    *,
    url: str,
    label: str,
    html: str,
    renderer_version: str,
    http_status: int = 200,
) -> None:
    """Record a rendered DOM in place of the static page for the same URL."""
    body_sha = hashlib.sha256(html.encode("utf-8")).hexdigest()
    entry = {
        "url": url,
        "label": label,
        "http_status": http_status,
        "sha256": body_sha,
        "source_kind": "browser",
        "renderer_version": renderer_version,
    }
    existing = next(
        (index for index, page in enumerate(pages) if page.get("url") == url),
        None,
    )
    index = existing if existing is not None else len(pages)
    _write_scratch_page(scratch_dir, index, html)
    if existing is not None:
        pages[existing] = entry
    else:
        pages.append(entry)


@dataclass
class _RenderCandidate:
    url: str
    label: str
    anchor: str
    kind: str
    score: float
    reason: str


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
            "crawl_stats": CrawlStats(),
            "caps_hit": [],
            "pending_links": [],
            "quality_flags": [
                flag
                for flag in venue.quality_flags
                if flag != "crawl_truncated"
            ],
            "review_reasons": [
                reason
                for reason in venue.review_reasons
                if reason
                not in {REVIEW_PDF_UNREADABLE, REVIEW_OCR_FAILED}
            ],
        }
    )
    return with_schedule(updated, as_of)


@dataclass(frozen=True)
class _VenueCaps:
    html: int
    pdfs: int
    ocr_pages: int
    images: int
    html_bytes: int
    pdf_bytes: int
    image_bytes: int
    render_ms: int


def _venue_caps(config: Config, *, resume: bool) -> _VenueCaps:
    factor = TRUNCATED_RESUME_CAP_FACTOR if resume else 1.0

    def scaled(value: int) -> int:
        return int(math.ceil(value * factor))

    return _VenueCaps(
        html=scaled(config.max_html_pages),
        pdfs=scaled(config.max_pdfs),
        ocr_pages=scaled(config.max_ocr_pages),
        images=scaled(config.max_images),
        html_bytes=scaled(config.max_html_bytes),
        pdf_bytes=scaled(config.max_pdf_bytes),
        image_bytes=scaled(config.max_image_bytes),
        render_ms=scaled(config.max_render_ms),
    )


@dataclass
class _FrontierItem:
    url: str
    anchor: str
    kind: str
    priority: str
    score: float


_LINK_KINDS = {"page", "pdf", "image"}


def _normalise_kind(kind: str | None, url: str) -> str:
    if kind in _LINK_KINDS:
        return kind
    resolved = link_kind(url)
    return resolved if resolved in _LINK_KINDS else "page"


def _frontier_item(
    url: str, anchor: str, score: float, *, kind: str | None = None
) -> _FrontierItem:
    return _FrontierItem(
        url=url,
        anchor=anchor,
        kind=_normalise_kind(kind, url),
        priority=priority_for_score(score),
        score=score,
    )


@dataclass
class _RunBudget:
    max_bytes: int | None = None
    max_browser_minutes: int | None = None
    bytes_used: int = 0
    browser_ms: int = 0
    exhausted: bool = False

    def record_elapsed(self, started: float) -> None:
        self.browser_ms += round((time.perf_counter() - started) * 1000)


def _response_size(response: PageResponse) -> int:
    actual = len(response.raw_bytes())
    header_size = 0
    for key, value in response.headers.items():
        if key.lower() == "content-length":
            try:
                header_size = int(str(value).strip())
            except ValueError:
                header_size = 0
            break
    return max(actual, header_size)


def _is_menu_link(url: str, anchor: str, priority: str) -> bool:
    if priority == "P2":
        return True
    path = unquote(urlsplit(url).path)
    return _has_term(f"{path} {anchor}", MENU_TERMS)


def _page_has_steak_item(
    html: str, url: str, anchor: str, page_context: str
) -> bool:
    """Detect menu-steak evidence during a crawl (conservative, menu pages only)."""
    path = unquote(urlsplit(url).path)
    page_hay = f"{path} {anchor} {page_context}"
    if not _has_term(page_hay, MENU_TERMS):
        return False
    tree = LexborHTMLParser(html)
    body = tree.body or tree.root
    if body is None:
        return False
    text = body.text(separator="\n", strip=True) or ""
    for raw_line in text.splitlines():
        line = _clean_text(raw_line)
        if not line or not has_steak_subject(line):
            continue
        if re.search(r"\$\s?\d", line) or len(line) <= 80:
            return True
    return False


def _is_soft_404(html: str) -> bool:
    lowered = html.lower()
    return bool(
        re.search(
            r"<title[^>]*>[^<]*(?:404|page\s+not\s+found|not\s+found)[^<]*</title>",
            lowered,
        )
        or re.search(
            r"<h1[^>]*>[^<]*(?:404|page\s+not\s+found|not\s+found)[^<]*</h1>",
            lowered,
        )
    )


_PDF_TEXT_OP = re.compile(rb"\b(?:Tj|TJ)\b")
_PDF_PAGE_MARKER = re.compile(rb"/Type\s*/Page(?!s)")


def _pdf_ocr_page_count(body: str) -> int:
    """Approximate scanned-page count for PDFs; text-layer pages are free."""
    data = body.encode("utf-8", errors="ignore")
    if b"%PDF" not in data[:2048]:
        return 0
    markers = list(_PDF_PAGE_MARKER.finditer(data))
    if markers:
        scanned = 0
        for index, marker in enumerate(markers):
            end = markers[index + 1].start() if index + 1 < len(markers) else len(data)
            page_chunk = data[marker.start() : min(end, marker.start() + 4096)]
            if not _PDF_TEXT_OP.search(page_chunk):
                scanned += 1
        return scanned
    if _PDF_TEXT_OP.search(data):
        return 0
    counts = [int(value) for value in re.findall(rb"/Count\s+(\d+)", data)]
    pages = max(counts) if counts else 1
    return max(1, pages)


def _unique_menu_labels(links: list[MenuLink]) -> list[MenuLink]:
    used: set[str] = set()
    result: list[MenuLink] = []
    for link in links:
        label = link.label
        if label in used:
            number = 2
            while True:
                suffix = f" ({number})"
                candidate = f"{label[: 40 - len(suffix)]}{suffix}"
                if candidate not in used:
                    label = candidate
                    break
                number += 1
        used.add(label)
        result.append(link if label == link.label else link.model_copy(update={"label": label}))
    return result


def _ocr_override_from_metadata(
    metadata: dict | None, kind: str
) -> OcrOverride | None:
    """Build a recorded-fixture OCR override for offline tests.

    Supports ``ocr_text`` (standalone image or single PDF page) and
    ``ocr_pages`` (dict keyed by page number, or a candidate-ordered list) on
    a recorded HTTP response entry. Live runs use the Tesseract subprocess.
    """
    if not isinstance(metadata, dict):
        return None
    pages = metadata.get("ocr_pages")
    single = metadata.get("ocr_text")

    if kind == "image":
        if single is not None:
            text = str(single)

            def _image_override(_page: int | None, _index: int) -> str | None:
                return text

            return _image_override
        if isinstance(pages, list) and pages:
            text = str(pages[0])

            def _image_list_override(_page: int | None, _index: int) -> str | None:
                return text

            return _image_list_override
        return None

    if isinstance(pages, dict):
        mapping = {
            int(key): str(value)
            for key, value in pages.items()
            if str(key).lstrip("-").isdigit()
        }

        def _dict_override(page: int | None, _index: int) -> str | None:
            if page is None:
                return None
            value = mapping.get(page)
            if value is None:
                value = mapping.get(page - 1)
            return value

        return _dict_override
    if isinstance(pages, list):
        values = [str(value) for value in pages]

        def _list_override(page: int | None, index: int) -> str | None:
            if index < len(values):
                return values[index]
            return None

        return _list_override
    if single is not None:
        text = str(single)

        def _single_override(_page: int | None, _index: int) -> str | None:
            return text

        return _single_override
    return None


def _assets_evidence(
    pages: list,
    *,
    url: str,
    label: str,
    kind: str,
    as_of: date,
) -> tuple[bool, bool]:
    """Return (has_steak_night_special, has_steak_item) for asset pages."""
    source_kind: SourceKind = "pdf" if kind == "pdf" else "image_ocr"
    has_special = False
    has_item = False
    for page in pages:
        text = page.text
        if not text.strip():
            continue
        page_number = page.page_number if kind == "pdf" else None
        if extract_specials_from_text(
            text,
            source_url=url,
            source_label=label,
            source_kind=source_kind,
            verified_at=as_of,
            page_number=page_number,
        ):
            has_special = True
        if any(
            has_steak_subject(line)
            for line in text.splitlines()
            if line.strip()
        ):
            has_item = True
    return has_special, has_item


def _hours_item_haystack(item: _FrontierItem) -> str:
    return f"{unquote(urlsplit(item.url).path)} {item.anchor}"


def _is_hours_item(item: _FrontierItem) -> bool:
    return item.kind == "page" and (
        item.priority == "P0"
        or _has_term(_hours_item_haystack(item), HOURS_TERMS)
    )


def _pop_hours_candidate(
    pending_items: list[_FrontierItem],
    pending_urls: set[str],
    queue: list[tuple[float, str, int, _FrontierItem]],
    queued: dict[str, _FrontierItem],
) -> _FrontierItem | None:
    for index, item in enumerate(pending_items):
        if _is_hours_item(item):
            pending_urls.discard(item.url)
            return pending_items.pop(index)
    for index, entry in enumerate(queue):
        item = entry[3]
        if queued.get(item.url) is not item:
            continue
        if _is_hours_item(item):
            queue.pop(index)
            heapq.heapify(queue)
            del queued[item.url]
            return item
    return None


def _crawl_venue(
    config: Config,
    venue: Venue,
    transport: Transport,
    *,
    refresh: bool,
    as_of: date,
    limiter: DomainDelay,
    robots: RobotsPolicy,
    renderer: Renderer | None = None,
    run_budget: _RunBudget | None = None,
) -> Venue:
    homepage = venue.website
    assert homepage is not None  # active Venues always originate with a website
    scratch_dir = config.scratch_root / venue.id
    scratch_dir.mkdir(parents=True, exist_ok=True)
    visit_started = time.perf_counter()
    run_budget = run_budget or _RunBudget()
    caps = _venue_caps(config, resume=bool(venue.pending_links))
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

        run_budget.record_elapsed(visit_started)
        last_tick = time.perf_counter()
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
        assets: list[dict] = []
        stats_html = 0
        stats_pdfs = 0
        stats_ocr_pages = 0
        stats_images = 0
        asset_review_reasons: set[str] = set()
        caps_hit: list[str] = []
        render_attempted = False
        static_content_seen = False
        render_candidate: _RenderCandidate | None = None
        render_failure: str | None = None

        def add_cap(name: str) -> None:
            if name not in caps_hit:
                caps_hit.append(name)

        def note_render_candidate(
            item: _FrontierItem,
            *,
            label: str,
            html: str,
            has_specials: bool,
            has_steak_item: bool,
        ) -> None:
            nonlocal render_candidate
            if render_attempted or has_specials:
                return
            reason = escalation_reason(
                html,
                has_specials=has_specials,
                has_steak_item=has_steak_item,
            )
            if reason is None:
                return
            candidate = _RenderCandidate(
                url=item.url,
                label=label,
                anchor=item.anchor,
                kind=item.kind,
                score=item.score,
                reason=reason,
            )
            if render_candidate is None or (
                candidate.score,
                candidate.reason == "js_rendered",
            ) > (
                render_candidate.score,
                render_candidate.reason == "js_rendered",
            ):
                render_candidate = candidate

        menu_links: dict[str, MenuLink] = {link.url: link for link in venue.menu_urls}
        pdf_links: dict[str, MenuLink] = {link.url: link for link in venue.pdf_menu_urls}
        link_failures: dict[str, int] = dict(venue.link_failures)
        resuming = bool(venue.pending_links)
        previously_inspected = {
            key
            for key in venue.content_hashes
            if key != "homepage"
        }

        def mark_link_failed(item: _FrontierItem, *, status: int | None) -> None:
            url = item.url
            tracked = (
                url in menu_links
                or url in pdf_links
                or item.kind == "pdf"
                or (
                    item.kind == "page"
                    and _is_menu_link(url, item.anchor, item.priority)
                )
            )
            if not tracked:
                return
            failures = link_failures.get(url, 0) + 1
            link_failures[url] = failures
            target = pdf_links if (item.kind == "pdf" or url in pdf_links) else menu_links
            existing = target.get(url)
            label = (
                existing.label
                if existing is not None
                else derive_label(item.anchor, url, default="Menu")
            )
            target[url] = MenuLink(
                url=url,
                label=label,
                has_steak=existing.has_steak if existing is not None else False,
                http_status=status,
                last_verified_at=(
                    existing.last_verified_at if existing is not None else as_of
                ),
            )
            if failures >= 2:
                # Keep the count as a dropped-link marker so re-discovering
                # the dead URL does not resurrect it until a fetch succeeds.
                target.pop(url, None)

        def mark_link_success(
            item: _FrontierItem, response: PageResponse, *, has_steak: bool = False
        ) -> None:
            url = item.url
            link_failures.pop(url, None)
            if item.kind == "pdf" or url in pdf_links:
                existing = pdf_links.get(url)
                label = derive_label(
                    item.anchor, url, existing.label if existing else "Menu"
                )
                pdf_links[url] = MenuLink(
                    url=url,
                    label=label,
                    has_steak=existing.has_steak if existing else False,
                    http_status=response.status,
                    last_verified_at=as_of,
                )
                return
            if item.kind == "page" and (
                url in menu_links
                or _is_menu_link(url, item.anchor, item.priority)
            ):
                existing = menu_links.get(url)
                label = derive_label(
                    item.anchor, url, existing.label if existing else "Menu"
                )
                menu_links[url] = MenuLink(
                    url=url,
                    label=label,
                    has_steak=has_steak,
                    http_status=response.status,
                    last_verified_at=as_of,
                )

        queue: list[tuple[float, str, int, _FrontierItem]] = []
        counter = [0]

        def push_item(item: _FrontierItem) -> None:
            heapq.heappush(
                queue, (-item.score, item.url, counter[0], item)
            )
            counter[0] += 1

        visited: set[str] = {homepage}
        queued: dict[str, _FrontierItem] = {}
        pending_items: list[_FrontierItem] = []
        pending_urls: set[str] = set()
        remaining_items: list[_FrontierItem] = []
        partial_block = False
        steak_night_found = False
        general_found = False
        stopped_by_cap = False
        hours_captured = False
        home_capped = False
        home_size = _response_size(home_response)

        if home_size > caps.html_bytes:
            add_cap("html_bytes")
            home_capped = True
        elif (
            run_budget.max_bytes is not None
            and run_budget.bytes_used + home_size > run_budget.max_bytes
        ):
            add_cap("bytes")
            run_budget.exhausted = True
            home_capped = True

        if not home_capped:
            if visible_text(home_response.body):
                static_content_seen = True
            _record_page(
                scratch_dir,
                pages,
                url=homepage,
                label="Home",
                response=home_response,
            )
            stats_html += 1
            run_budget.bytes_used += home_size

            home_specials = extract_specials_from_html(
                home_response.body,
                source_url=homepage,
                source_label="Home",
                source_kind="static_html",
                verified_at=as_of,
            )
            home_general = False
            if home_specials:
                steak_night_found = True
            elif _page_has_steak_item(home_response.body, homepage, "", "Home"):
                home_general = True
                general_found = True
            note_render_candidate(
                _frontier_item(
                    homepage, "Home", PRIORITY_SCORES["P0"], kind="page"
                ),
                label="Home",
                html=home_response.body,
                has_specials=bool(home_specials),
                has_steak_item=home_general,
            )

            # Resume from saved pending links first (SPEC ?6.1.2).
            for pending_link in venue.pending_links:
                if pending_link.url == homepage:
                    continue
                kind = _normalise_kind(pending_link.kind, pending_link.url)
                score = float(pending_link.score)
                if score <= 0:
                    score = _score_link(pending_link.url, "")
                if pending_link.url in pending_urls:
                    continue
                pending_items.append(
                    _frontier_item(pending_link.url, "", score, kind=kind)
                )
                pending_urls.add(pending_link.url)
                visited.add(pending_link.url)
            pending_items.sort(key=lambda item: -item.score)

            def enqueue_discovered(
                link_url: str,
                link_anchor: str,
                link_score: float,
                *,
                kind: str | None = None,
            ) -> None:
                if resuming and link_url in previously_inspected:
                    return
                if link_url in pending_urls:
                    for index, pending_existing in enumerate(pending_items):
                        if pending_existing.url != link_url:
                            continue
                        if link_score > pending_existing.score:
                            pending_items[index] = _frontier_item(
                                link_url,
                                link_anchor or pending_existing.anchor,
                                link_score,
                                kind=pending_existing.kind,
                            )
                            pending_items.sort(key=lambda item: -item.score)
                        elif link_anchor and not pending_existing.anchor:
                            pending_existing.anchor = link_anchor
                        return
                existing = queued.get(link_url)
                if existing is not None:
                    # Re-score queued links when a fetched page offers a
                    # stronger anchor/context signal (SPEC ?6.1.2).
                    if link_score > existing.score:
                        updated = _frontier_item(
                            link_url,
                            link_anchor or existing.anchor,
                            link_score,
                            kind=kind or existing.kind,
                        )
                        queued[link_url] = updated
                        push_item(updated)
                    elif link_anchor and not existing.anchor:
                        existing.anchor = link_anchor
                    return
                if link_url in visited:
                    return
                visited.add(link_url)
                item = _frontier_item(
                    link_url, link_anchor, link_score, kind=kind
                )
                queued[link_url] = item
                push_item(item)

            def pop_queued() -> _FrontierItem | None:
                while queue:
                    candidate = heapq.heappop(queue)[3]
                    if queued.get(candidate.url) is candidate:
                        del queued[candidate.url]
                        return candidate
                return None

            for link_url, link_anchor, link_score in _extract_links(
                home_response.body, homepage, page_context="Home"
            ):
                enqueue_discovered(link_url, link_anchor, link_score)

            # Existing menu/PDF links are re-checked on every visit (SPEC ?7.4).
            for stored_link in list(menu_links.values()) + list(pdf_links.values()):
                stored_url = stored_link.url
                kind = (
                    "pdf"
                    if stored_url in pdf_links
                    else _normalise_kind(None, stored_url)
                )
                computed = _score_link(stored_url, stored_link.label)
                score = max(computed, PRIORITY_SCORES["P2"])
                enqueue_discovered(
                    stored_url, stored_link.label, score, kind=kind
                )

            # One static/frontier pass, then the single optional browser
            # escalation pass when a static trigger fired (SPEC ?6.2).
            while True:
                while True:
                    run_budget.record_elapsed(last_tick)
                    last_tick = time.perf_counter()
                    if steak_night_found:
                        if hours_captured:
                            break
                        hours_item = _pop_hours_candidate(
                            pending_items, pending_urls, queue, queued
                        )
                        if hours_item is None:
                            break
                        item = hours_item
                    elif pending_items:
                        item = pending_items.pop(0)
                        pending_urls.discard(item.url)
                    else:
                        popped = pop_queued()
                        if popped is None:
                            break
                        item = popped

                    cap_name: str | None = None
                    if item.kind == "page" and stats_html >= caps.html:
                        cap_name = "html_pages"
                    elif item.kind == "pdf" and stats_pdfs >= caps.pdfs:
                        cap_name = "pdfs"
                    elif item.kind == "image" and stats_images >= caps.images:
                        cap_name = "images"
                    if (
                        cap_name is None
                        and (time.perf_counter() - visit_started) * 1000
                        >= caps.render_ms
                    ):
                        cap_name = "render_ms"
                    if (
                        cap_name is None
                        and run_budget.max_browser_minutes is not None
                        and run_budget.browser_ms
                        >= run_budget.max_browser_minutes * 60_000
                    ):
                        cap_name = "browser_minutes"
                        run_budget.exhausted = True
                    if (
                        cap_name is None
                        and run_budget.max_bytes is not None
                        and run_budget.bytes_used >= run_budget.max_bytes
                    ):
                        cap_name = "bytes"
                        run_budget.exhausted = True
                    if cap_name is not None:
                        if steak_night_found:
                            # Finding steak_night ends the visit; the hours capture is
                            # best-effort within the remaining budget (SPEC ?6.1.2).
                            break
                        add_cap(cap_name)
                        remaining_items.append(item)
                        stopped_by_cap = True
                        break

                    if not robots.allowed(item.url):
                        if (
                            item.priority in {"P0", "P1", "P2"}
                            or item.score >= HIGH_PRIORITY_LINK_SCORE
                        ):
                            partial_block = True
                        continue

                    try:
                        response = _fetch_page(
                            config,
                            transport,
                            item.url,
                            refresh=refresh,
                            as_of=as_of,
                            limiter=limiter,
                        )
                    except OfflineNetworkError:
                        raise
                    except Exception:
                        mark_link_failed(item, status=None)
                        continue

                    if not 200 <= response.status < 300:
                        mark_link_failed(item, status=response.status)
                        continue

                    if item.kind == "page" and _is_soft_404(response.body):
                        mark_link_failed(item, status=404)
                        continue

                    size = _response_size(response)
                    size_cap_name: str | None = None
                    size_limit = (
                        caps.html_bytes
                        if item.kind == "page"
                        else caps.pdf_bytes
                        if item.kind == "pdf"
                        else caps.image_bytes
                    )
                    if size > size_limit:
                        size_cap_name = (
                            "html_bytes"
                            if item.kind == "page"
                            else "pdf_bytes"
                            if item.kind == "pdf"
                            else "image_bytes"
                        )
                    if size_cap_name is not None:
                        if steak_night_found:
                            break
                        add_cap(size_cap_name)
                        remaining_items.append(item)
                        stopped_by_cap = True
                        break
                    if (
                        run_budget.max_bytes is not None
                        and run_budget.bytes_used + size > run_budget.max_bytes
                    ):
                        if steak_night_found:
                            break
                        add_cap("bytes")
                        run_budget.exhausted = True
                        remaining_items.append(item)
                        stopped_by_cap = True
                        break
                    run_budget.bytes_used += size

                    if item.kind == "page":
                        stats_html += 1
                        if visible_text(response.body):
                            static_content_seen = True
                        label = derive_label(item.anchor, item.url)
                        if item.url != homepage and _is_hours_item(item):
                            hours_captured = True
                        _record_page(
                            scratch_dir,
                            pages,
                            url=item.url,
                            label=label,
                            response=response,
                        )
                        page_specials = extract_specials_from_html(
                            response.body,
                            source_url=item.url,
                            source_label=label,
                            source_kind="static_html",
                            verified_at=as_of,
                        )
                        page_general = False
                        if page_specials:
                            steak_night_found = True
                        else:
                            page_general = _page_has_steak_item(
                                response.body, item.url, item.anchor, f"{label} {item.anchor}"
                            )
                            if page_general:
                                general_found = True
                        note_render_candidate(
                            item,
                            label=label,
                            html=response.body,
                            has_specials=bool(page_specials),
                            has_steak_item=page_general,
                        )
                        mark_link_success(item, response, has_steak=page_general)
                        for link_url, link_anchor, link_score in _extract_links(
                            response.body, item.url, page_context=label
                        ):
                            enqueue_discovered(link_url, link_anchor, link_score)
                    elif item.kind == "pdf":
                        stats_pdfs += 1
                        label = derive_label(item.anchor, item.url, "Menu")
                        raw_bytes = response.raw_bytes()
                        asset_result = process_pdf(
                            config,
                            raw_bytes,
                            url=item.url,
                            label=label,
                            anchor=item.anchor,
                            context=item.priority,
                            remaining_ocr_pages=max(
                                0, caps.ocr_pages - stats_ocr_pages
                            ),
                            scratch_dir=scratch_dir,
                            ocr_override=_ocr_override_from_metadata(
                                response.metadata, "pdf"
                            ),
                        )
                        mark_link_success(item, response)
                        stats_ocr_pages += asset_result.ocr_pages
                        asset_review_reasons.update(
                            asset_result.review_reasons
                        )
                        asset_pages = [
                            page.to_dict()
                            for page in asset_result.pages
                        ]
                        assets.append(
                            {
                                "url": item.url,
                                "kind": "pdf",
                                "http_status": response.status,
                                "sha256": asset_result.sha256,
                                "label": label,
                                "pages": asset_pages,
                                "review_reasons": list(
                                    asset_result.review_reasons
                                ),
                                "cached": asset_result.cached,
                            }
                        )
                        asset_pages_specials, asset_pages_items = (
                            _assets_evidence(
                                asset_result.pages,
                                url=item.url,
                                label=label,
                                kind="pdf",
                                as_of=as_of,
                            )
                        )
                        if asset_pages_specials:
                            steak_night_found = True
                        elif asset_pages_items:
                            general_found = True
                        if asset_pages_specials or asset_pages_items:
                            link = pdf_links.get(item.url)
                            if link is not None and not link.has_steak:
                                pdf_links[item.url] = link.model_copy(
                                    update={"has_steak": True}
                                )
                        if asset_result.cap_exceeded and not steak_night_found:
                            add_cap("ocr_pages")
                            remaining_items.append(item)
                            stopped_by_cap = True
                            break
                    else:
                        stats_images += 1
                        label = derive_label(item.anchor, item.url, "Menu")
                        raw_bytes = response.raw_bytes()
                        asset_result = process_image(
                            config,
                            raw_bytes,
                            url=item.url,
                            label=label,
                            anchor=item.anchor,
                            context=item.priority,
                            scratch_dir=scratch_dir,
                            ocr_override=_ocr_override_from_metadata(
                                response.metadata, "image"
                            ),
                            admitted=True,
                        )
                        if not asset_result.skipped:
                            asset_review_reasons.update(
                                asset_result.review_reasons
                            )
                            assets.append(
                                {
                                    "url": item.url,
                                    "kind": "image",
                                    "http_status": response.status,
                                    "sha256": asset_result.sha256,
                                    "label": label,
                                    "pages": [
                                        page.to_dict()
                                        for page in asset_result.pages
                                    ],
                                    "review_reasons": list(
                                        asset_result.review_reasons
                                    ),
                                    "cached": asset_result.cached,
                                }
                            )
                            (
                                asset_pages_specials,
                                asset_pages_items,
                            ) = _assets_evidence(
                                asset_result.pages,
                                url=item.url,
                                label=label,
                                kind="image",
                                as_of=as_of,
                            )
                            if asset_pages_specials:
                                steak_night_found = True
                            elif asset_pages_items:
                                general_found = True

                if stopped_by_cap or steak_night_found:
                    break
                if render_attempted or render_candidate is None:
                    break
                candidate = render_candidate
                render_candidate = None
                render_attempted = True
                if (
                    run_budget.max_browser_minutes is not None
                    and run_budget.browser_ms
                    >= run_budget.max_browser_minutes * 60_000
                ):
                    add_cap("browser_minutes")
                    run_budget.exhausted = True
                    stopped_by_cap = True
                    remaining_items.append(
                        _frontier_item(
                            candidate.url,
                            candidate.anchor or candidate.label,
                            candidate.score,
                            kind=candidate.kind,
                        )
                    )
                    break
                try:
                    if renderer is None:
                        raise SteakScoutError("No browser renderer configured")
                    limiter.wait(candidate.url)
                    rendered = renderer.render(candidate.url, as_of=as_of)
                    if (
                        rendered.final_url
                        and domain_key(rendered.final_url)
                        != domain_key(candidate.url)
                    ):
                        raise SteakScoutError(
                            "Cross-domain render redirect rejected: "
                            f"{candidate.url} -> {rendered.final_url}"
                        )
                except OfflineNetworkError:
                    raise
                except Exception as exc:
                    render_failure = f"{type(exc).__name__}: {exc}"
                    if (
                        candidate.reason == "js_rendered"
                        and not general_found
                        and not static_content_seen
                    ):
                        return _record_failure(
                            venue,
                            as_of=as_of,
                            result=CrawlResult.ERROR,
                            last_error=render_failure,
                        )
                else:
                    rendered_html = rendered.html
                    if _is_soft_404(rendered_html):
                        mark_link_failed(
                            _frontier_item(
                                candidate.url,
                                candidate.anchor,
                                candidate.score,
                                kind=candidate.kind,
                            ),
                            status=404,
                        )
                        break
                    _record_rendered_page(
                        scratch_dir,
                        pages,
                        url=candidate.url,
                        label=candidate.label,
                        html=rendered_html,
                        renderer_version=config.renderer_version,
                        http_status=rendered.status,
                    )
                    rendered_specials = extract_specials_from_html(
                        rendered_html,
                        source_url=candidate.url,
                        source_label=candidate.label,
                        source_kind="browser",
                        verified_at=as_of,
                    )
                    rendered_general = False
                    if rendered_specials:
                        steak_night_found = True
                    else:
                        rendered_general = _page_has_steak_item(
                            rendered_html,
                            candidate.url,
                            candidate.anchor,
                            f"{candidate.label} {candidate.anchor}",
                        )
                        if rendered_general:
                            general_found = True
                    rendered_response = PageResponse(
                        status=rendered.status,
                        headers={"content-type": "text/html; charset=utf-8"},
                        body=rendered_html,
                    )
                    mark_link_success(
                        _frontier_item(
                            candidate.url,
                            candidate.anchor,
                            candidate.score,
                            kind=candidate.kind,
                        ),
                        rendered_response,
                        has_steak=rendered_general,
                    )
                    base_url = rendered.final_url or candidate.url
                    if domain_key(base_url) != domain_key(candidate.url):
                        base_url = candidate.url
                    for link_url, link_anchor, link_score in _extract_links(
                        rendered_html, base_url, page_context=candidate.label
                    ):
                        enqueue_discovered(link_url, link_anchor, link_score)
                if not queue and not pending_items:
                    break

        run_budget.record_elapsed(last_tick)
        render_ms = round((time.perf_counter() - visit_started) * 1000)
        index_path = config.crawl_cache_dir / f"{venue.id}.json"
        index_path.parent.mkdir(parents=True, exist_ok=True)
        index_payload: dict = {
            "venue_id": venue.id,
            "as_of": as_of.isoformat(),
            "pages": [
                {key: value for key, value in page.items() if key != "body"}
                for page in pages
            ],
        }
        if assets:
            index_payload["assets"] = assets
        index_path.write_text(
            json.dumps(index_payload, separators=(",", ":")),
            encoding="utf-8",
        )

        content_hashes: dict[str, str] = (
            dict(venue.content_hashes) if resuming else {}
        )
        for index, page in enumerate(pages):
            key = "homepage" if index == 0 else page["url"]
            content_hashes[key] = f"sha256:{page['sha256']}"
        for asset in assets:
            content_hashes[asset["url"]] = f"sha256:{asset['sha256']}"

        if home_capped:
            truncated = True
            pending_candidates = [
                _frontier_item(homepage, "", PRIORITY_SCORES["P0"], kind="page")
            ]
        else:
            pending_candidates = (
                pending_items
                + remaining_items
                + list(queued.values())
            )
            truncated = bool(pending_candidates) and stopped_by_cap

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
        if truncated and evidence_status == EvidenceStatus.NO_STEAK:
            evidence_status = EvidenceStatus.UNKNOWN
        if not truncated and general_found and not steak_night_found:
            evidence_status = EvidenceStatus.STEAK_GENERAL
        if (
            asset_review_reasons
            and evidence_status
            not in {EvidenceStatus.STEAK_NIGHT, EvidenceStatus.STEAK_GENERAL}
        ):
            # Unreadable PDFs / OCR failures never masquerade as absence
            # (SPEC §6.2.1, issue #10).
            evidence_status = EvidenceStatus.UNKNOWN

        if truncated:
            attempts = (
                venue.attempts + 1
                if venue.crawl_result == CrawlResult.TRUNCATED
                else 1
            )
        else:
            attempts = 1

        if truncated:
            pending_links = _pending_from_candidates(pending_candidates)
            crawl_result = CrawlResult.TRUNCATED
        elif steak_night_found or general_found:
            pending_links = []
            crawl_result = CrawlResult.FOUND
        else:
            pending_links = []
            crawl_result = CrawlResult.COMPLETE

        unique_menu_links = _unique_menu_labels(
            sorted(menu_links.values(), key=lambda link: not link.has_steak)
        )
        unique_pdf_links = _unique_menu_labels(
            sorted(pdf_links.values(), key=lambda link: not link.has_steak)
        )

        common_updates: dict = {
            "last_checked_at": as_of,
            "attempts": attempts,
            "evidence_status": evidence_status,
            "last_error": None,
            "blocked_reason": None,
            "http_status": home_response.status,
            "content_hashes": content_hashes,
            "crawl_stats": CrawlStats(
                html=stats_html,
                pdfs=stats_pdfs,
                ocr_pages=stats_ocr_pages,
                images=stats_images,
                render_ms=render_ms,
            ),
            "quality_flags": quality_flags,
            "review_reasons": sorted(
                asset_review_reasons
                | (
                    set(venue.review_reasons)
                    if resuming
                    else {
                        reason
                        for reason in venue.review_reasons
                        if reason
                        not in {REVIEW_PDF_UNREADABLE, REVIEW_OCR_FAILED}
                    }
                )
            ),
            "crawl_result": crawl_result,
            "caps_hit": caps_hit,
            "pending_links": pending_links,
            "menu_urls": unique_menu_links,
            "pdf_menu_urls": unique_pdf_links,
            "link_failures": link_failures,
        }

        updated = venue.model_copy(update=common_updates)
        return with_schedule(updated, as_of)
    finally:
        _cleanup_scratch(scratch_dir)


def _pending_from_candidates(candidates: list[_FrontierItem]) -> list[PendingLink]:
    seen: set[tuple[str, str]] = set()
    pending: list[PendingLink] = []
    for item in sorted(candidates, key=lambda value: (-value.score, value.url)):
        key = (item.url, item.kind)
        if key in seen:
            continue
        seen.add(key)
        pending.append(
            PendingLink(
                url=item.url,
                kind=item.kind,
                score=round(item.score, 2),
            )
        )
        if len(pending) >= 10:
            break
    return pending


def _defer_for_low_disk(venue: Venue, *, as_of: date) -> Venue:
    """Defer a Venue without spending a failed attempt (SPEC §6.1.1)."""
    return venue.model_copy(
        update={
            "evidence_status": EvidenceStatus.ERROR,
            "crawl_result": CrawlResult.ERROR,
            "last_error": "scratch_free_space_low",
            "blocked_reason": None,
            "http_status": None,
            "review_reasons": [],
            "next_check_at": as_of,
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
    refresh_render: bool = False,
    renderer: Renderer | None = None,
) -> int:
    started_at = time.perf_counter()
    budget = {
        "max_venues": max_venues,
        "max_browser_minutes": max_browser_minutes,
        "max_bytes": max_bytes,
    }
    if max_venues is not None and max_venues < 0:
        raise SteakScoutError("--max-venues must be non-negative")
    if max_bytes is not None and max_bytes < 0:
        raise SteakScoutError("--max-bytes must be non-negative")
    if max_browser_minutes is not None and max_browser_minutes < 0:
        raise SteakScoutError("--max-browser-minutes must be non-negative")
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
    run_budget = _RunBudget(
        max_bytes=max_bytes,
        max_browser_minutes=max_browser_minutes,
    )
    owns_renderer = renderer is None
    active_renderer = renderer or Renderer(
        config,
        offline=offline,
        refresh_render=refresh_render,
    )
    crawled = 0
    try:
        for index, venue in enumerate(targets):
            if run_budget.exhausted:
                break
            if not has_min_free_disk(config):
                for pending in targets[index:]:
                    venues[pending.id] = _defer_for_low_disk(
                        pending, as_of=as_of
                    )
                break
            updated = _crawl_venue(
                config,
                venue,
                transport,
                refresh=refresh,
                as_of=as_of,
                limiter=limiter,
                robots=robots,
                renderer=active_renderer,
                run_budget=run_budget,
            )
            venues[venue.id] = updated
            crawled += 1
        write_venues(config, venues.values())
    finally:
        if isinstance(transport, HttpTransport):
            transport.close()
        if owns_renderer:
            active_renderer.close()
    update_run_record(
        config,
        as_of=as_of,
        stage="crawl",
        duration_ms=(time.perf_counter() - started_at) * 1000,
        budget={
            **budget,
            "bytes": run_budget.bytes_used,
            "browser_minutes": round(run_budget.browser_ms / 60_000, 3),
        },
    )
    return crawled
