from __future__ import annotations

import hashlib
import heapq
import inspect
import json
import math
import re
import shutil
import socket
import ssl
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit

from protego import Protego
from selectolax.lexbor import LexborHTMLParser, LexborNode

from .assets import (
    IMAGE_SKIP_TERMS,
    ocr_override_from_metadata,
    process_image,
    process_pdf,
)
from .config import (
    DEFAULT_SITEMAP_PATH,
    HTTP_TIMEOUT_SECONDS,
    Config,
)
from .errors import (
    DnsFailure,
    OfflineNetworkError,
    RequestTimeout,
    SteakScoutError,
    TlsFailure,
    exception_for_fixture_error,
)
from .llm import LLM_SKIP_BROWSER_MIN_CONFIDENCE, LlmTriage, get_llm_triage
from .menu import (
    extract_specials_from_html,
    extract_specials_from_text,
    has_steak_subject,
)
from .models import (
    REVIEW_OCR_FAILED,
    REVIEW_PDF_UNREADABLE,
    CrawlResult,
    CrawlStats,
    EvidenceStatus,
    LlmClassification,
    MenuLink,
    PendingLink,
    PublicationState,
    ReviewReason,
    SourceKind,
    Venue,
)
from .render import Renderer, escalation_reason, has_min_free_disk, visible_text
from .schedule import (
    inferred_verified_date,
    is_parked,
    wake_venue,
    with_schedule,
)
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


CAPTCHA_MARKERS = (
    "captcha",
    "recaptcha",
    "g-recaptcha",
    "hcaptcha",
    "h-captcha",
    "cf-turnstile",
    "turnstile",
    "verify you are human",
    "verify that you are human",
    "i'm not a robot",
    "i am not a robot",
    "are you a robot",
    "human verification",
    "complete the security check",
    "prove you are human",
)
WAF_MARKERS = (
    "attention required",
    "just a moment",
    "checking your browser",
    "checking if the site connection is secure",
    "cf-browser-verification",
    "cf-challenge",
    "cf-chl",
    "challenge-platform",
    "enable javascript and cookies to continue",
    "ray id",
    "web application firewall",
    "request blocked",
    "request unsuccessful",
    "incapsula incident",
    "sucuri website firewall",
    "bot manager",
    "akamai reference",
    "you don't have permission to access",
    "ddos protection",
)
CHALLENGE_STATUSES = frozenset({403, 429, 503})


def _classify_network_exception(exc: BaseException) -> str:
    if isinstance(exc, DnsFailure) or isinstance(exc, socket.gaierror):
        return "dns"
    if isinstance(exc, TlsFailure):
        return "tls"
    if isinstance(exc, RequestTimeout):
        return "timeout"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, ssl.SSLError):
        return "tls"
    if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
        return "connection_reset"
    name = type(exc).__name__.lower()
    message = f"{exc}".lower()
    haystack = f"{name} {message}"
    if any(
        token in haystack
        for token in (
            "ssl",
            "tls",
            "certificate",
            "cert verify",
            "self-signed",
            "self signed",
        )
    ):
        return "tls"
    if any(
        token in haystack
        for token in (
            "name or service not known",
            "nodename nor servname",
            "getaddrinfo",
            "name resolution",
            "dns",
            "no address associated",
            "temporary failure in name resolution",
        )
    ):
        return "dns"
    if "timed out" in haystack or "timeout" in haystack:
        return "timeout"
    if "reset" in haystack:
        return "connection_reset"
    return "network"


def _challenge_reason(
    body: str,
    headers: dict[str, str] | None,
    status: int | None,
) -> str | None:
    """Return captcha / waf_challenge for a challenge response, else None."""
    header_map = {str(k).lower(): str(v).lower() for k, v in (headers or {}).items()}
    lowered_body = (body or "").lower()
    try:
        text = visible_text(body or "").lower()
    except Exception:
        text = lowered_body
    haystack = f"{text} {lowered_body[:20000]}"
    visible_captcha = any(marker in text for marker in CAPTCHA_MARKERS)
    widget_captcha = any(
        marker in lowered_body
        for marker in (
            "g-recaptcha",
            "h-captcha",
            "cf-turnstile",
            "recaptcha/api",
            "hcaptcha.com",
            "challenges.cloudflare.com",
        )
    )
    if visible_captcha and (
        len(text.strip()) < 2000 or status in CHALLENGE_STATUSES
    ):
        return "captcha"
    if widget_captcha and (
        status in CHALLENGE_STATUSES or len(text.strip()) < 120
    ):
        return "captcha"
    waf_hit = any(marker in haystack for marker in WAF_MARKERS)
    if not waf_hit and status in {403, 503}:
        if header_map.get("cf-mitigated") == "challenge" or header_map.get(
            "x-waf-event-info"
        ):
            waf_hit = True
        elif "cf-ray" in header_map and len(text.strip()) < 800:
            waf_hit = True
    if waf_hit and (
        status in CHALLENGE_STATUSES or len(text.strip()) < 1500
    ):
        return "waf_challenge"
    return None


def _looks_malformed_html(html: str) -> bool:
    if not isinstance(html, str) or not html.strip():
        return True
    if "\x00" in html:
        return True
    control_count = sum(
        1 for char in html if ord(char) < 32 and char not in "\n\r\t"
    )
    if control_count > max(2, len(html) // 100):
        return True
    replacement_count = html.count("\ufffd")
    if replacement_count > max(2, len(html) // 20):
        return True
    try:
        tree = LexborHTMLParser(html)
    except Exception:
        return True
    body = tree.body
    root = tree.root
    if body is None and root is None:
        return True
    if body is None:
        visible = visible_text(html).strip()
        if not visible and "<html" in html.lower():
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


def _parse_retry_after(
    value: str | None, *, as_of: date
) -> tuple[float | None, date | None]:
    """Parse Retry-After as seconds or an HTTP date."""
    if value is None:
        return None, None
    raw = value.strip()
    if not raw:
        return None, None
    try:
        seconds = max(0.0, float(raw))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None, None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        target_date = max(as_of, parsed.astimezone(timezone.utc).date())
        return None, target_date
    days = math.ceil(seconds / 86400)
    return seconds, as_of + timedelta(days=days)


def _homepage_variants(url: str) -> list[str]:
    """Yield the original URL then one-off www/scheme variants (SPEC §6.2.1)."""
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    scheme = parsed.scheme.lower()
    host_options = [host]
    if host.startswith("www."):
        host_options.append(host[4:])
    elif host:
        host_options.append(f"www.{host}")
    scheme_options = [scheme]
    if scheme == "http":
        scheme_options.append("https")
    variants: list[str] = []
    for scheme_option in scheme_options:
        for host_option in host_options:
            netloc = host_option
            if parsed.port:
                netloc = f"{host_option}:{parsed.port}"
            candidate = urlunsplit(
                (
                    scheme_option,
                    netloc,
                    parsed.path or "/",
                    parsed.query,
                    "",
                )
            )
            if candidate not in variants:
                variants.append(candidate)
    if url not in variants:
        variants.insert(0, url)
    return variants


def _transport_supports_timeout(transport: object) -> bool:
    try:
        signature = inspect.signature(transport.get)  # type: ignore[attr-defined]
    except (TypeError, ValueError, AttributeError):
        return False
    return "timeout" in signature.parameters or any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    )


def _transport_get(
    transport: "Transport",
    url: str,
    headers: dict[str, str] | None,
    timeout: float | None,
) -> PageResponse:
    if timeout is not None and _transport_supports_timeout(transport):
        return transport.get(url, headers, timeout=timeout)  # type: ignore[call-arg]
    return transport.get(url, headers)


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
        if isinstance(entry, dict):
            error = entry.get("error") or entry.get("network_error")
            if error:
                raise exception_for_fixture_error(str(error))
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

        self._timeout = (
            config.http_timeout_seconds
            if config.http_timeout_seconds > 0
            else HTTP_TIMEOUT_SECONDS
        )
        # Static httpx always keeps strict TLS verification (SPEC §6.2.1).
        self._client = httpx.Client(
            headers={"User-Agent": config.user_agent},
            follow_redirects=True,
            timeout=self._timeout,
            verify=True,
        )

    def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> PageResponse:
        response = self._client.get(url, headers=headers, timeout=timeout)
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
        self._domain_delays: dict[str, float] = {}

    def _delay_for(self, key: str) -> float:
        return self._domain_delays.get(key, self.min_delay_seconds)

    def wait(self, url: str) -> float:
        key = domain_key(url)
        now = self._clock()
        delay = 0.0
        last = self._last_request.get(key)
        domain_delay = self._delay_for(key)
        if last is not None:
            if now < last:
                now = last
            elapsed = now - last
            if elapsed < domain_delay:
                delay = domain_delay - elapsed
                self._sleep(delay)
                now += delay
        self._last_request[key] = now
        return delay

    def raise_delay(
        self, url: str, retry_after_seconds: float | None = None
    ) -> float:
        """Raise one domain's delay after a 429 (SPEC §6.2.1)."""
        key = domain_key(url)
        previous = self._delay_for(key)
        target = max(previous * 2.0, previous + 1.0)
        if retry_after_seconds is not None and 0 < retry_after_seconds <= 30:
            target = max(target, retry_after_seconds)
        # Keep the raised delay bounded so a hostile header cannot stall a run.
        updated = min(300.0, max(previous, target))
        self._domain_delays[key] = updated
        return updated - previous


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
    timeout = (
        config.http_timeout_seconds
        if config.http_timeout_seconds > 0
        else HTTP_TIMEOUT_SECONDS
    )
    try:
        try:
            response = _transport_get(
                transport, url, request_headers or None, timeout
            )
        except OfflineNetworkError:
            raise
        except Exception as exc:
            if _classify_network_exception(exc) != "timeout":
                raise
            # SPEC §6.2.1: one retry with doubled timeout (static 10 -> 20 s).
            if limiter is not None:
                limiter.wait(url)
            response = _transport_get(
                transport,
                url,
                request_headers or None,
                max(config.http_timeout_retry_seconds, timeout * 2),
            )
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
        self._bodies: dict[str, str] = {}
        self._hashes: dict[str, str] = {}
        self._sitemaps: dict[str, list[str]] = {}

    def _origin(self, url: str) -> str:
        parts = urlsplit(url)
        return urlunsplit((parts.scheme, parts.netloc, "", "", ""))

    @staticmethod
    def _hash_body(body: str) -> str:
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        return f"sha256:{digest}"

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
            self._bodies[origin] = response.body
            self._hashes[origin] = self._hash_body(response.body)
            sitemaps = [
                match.strip()
                for match in re.findall(
                    r"(?im)^\s*sitemap\s*:\s*(\S+)", response.body
                )
                if match.strip()
            ]
            self._sitemaps[origin] = sitemaps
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

    def hash_for(self, url: str) -> str | None:
        origin = self._origin(url)
        self._policy_for(origin)
        return self._hashes.get(origin)

    def body_for(self, url: str) -> str | None:
        origin = self._origin(url)
        self._policy_for(origin)
        return self._bodies.get(origin)

    def sitemap_urls_for(self, url: str) -> list[str]:
        origin = self._origin(url)
        self._policy_for(origin)
        declared = list(self._sitemaps.get(origin, []))
        default = f"{origin}{DEFAULT_SITEMAP_PATH}"
        if default not in declared:
            declared.append(default)
        return declared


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
    renderer_version: str | None = None,
    relaxed_tls: bool = False,
) -> None:
    body_sha = hashlib.sha256(response.body.encode("utf-8")).hexdigest()
    _write_scratch_page(scratch_dir, len(pages), response.body)
    entry = {
        "url": url,
        "label": label,
        "http_status": response.status,
        "sha256": body_sha,
        "source_kind": source_kind,
        "body": response.body,
    }
    if source_kind == "browser" and renderer_version:
        entry["renderer_version"] = renderer_version
    if relaxed_tls:
        entry["relaxed_tls"] = True
    pages.append(entry)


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


def _sitemap_content_hash(
    config: Config,
    transport: Transport,
    robots: RobotsPolicy,
    url: str,
    *,
    as_of: date,
    limiter: DomainDelay,
) -> str | None:
    """Hash current sitemap content when one is available (change signal)."""
    try:
        sitemap_urls = robots.sitemap_urls_for(url)
    except Exception:
        sitemap_urls = [f"{urlsplit(url).scheme}://{urlsplit(url).netloc}{DEFAULT_SITEMAP_PATH}"]
    bodies: list[tuple[str, str]] = []
    for sitemap_url in sitemap_urls:
        try:
            if not robots.allowed(sitemap_url):
                continue
        except Exception:
            continue
        try:
            response = _fetch_page(
                config,
                transport,
                sitemap_url,
                refresh=True,
                as_of=as_of,
                limiter=limiter,
            )
        except OfflineNetworkError:
            continue
        except Exception:
            continue
        if 200 <= response.status < 300 and response.body.strip():
            bodies.append((sitemap_url, response.body))
    if not bodies:
        return None
    if len(bodies) == 1:
        digest = hashlib.sha256(bodies[0][1].encode("utf-8")).hexdigest()
        return f"sha256:{digest}"
    joined = "\n".join(f"{sitemap_url}\n{body}" for sitemap_url, body in bodies)
    digest = hashlib.sha256(joined.encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _record_failure(
    venue: Venue,
    *,
    as_of: date,
    result: CrawlResult,
    last_error: str | None,
    http_status: int | None = None,
    blocked_reason: str | None = None,
    content_hash_updates: dict[str, str] | None = None,
    review_reason_add: set[ReviewReason] | None = None,
    quality_flag_add: set[str] | None = None,
    evidence_status_override: EvidenceStatus | None = None,
    retry_after_next: date | None = None,
) -> Venue:
    previous_failed = venue.crawl_result in {
        CrawlResult.BLOCKED,
        CrawlResult.ERROR,
    }
    attempts = venue.attempts + 1 if previous_failed else 1
    positive_evidence = venue.evidence_status in {
        EvidenceStatus.STEAK_NIGHT,
        EvidenceStatus.STEAK_GENERAL,
    }
    if evidence_status_override is not None:
        evidence_status = evidence_status_override
    elif positive_evidence:
        # A failed re-check never erases existing evidence; it simply ages
        # under the staleness rules (SPEC §8.1.1-8.1.2, issue #12).
        evidence_status = venue.evidence_status
    else:
        evidence_status = (
            EvidenceStatus.BLOCKED
            if result == CrawlResult.BLOCKED
            else EvidenceStatus.ERROR
        )
    last_verified_at = venue.last_verified_at
    if positive_evidence and last_verified_at is None:
        last_verified_at = inferred_verified_date(venue)
    review_reasons = [
        reason
        for reason in venue.review_reasons
        if reason not in {REVIEW_PDF_UNREADABLE, REVIEW_OCR_FAILED}
    ]
    for reason in review_reason_add or set():
        if reason not in review_reasons:
            review_reasons.append(reason)
    quality_flags = [
        flag
        for flag in venue.quality_flags
        if flag not in {"crawl_truncated", "partial_block"}
    ]
    for flag in quality_flag_add or set():
        if flag not in quality_flags:
            quality_flags.append(flag)
    content_hashes = dict(venue.content_hashes)
    if content_hash_updates:
        content_hashes.update(content_hash_updates)
    updated = venue.model_copy(
        update={
            "last_checked_at": as_of,
            "attempts": attempts,
            "crawl_result": result,
            "evidence_status": evidence_status,
            "last_verified_at": last_verified_at,
            "last_error": last_error,
            "http_status": http_status,
            "blocked_reason": blocked_reason,
            "crawl_stats": CrawlStats(),
            "caps_hit": [],
            "pending_links": [],
            "content_hashes": content_hashes,
            "quality_flags": quality_flags,
            "review_reasons": review_reasons,
        }
    )
    scheduled = with_schedule(updated, as_of)
    if retry_after_next is not None:
        scheduled = scheduled.model_copy(
            update={"next_check_at": retry_after_next}
        )
    return scheduled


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


def _asset_record(
    item: _FrontierItem,
    response: PageResponse,
    label: str,
    *,
    kind: str,
    result,
) -> dict:
    return {
        "url": item.url,
        "kind": kind,
        "http_status": response.status,
        "sha256": result.sha256,
        "label": label,
        "pages": [page.to_dict() for page in result.pages],
        "review_reasons": list(result.review_reasons),
        "cached": result.cached,
    }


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


_CLASSIFICATION_RANK: dict[LlmClassification, int] = {
    "not_steak": 0,
    "uncertain": 1,
    "steak_general": 2,
    "steak_night": 3,
}


def _best_classification(
    current: LlmClassification | None,
    candidate: LlmClassification | None,
) -> LlmClassification | None:
    if candidate is None:
        return current
    if current is None:
        return candidate
    if _CLASSIFICATION_RANK[candidate] >= _CLASSIFICATION_RANK[current]:
        return candidate
    return current


def _review_evidence_urls(venue: Venue) -> list[str]:
    urls: list[str] = []
    candidates = [
        *(special.source_url for special in venue.specials),
        *(link.url for link in venue.menu_urls),
        *(link.url for link in venue.pdf_menu_urls),
        *((venue.website,) if venue.website else ()),
    ]
    for url in candidates:
        if url and url not in urls:
            urls.append(url)
    return urls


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
    llm: LlmTriage | None = None,
) -> Venue:
    homepage = venue.website
    assert homepage is not None  # active Venues always originate with a website
    scratch_dir = config.scratch_root / venue.id
    scratch_dir.mkdir(parents=True, exist_ok=True)
    visit_started = time.perf_counter()
    run_budget = run_budget or _RunBudget()
    caps = _venue_caps(config, resume=bool(venue.pending_links))
    try:
        try:
            robots_blocked_all = not robots.allowed(homepage)
            robots_hash = robots.hash_for(homepage)
        except OfflineNetworkError:
            raise
        except Exception:
            robots_blocked_all = False
            robots_hash = None
        robots_hash_updates = {"robots": robots_hash} if robots_hash else {}
        if robots_blocked_all:
            return _record_failure(
                venue,
                as_of=as_of,
                result=CrawlResult.BLOCKED,
                last_error=None,
                blocked_reason="robots",
                content_hash_updates=robots_hash_updates,
                review_reason_add={"robots_blocked"},
            )

        pages: list[dict] = []
        assets: list[dict] = []
        stats_html = 0
        stats_pdfs = 0
        stats_ocr_pages = 0
        stats_images = 0
        asset_review_reasons: set[ReviewReason] = set()
        caps_hit: list[str] = []
        render_attempted = False
        static_content_seen = False
        render_candidate: _RenderCandidate | None = None
        render_failure: str | None = None
        observed_llm_classification: LlmClassification | None = None
        playbook_flags: set[str] = set()
        unreachable_kinds = {"dns", "connection_reset", "network"}
        positive_before = venue.evidence_status in {
            EvidenceStatus.STEAK_NIGHT,
            EvidenceStatus.STEAK_GENERAL,
        }

        def add_cap(name: str) -> None:
            if name not in caps_hit:
                caps_hit.append(name)

        def renderer_supports(parameter: str) -> bool:
            if renderer is None:
                return False
            try:
                signature = inspect.signature(renderer.render)
            except (TypeError, ValueError):
                return False
            return parameter in signature.parameters or any(
                item.kind == inspect.Parameter.VAR_KEYWORD
                for item in signature.parameters.values()
            )

        def call_renderer(
            url: str,
            *,
            ignore_https_errors: bool,
            timeout_ms: int | None = None,
        ):
            assert renderer is not None
            kwargs: dict[str, object] = {"as_of": as_of}
            if ignore_https_errors and renderer_supports("ignore_https_errors"):
                kwargs["ignore_https_errors"] = True
            if timeout_ms is not None and renderer_supports("timeout_ms"):
                kwargs["timeout_ms"] = timeout_ms
            return renderer.render(url, **kwargs)  # type: ignore[arg-type]

        def render_with_retry(
            url: str, *, ignore_https_errors: bool = False
        ):
            nonlocal render_attempted
            render_attempted = True
            if renderer is None:
                raise SteakScoutError("No browser renderer configured")
            limiter.wait(url)
            try:
                return call_renderer(
                    url,
                    ignore_https_errors=ignore_https_errors,
                    timeout_ms=config.render_timeout_ms,
                )
            except OfflineNetworkError:
                raise
            except Exception as exc:
                if _classify_network_exception(exc) != "timeout":
                    raise
                # SPEC §6.2.1: render timeout retries once at 30 s.
                limiter.wait(url)
                return call_renderer(
                    url,
                    ignore_https_errors=ignore_https_errors,
                    timeout_ms=config.render_timeout_retry_ms,
                )

        def mark_unreachable_review(updated: Venue, kind: str) -> Venue:
            if kind not in unreachable_kinds:
                return updated
            if updated.attempts < 3:
                return updated
            reasons = list(updated.review_reasons)
            if "site_unreachable" not in reasons:
                reasons.append("site_unreachable")
            return updated.model_copy(update={"review_reasons": reasons})

        home_url = homepage
        home_response: PageResponse | None = None
        home_kind: str | None = None
        home_exc: BaseException | None = None
        missing_original_fixture: OfflineNetworkError | None = None
        variants = _homepage_variants(homepage)
        for index, candidate_url in enumerate(variants):
            try:
                home_response = _fetch_page(
                    config,
                    transport,
                    candidate_url,
                    refresh=refresh,
                    as_of=as_of,
                    limiter=limiter,
                )
                home_url = candidate_url
                home_kind = None
                home_exc = None
                break
            except OfflineNetworkError as exc:
                if index == 0:
                    missing_original_fixture = exc
                continue
            except Exception as exc:  # network/HTTP errors become venue error state
                home_kind = _classify_network_exception(exc)
                home_exc = exc
                if home_kind == "dns":
                    continue
                break
        if (
            home_response is None
            and home_exc is None
            and missing_original_fixture is not None
        ):
            raise missing_original_fixture

        if home_response is None:
            last_error = (
                f"{type(home_exc).__name__}: {home_exc}"
                if home_exc is not None
                else "network_error"
            )
            if home_kind == "tls":
                # SPEC §6.2.1: browser-only relaxed certificate retry.
                try:
                    rendered = render_with_retry(
                        homepage, ignore_https_errors=True
                    )
                except OfflineNetworkError:
                    rendered = None
                except Exception as render_exc:
                    rendered = None
                    last_error = f"{last_error}; render: {type(render_exc).__name__}: {render_exc}"
                if rendered is not None:
                    challenge = _challenge_reason(
                        rendered.html, {}, rendered.status
                    )
                    if challenge == "captcha":
                        return _record_failure(
                            venue,
                            as_of=as_of,
                            result=CrawlResult.BLOCKED,
                            last_error=None,
                            http_status=rendered.status,
                            blocked_reason="captcha",
                            content_hash_updates=robots_hash_updates,
                            quality_flag_add={"tls_error"},
                        )
                    if challenge == "waf_challenge" or rendered.status in {
                        403,
                        503,
                    }:
                        return _record_failure(
                            venue,
                            as_of=as_of,
                            result=CrawlResult.BLOCKED,
                            last_error=None,
                            http_status=rendered.status,
                            blocked_reason=(
                                "waf_challenge"
                                if challenge == "waf_challenge"
                                or rendered.status == 503
                                else "http_403"
                            ),
                            content_hash_updates=robots_hash_updates,
                            quality_flag_add={"tls_error"},
                        )
                    if (
                        200 <= rendered.status < 300
                        and not _looks_malformed_html(rendered.html)
                    ):
                        playbook_flags.add("tls_error")
                        home_response = PageResponse(
                            status=rendered.status,
                            headers={
                                "content-type": "text/html; charset=utf-8"
                            },
                            body=rendered.html,
                        )
                        home_url = homepage
                    else:
                        return _record_failure(
                            venue,
                            as_of=as_of,
                            result=CrawlResult.ERROR,
                            last_error=last_error,
                            content_hash_updates=robots_hash_updates,
                            quality_flag_add={"tls_error"},
                        )
                else:
                    return _record_failure(
                        venue,
                        as_of=as_of,
                        result=CrawlResult.ERROR,
                        last_error=last_error,
                        content_hash_updates=robots_hash_updates,
                        quality_flag_add={"tls_error"},
                    )
            else:
                failure = _record_failure(
                    venue,
                    as_of=as_of,
                    result=CrawlResult.ERROR,
                    last_error=last_error,
                    content_hash_updates=robots_hash_updates,
                )
                return mark_unreachable_review(
                    failure, home_kind or "network"
                )

        assert home_response is not None
        homepage_source_kind = (
            "browser" if "tls_error" in playbook_flags else "static_html"
        )

        def render_home_fallback(
            *,
            reason: str,
            http_status: int,
            use_relaxed_tls: bool = False,
        ) -> tuple[Venue | None, PageResponse | None]:
            """One browser attempt for 403/WAF/malformed homepage (SPEC §6.2.1)."""
            nonlocal home_response
            if render_attempted:
                return (
                    _record_failure(
                        venue,
                        as_of=as_of,
                        result=CrawlResult.BLOCKED
                        if reason
                        in {"http_403", "waf_challenge", "captcha"}
                        else CrawlResult.ERROR,
                        last_error=(
                            None
                            if reason
                            in {"http_403", "waf_challenge", "captcha"}
                            else reason
                        ),
                        http_status=http_status,
                        blocked_reason=(
                            reason
                            if reason
                            in {
                                "http_403",
                                "waf_challenge",
                                "captcha",
                                "http_401",
                                "rate_limited",
                            }
                            else None
                        ),
                        content_hash_updates=robots_hash_updates,
                        quality_flag_add=set(playbook_flags),
                    ),
                    None,
                )
            render_failure_message: str | None = None
            try:
                rendered = render_with_retry(
                    home_url, ignore_https_errors=use_relaxed_tls
                )
            except OfflineNetworkError:
                rendered = None
            except Exception as render_exc:
                rendered = None
                render_failure_message = (
                    f"{type(render_exc).__name__}: {render_exc}"
                )
            if rendered is None:
                return (
                    _record_failure(
                        venue,
                        as_of=as_of,
                        result=(
                            CrawlResult.BLOCKED
                            if reason in {"http_403", "waf_challenge"}
                            else CrawlResult.ERROR
                        ),
                        last_error=(
                            None
                            if reason in {"http_403", "waf_challenge"}
                            else render_failure_message or reason
                        ),
                        http_status=http_status,
                        blocked_reason=(
                            reason
                            if reason in {"http_403", "waf_challenge"}
                            else None
                        ),
                        content_hash_updates=robots_hash_updates,
                        quality_flag_add=set(playbook_flags),
                    ),
                    None,
                )
            challenge = _challenge_reason(rendered.html, {}, rendered.status)
            if challenge == "captcha":
                return (
                    _record_failure(
                        venue,
                        as_of=as_of,
                        result=CrawlResult.BLOCKED,
                        last_error=None,
                        http_status=rendered.status,
                        blocked_reason="captcha",
                        content_hash_updates=robots_hash_updates,
                        quality_flag_add=set(playbook_flags),
                    ),
                    None,
                )
            if (
                challenge == "waf_challenge"
                or rendered.status in {403, 503}
            ):
                final_reason = (
                    "waf_challenge"
                    if challenge == "waf_challenge"
                    or reason == "waf_challenge"
                    or rendered.status == 503
                    else "http_403"
                )
                return (
                    _record_failure(
                        venue,
                        as_of=as_of,
                        result=CrawlResult.BLOCKED,
                        last_error=None,
                        http_status=rendered.status,
                        blocked_reason=final_reason,
                        content_hash_updates=robots_hash_updates,
                        quality_flag_add=set(playbook_flags),
                    ),
                    None,
                )
            if rendered.status == 401:
                return (
                    _record_failure(
                        venue,
                        as_of=as_of,
                        result=CrawlResult.BLOCKED,
                        last_error=None,
                        http_status=rendered.status,
                        blocked_reason="http_401",
                        content_hash_updates=robots_hash_updates,
                        quality_flag_add=set(playbook_flags),
                    ),
                    None,
                )
            if not 200 <= rendered.status < 300 or _looks_malformed_html(
                rendered.html
            ):
                return (
                    _record_failure(
                        venue,
                        as_of=as_of,
                        result=CrawlResult.ERROR,
                        last_error=render_failure_message
                        or f"malformed_html: HTTP {rendered.status}",
                        http_status=rendered.status,
                        content_hash_updates=robots_hash_updates,
                        quality_flag_add=set(playbook_flags),
                    ),
                    None,
                )
            home_response = PageResponse(
                status=rendered.status,
                headers={"content-type": "text/html; charset=utf-8"},
                body=rendered.html,
            )
            return None, home_response

        while True:
            status = home_response.status
            challenge = _challenge_reason(
                home_response.body, home_response.headers, status
            )
            if challenge == "captcha":
                return _record_failure(
                    venue,
                    as_of=as_of,
                    result=CrawlResult.BLOCKED,
                    last_error=None,
                    http_status=status,
                    blocked_reason="captcha",
                    content_hash_updates=robots_hash_updates,
                    quality_flag_add=set(playbook_flags),
                )
            if status == 401:
                return _record_failure(
                    venue,
                    as_of=as_of,
                    result=CrawlResult.BLOCKED,
                    last_error=None,
                    http_status=status,
                    blocked_reason="http_401",
                    content_hash_updates=robots_hash_updates,
                    quality_flag_add=set(playbook_flags),
                )
            if status == 429:
                retry_seconds, retry_date = _parse_retry_after(
                    home_response.headers.get("retry-after"), as_of=as_of
                )
                limiter.raise_delay(homepage, retry_seconds)
                previous_failed = venue.crawl_result in {
                    CrawlResult.BLOCKED,
                    CrawlResult.ERROR,
                }
                next_attempt = venue.attempts + 1 if previous_failed else 1
                transient = (
                    not positive_before
                    and next_attempt < config.rate_limit_persist_attempts
                )
                failure = _record_failure(
                    venue,
                    as_of=as_of,
                    result=CrawlResult.ERROR,
                    last_error="http_429",
                    http_status=status,
                    blocked_reason="rate_limited",
                    content_hash_updates=robots_hash_updates,
                    evidence_status_override=(
                        EvidenceStatus.UNKNOWN if transient else None
                    ),
                    retry_after_next=retry_date,
                    quality_flag_add=set(playbook_flags),
                )
                return failure
            if status == 403 or (
                status == 503 and challenge == "waf_challenge"
            ):
                reason = (
                    "waf_challenge"
                    if challenge == "waf_challenge" or status == 503
                    else "http_403"
                )
                failure, _ = render_home_fallback(
                    reason=reason, http_status=status
                )
                if failure is not None:
                    return failure
                homepage_source_kind = "browser"
                continue
            if challenge == "waf_challenge":
                failure, _ = render_home_fallback(
                    reason="waf_challenge", http_status=status
                )
                if failure is not None:
                    return failure
                homepage_source_kind = "browser"
                continue
            if not 200 <= status < 300:
                return _record_failure(
                    venue,
                    as_of=as_of,
                    result=CrawlResult.ERROR,
                    last_error=f"http_{status}",
                    http_status=status,
                    content_hash_updates=robots_hash_updates,
                    quality_flag_add=set(playbook_flags),
                )
            if _is_soft_404(home_response.body):
                return _record_failure(
                    venue,
                    as_of=as_of,
                    result=CrawlResult.ERROR,
                    last_error="soft_404",
                    http_status=status,
                    content_hash_updates=robots_hash_updates,
                    quality_flag_add=set(playbook_flags),
                )
            if _looks_malformed_html(home_response.body):
                if not render_attempted:
                    failure, rendered_response = render_home_fallback(
                        reason="malformed_html", http_status=status
                    )
                    if failure is not None:
                        return failure
                    assert rendered_response is not None
                    homepage_source_kind = "browser"
                    continue
                return _record_failure(
                    venue,
                    as_of=as_of,
                    result=CrawlResult.ERROR,
                    last_error="malformed_html",
                    http_status=status,
                    content_hash_updates=robots_hash_updates,
                    quality_flag_add=set(playbook_flags),
                )
            break

        run_budget.record_elapsed(visit_started)
        last_tick = time.perf_counter()

        def note_render_candidate(
            item: _FrontierItem,
            *,
            label: str,
            html: str,
            has_specials: bool,
            has_steak_item: bool,
        ) -> None:
            nonlocal render_candidate, observed_llm_classification
            if render_attempted or has_specials:
                return
            reason = escalation_reason(
                html,
                has_specials=has_specials,
                has_steak_item=has_steak_item,
            )
            if reason is None:
                return
            if reason == "static_signals_inconclusive" and llm is not None:
                # Escalation ladder step 2: optional Workers AI triage of
                # ambiguous static text before paying for a browser render.
                # Its classification is a hint only; unavailable/invalid
                # responses fall back to the rules-only browser path.
                text = visible_text(html)
                triage = llm.classify_ambiguous_text(
                    text, url=item.url, context=label
                )
                if triage is not None:
                    observed_llm_classification = _best_classification(
                        observed_llm_classification, triage.classification
                    )
                    if (
                        triage.classification == "not_steak"
                        and triage.confidence
                        >= LLM_SKIP_BROWSER_MIN_CONFIDENCE
                    ):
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

        visited: set[str] = {homepage, home_url}
        queued: dict[str, _FrontierItem] = {}
        pending_items: list[_FrontierItem] = []
        pending_urls: set[str] = set()
        remaining_items: list[_FrontierItem] = []
        partial_block = False
        partial_block_reason: str | None = None
        partial_block_http_status: int | None = None
        steak_night_found = False
        general_found = False
        stopped_by_cap = False
        hours_captured = False
        home_capped = False
        home_size = _response_size(home_response)

        def mark_partial_block(
            item: _FrontierItem,
            *,
            reason: str | None = None,
            status: int | None = None,
            force: bool = False,
        ) -> None:
            nonlocal partial_block, partial_block_reason, partial_block_http_status
            if (
                not force
                and item.priority not in {"P0", "P1", "P2"}
                and item.score < HIGH_PRIORITY_LINK_SCORE
            ):
                return
            partial_block = True
            if reason is not None:
                if partial_block_reason is None:
                    partial_block_reason = reason
                    partial_block_http_status = status
            elif partial_block_reason is None and partial_block_http_status is None:
                partial_block_http_status = status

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
                url=home_url,
                label="Home",
                response=home_response,
                source_kind=homepage_source_kind,
                renderer_version=(
                    config.renderer_version
                    if homepage_source_kind == "browser"
                    else None
                ),
                relaxed_tls=(
                    homepage_source_kind == "browser"
                    and "tls_error" in playbook_flags
                ),
            )
            stats_html += 1
            run_budget.bytes_used += home_size

            home_specials = extract_specials_from_html(
                home_response.body,
                source_url=home_url,
                source_label="Home",
                source_kind=homepage_source_kind,
                verified_at=as_of,
            )
            home_general = False
            if home_specials:
                steak_night_found = True
            elif _page_has_steak_item(home_response.body, home_url, "", "Home"):
                home_general = True
                general_found = True
            note_render_candidate(
                _frontier_item(
                    home_url, "Home", PRIORITY_SCORES["P0"], kind="page"
                ),
                label="Home",
                html=home_response.body,
                has_specials=bool(home_specials),
                has_steak_item=home_general,
            )

            # Resume from saved pending links first (SPEC ?6.1.2).
            for pending_link in venue.pending_links:
                if pending_link.url in {homepage, home_url}:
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
                home_response.body, home_url, page_context="Home"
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
                        mark_partial_block(item, reason="robots")
                        continue

                    page_source_kind = "static_html"
                    page_relaxed_tls = False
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
                    except Exception as fetch_exc:
                        fetch_kind = _classify_network_exception(fetch_exc)
                        response = None
                        if fetch_kind == "tls":
                            playbook_flags.add("tls_error")
                            rendered_tls = None
                            if not render_attempted:
                                try:
                                    rendered_tls = render_with_retry(
                                        item.url, ignore_https_errors=True
                                    )
                                except OfflineNetworkError:
                                    rendered_tls = None
                                except Exception:
                                    rendered_tls = None
                            if (
                                rendered_tls is not None
                                and 200 <= rendered_tls.status < 300
                                and _challenge_reason(
                                    rendered_tls.html,
                                    {},
                                    rendered_tls.status,
                                )
                                is None
                                and not _looks_malformed_html(
                                    rendered_tls.html
                                )
                            ):
                                response = PageResponse(
                                    status=rendered_tls.status,
                                    headers={
                                        "content-type": "text/html; charset=utf-8"
                                    },
                                    body=rendered_tls.html,
                                )
                                page_source_kind = "browser"
                                page_relaxed_tls = True
                        if response is None:
                            mark_link_failed(item, status=None)
                            mark_partial_block(item)
                            continue

                    response_challenge = (
                        _challenge_reason(
                            response.body,
                            response.headers,
                            response.status,
                        )
                        if item.kind == "page"
                        else None
                    )
                    if response_challenge == "captcha":
                        mark_link_failed(item, status=response.status)
                        mark_partial_block(
                            item,
                            reason="captcha",
                            status=response.status,
                        )
                        continue
                    if item.kind == "page" and (
                        response_challenge == "waf_challenge"
                        or response.status == 403
                        or (response.status == 503 and response_challenge)
                    ):
                        candidate_reason = (
                            "waf_challenge"
                            if response_challenge == "waf_challenge"
                            or response.status == 503
                            else "http_403"
                        )
                        rendered_sub = None
                        if not render_attempted:
                            try:
                                rendered_sub = render_with_retry(item.url)
                            except OfflineNetworkError:
                                rendered_sub = None
                            except Exception:
                                rendered_sub = None
                        if (
                            rendered_sub is not None
                            and 200 <= rendered_sub.status < 300
                            and _challenge_reason(
                                rendered_sub.html,
                                {},
                                rendered_sub.status,
                            )
                            is None
                            and not _looks_malformed_html(rendered_sub.html)
                        ):
                            response = PageResponse(
                                status=rendered_sub.status,
                                headers={
                                    "content-type": "text/html; charset=utf-8"
                                },
                                body=rendered_sub.html,
                            )
                            page_source_kind = "browser"
                            response_challenge = None
                        else:
                            if rendered_sub is not None and (
                                _challenge_reason(
                                    rendered_sub.html,
                                    {},
                                    rendered_sub.status,
                                )
                                == "waf_challenge"
                                or rendered_sub.status == 503
                            ):
                                candidate_reason = "waf_challenge"
                            mark_link_failed(item, status=response.status)
                            mark_partial_block(
                                item,
                                reason=candidate_reason,
                                status=response.status,
                            )
                            continue
                    elif response_challenge is not None:
                        mark_link_failed(item, status=response.status)
                        mark_partial_block(
                            item,
                            reason=response_challenge,
                            status=response.status,
                        )
                        continue

                    if not 200 <= response.status < 300:
                        mark_link_failed(item, status=response.status)
                        reason: str | None = None
                        if response.status == 401:
                            reason = "http_401"
                        elif response.status == 403:
                            reason = "http_403"
                        elif response.status == 429:
                            reason = "rate_limited"
                            retry_seconds, _ = _parse_retry_after(
                                response.headers.get("retry-after"),
                                as_of=as_of,
                            )
                            limiter.raise_delay(item.url, retry_seconds)
                        mark_partial_block(
                            item, reason=reason, status=response.status
                        )
                        continue

                    if item.kind == "page" and _is_soft_404(response.body):
                        mark_link_failed(item, status=404)
                        mark_partial_block(item, status=404)
                        continue

                    if item.kind == "page" and _looks_malformed_html(
                        response.body
                    ):
                        rendered_malformed = None
                        if not render_attempted:
                            try:
                                rendered_malformed = render_with_retry(item.url)
                            except OfflineNetworkError:
                                rendered_malformed = None
                            except Exception:
                                rendered_malformed = None
                        if (
                            rendered_malformed is not None
                            and 200 <= rendered_malformed.status < 300
                            and _challenge_reason(
                                rendered_malformed.html,
                                {},
                                rendered_malformed.status,
                            )
                            is None
                            and not _looks_malformed_html(
                                rendered_malformed.html
                            )
                        ):
                            response = PageResponse(
                                status=rendered_malformed.status,
                                headers={
                                    "content-type": "text/html; charset=utf-8"
                                },
                                body=rendered_malformed.html,
                            )
                            page_source_kind = "browser"
                        else:
                            mark_link_failed(item, status=response.status)
                            mark_partial_block(
                                item, status=response.status
                            )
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
                            source_kind=page_source_kind,
                            renderer_version=(
                                config.renderer_version
                                if page_source_kind == "browser"
                                else None
                            ),
                            relaxed_tls=page_relaxed_tls,
                        )
                        page_specials = extract_specials_from_html(
                            response.body,
                            source_url=item.url,
                            source_label=label,
                            source_kind=page_source_kind,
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
                            ocr_override=ocr_override_from_metadata(
                                response.metadata, "pdf"
                            ),
                        )
                        mark_link_success(item, response)
                        stats_ocr_pages += asset_result.ocr_pages
                        asset_review_reasons.update(
                            asset_result.review_reasons
                        )
                        if asset_result.review_reasons:
                            mark_partial_block(item, status=response.status)
                        assets.append(
                            _asset_record(
                                item,
                                response,
                                label,
                                kind="pdf",
                                result=asset_result,
                            )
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
                            ocr_override=ocr_override_from_metadata(
                                response.metadata, "image"
                            ),
                            admitted=True,
                        )
                        if asset_result.skipped:
                            stats_images -= 1
                        else:
                            asset_review_reasons.update(
                                asset_result.review_reasons
                            )
                            if asset_result.review_reasons:
                                mark_partial_block(
                                    item, status=response.status
                                )
                            assets.append(
                                _asset_record(
                                    item,
                                    response,
                                    label,
                                    kind="image",
                                    result=asset_result,
                                )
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
                    rendered = render_with_retry(candidate.url)
                    if (
                        rendered.final_url
                        and domain_key(rendered.final_url)
                        != domain_key(candidate.url)
                    ):
                        raise SteakScoutError(
                            "Cross-domain render redirect rejected: "
                            f"{candidate.url} -> {rendered.final_url}"
                        )
                    if not 200 <= rendered.status < 300:
                        raise SteakScoutError(
                            f"Render returned HTTP {rendered.status}"
                        )
                    rendered_challenge = _challenge_reason(
                        rendered.html, {}, rendered.status
                    )
                    if rendered_challenge is not None:
                        raise SteakScoutError(
                            f"Render returned {rendered_challenge}"
                        )
                    if _looks_malformed_html(rendered.html):
                        raise SteakScoutError(
                            "Render returned malformed HTML"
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
                            content_hash_updates=robots_hash_updates,
                            quality_flag_add=set(playbook_flags),
                        )
                    mark_partial_block(
                        _frontier_item(
                            candidate.url,
                            candidate.anchor or candidate.label,
                            candidate.score,
                            kind=candidate.kind,
                        )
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
        content_hashes.update(robots_hash_updates)
        sitemap_hash = _sitemap_content_hash(
            config,
            transport,
            robots,
            homepage,
            as_of=as_of,
            limiter=limiter,
        )
        if sitemap_hash:
            content_hashes["sitemap"] = sitemap_hash

        if home_capped:
            truncated = True
            pending_candidates = [
                _frontier_item(home_url, "", PRIORITY_SCORES["P0"], kind="page")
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
        for flag in sorted(playbook_flags):
            if flag not in quality_flags:
                quality_flags.append(flag)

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

        last_verified_at = venue.last_verified_at
        if (
            last_verified_at is None
            and venue.evidence_status
            in {EvidenceStatus.STEAK_NIGHT, EvidenceStatus.STEAK_GENERAL}
        ):
            last_verified_at = inferred_verified_date(venue)
        if (
            evidence_status
            in {EvidenceStatus.STEAK_NIGHT, EvidenceStatus.STEAK_GENERAL}
            and (steak_night_found or general_found)
        ):
            last_verified_at = as_of

        unique_menu_links = _unique_menu_labels(
            sorted(menu_links.values(), key=lambda link: not link.has_steak)
        )
        unique_pdf_links = _unique_menu_labels(
            sorted(pdf_links.values(), key=lambda link: not link.has_steak)
        )

        base_review_reasons = (
            set(venue.review_reasons)
            if resuming
            else {
                reason
                for reason in venue.review_reasons
                if reason not in {REVIEW_PDF_UNREADABLE, REVIEW_OCR_FAILED}
            }
        )
        if not truncated:
            base_review_reasons -= {"robots_blocked", "site_unreachable"}
        if truncated and attempts >= 2:
            base_review_reasons.add("crawl_truncated")
        final_review_reasons = sorted(
            asset_review_reasons | base_review_reasons
        )
        review_summary = venue.review_summary
        if final_review_reasons and llm is not None:
            summary = llm.summarise_review(
                name=venue.name,
                website=venue.website,
                evidence_status=evidence_status.value,
                review_reasons=[str(reason) for reason in final_review_reasons],
                evidence_urls=_review_evidence_urls(venue),
            )
            if summary is not None:
                review_summary = summary.summary
        elif not final_review_reasons:
            review_summary = None

        if partial_block:
            final_blocked_reason = partial_block_reason
            final_http_status = (
                partial_block_http_status
                if partial_block_http_status is not None
                else home_response.status
            )
        else:
            final_blocked_reason = None
            final_http_status = home_response.status

        common_updates: dict = {
            "last_checked_at": as_of,
            "attempts": attempts,
            "evidence_status": evidence_status,
            "last_verified_at": last_verified_at,
            "last_error": None,
            "blocked_reason": final_blocked_reason,
            "http_status": final_http_status,
            "content_hashes": content_hashes,
            "crawl_stats": CrawlStats(
                html=stats_html,
                pdfs=stats_pdfs,
                ocr_pages=stats_ocr_pages,
                images=stats_images,
                render_ms=render_ms,
            ),
            "quality_flags": quality_flags,
            "review_reasons": final_review_reasons,
            "review_summary": review_summary,
            "crawl_result": crawl_result,
            "caps_hit": caps_hit,
            "pending_links": pending_links,
            "menu_urls": unique_menu_links,
            "pdf_menu_urls": unique_pdf_links,
            "link_failures": link_failures,
            "llm_classification": observed_llm_classification,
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
    positive = venue.evidence_status in {
        EvidenceStatus.STEAK_NIGHT,
        EvidenceStatus.STEAK_GENERAL,
    }
    return venue.model_copy(
        update={
            "evidence_status": (
                venue.evidence_status if positive else EvidenceStatus.ERROR
            ),
            "last_verified_at": (
                venue.last_verified_at
                if venue.last_verified_at is not None or not positive
                else inferred_verified_date(venue)
            ),
            "crawl_result": CrawlResult.ERROR,
            "last_error": "scratch_free_space_low",
            "blocked_reason": None,
            "http_status": None,
            "review_reasons": [],
            "next_check_at": as_of,
        }
    )


def _detect_parked_change_signal(
    config: Config,
    venue: Venue,
    transport: Transport,
    limiter: DomainDelay,
    robots: RobotsPolicy,
    *,
    as_of: date,
) -> bool:
    """Check stored source signals for a parked Venue (SPEC §8.3)."""
    if not venue.website or not venue.content_hashes:
        return False
    stored_robots = venue.content_hashes.get("robots")
    try:
        current_robots = robots.hash_for(venue.website)
    except OfflineNetworkError:
        current_robots = None
    except Exception:
        current_robots = None
    if stored_robots and current_robots and current_robots != stored_robots:
        return True

    stored_sitemap = venue.content_hashes.get("sitemap")
    if stored_sitemap:
        current_sitemap = _sitemap_content_hash(
            config,
            transport,
            robots,
            venue.website,
            as_of=as_of,
            limiter=limiter,
        )
        if current_sitemap and current_sitemap != stored_sitemap:
            return True

    for key, stored_hash in venue.content_hashes.items():
        if key in {"robots", "sitemap", "homepage"}:
            continue
        if not key.startswith(("http://", "https://")):
            continue
        if key == venue.website:
            continue
        try:
            response = _fetch_page(
                config,
                transport,
                key,
                refresh=True,
                as_of=as_of,
                limiter=limiter,
            )
        except OfflineNetworkError:
            continue
        except Exception:
            continue
        if not 200 <= response.status < 300:
            continue
        if link_kind(key) in {"pdf", "image"}:
            digest = hashlib.sha256(response.raw_bytes()).hexdigest()
        else:
            digest = hashlib.sha256(response.body.encode("utf-8")).hexdigest()
        if f"sha256:{digest}" != stored_hash:
            return True
    return False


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
    refresh_llm: bool = False,
    renderer: Renderer | None = None,
    llm: LlmTriage | None = None,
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
    active_venues = {
        venue_id: venue
        for venue_id, venue in venues.items()
        if venue.publication_state
        not in {PublicationState.CLOSED, PublicationState.EXCLUDED}
    }
    planned_targets = [
        active_venues[venue_id]
        for venue_id in venue_ids
        if venue_id in active_venues
    ]
    planned_ids = {venue.id for venue in planned_targets}
    targets = (
        planned_targets[:max_venues]
        if max_venues is not None
        else list(planned_targets)
    )
    parked_candidates = [
        venue
        for venue in active_venues.values()
        if venue.id not in planned_ids
        and venue.website is not None
        and is_parked(venue, as_of)
    ]
    if not targets and not parked_candidates:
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
    if parked_candidates:
        woken: list[Venue] = []
        for parked in parked_candidates:
            try:
                changed = _detect_parked_change_signal(
                    config,
                    parked,
                    transport,
                    limiter,
                    robots,
                    as_of=as_of,
                )
            except OfflineNetworkError:
                changed = False
            if changed:
                woken_venue = wake_venue(parked, as_of)
                venues[parked.id] = woken_venue
                woken.append(woken_venue)
        if woken:
            # Persist the wake-up even if the per-run cap defers crawling it.
            write_venues(config, venues.values())
            remaining_slots = (
                None
                if max_venues is None
                else max(0, max_venues - len(targets))
            )
            added = woken if remaining_slots is None else woken[:remaining_slots]
            targets = targets + added
    if not targets:
        if isinstance(transport, HttpTransport):
            transport.close()
        update_run_record(
            config,
            as_of=as_of,
            stage="crawl",
            duration_ms=(time.perf_counter() - started_at) * 1000,
            budget=budget,
        )
        return 0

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
    active_llm = get_llm_triage(
        config,
        llm=llm,
        offline=offline,
        refresh_llm=refresh_llm,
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
                llm=active_llm,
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
            "llm_calls": active_llm.stats["calls"],
            "llm_cache_hits": active_llm.stats["cache_hits"],
            "llm_failures": active_llm.stats["failures"],
        },
    )
    return crawled
