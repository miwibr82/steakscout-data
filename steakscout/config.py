from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from .errors import SteakScoutError

DEFAULT_OVERTURE_RELEASE = "2026-12-16.0"
DEFAULT_ASGS_EDITION = "4"
USER_AGENT = (
    "SteakScoutBot/1.0 "
    "(+https://github.com/miwibr82/steakscout-data; weekly venue data)"
)

# Browser escalation bounds (SPEC §6.1.1, §6.2, §8.6, issue #9).
RENDERER_VERSION = "chromium-headless-shell-v1"
RENDER_TIMEOUT_MS = 20_000
RENDER_TIMEOUT_RETRY_MS = 30_000
BROWSER_WORKER_COUNT = 2
RENDER_RECYCLE_PAGES = 25
RENDER_MAX_RSS_BYTES = int(1.5 * 1024 * 1024 * 1024)
MIN_SCRATCH_FREE_BYTES = 2 * 1024 * 1024 * 1024

# Playbook request policy (SPEC §6.2.1, issue #12).
HTTP_TIMEOUT_SECONDS = 10.0
HTTP_TIMEOUT_RETRY_SECONDS = 20.0
RATE_LIMIT_PERSIST_ATTEMPTS = 3
STALE_TIER_FACTOR = 4
DEFAULT_SITEMAP_PATH = "/sitemap.xml"

# Optional Workers AI triage (SPEC §6.4, §8.6; issue #11).
DEFAULT_LLM_MODEL = "@cf/meta/llama-3.1-8b-instruct-fp8-fast"
DEFAULT_LLM_BASE_URL = "https://api.cloudflare.com/client/v4"
DEFAULT_LLM_MAX_CALLS = 25
DEFAULT_LLM_TIMEOUT_SECONDS = 15.0

# Manifest order is [south, west, north, east] per SPEC §11.2.
NATIONAL_BOUNDS = (-43.7, 112.9, -10.6, 153.6)
TRIAL_BBOX = (-37.82, 144.75, -37.65, 144.99)

# Approximate state/territory bounding boxes for discovery selectors.
STATE_BBOXES: dict[str, tuple[float, float, float, float]] = {
    "VIC": (-39.2, 140.95, -33.98, 150.0),
    "NSW": (-37.5, 140.99, -28.15, 153.7),
    "QLD": (-29.2, 138.0, -9.9, 153.6),
    "SA": (-38.1, 129.0, -25.9, 141.0),
    "WA": (-35.2, 112.9, -13.7, 129.0),
    "TAS": (-43.7, 143.8, -39.2, 148.5),
    "ACT": (-35.95, 148.75, -35.1, 149.4),
    "NT": (-26.0, 129.0, -10.9, 138.0),
}

# Tier re-check cadence in days (SPEC §8.3): T1/T5 park 6–12 months (180 d),
# T2 escalates immediately, T3 is weekly and T4 monthly. Used by schedule.py.
TIER_INTERVAL_DAYS: dict[str, int] = {
    "T1": 180,
    "T2": 0,
    "T3": 7,
    "T4": 30,
    "T5": 180,
}
# Blocked/error backoff waits in days after each failed attempt (SPEC §8.1.1,
# §8.3: 1 d → 7 d → 30 d, then park). Used by schedule.backoff_days.
BLOCKED_BACKOFF_DAYS: tuple[int, ...] = (1, 7, 30)
# Park duration in days after backoff is exhausted (SPEC §8.3: 6–12 months);
# used for parked blocked/error venues and second consecutive truncations.
PARK_AFTER_FAILURES_DAYS = 180
# Minimum per-domain request delay in seconds (SPEC §6.1, issue #7: >= 1 s,
# shared across every Venue on the same domain). Used by crawl.DomainDelay.
MIN_DOMAIN_DELAY_SECONDS = 1.0


@dataclass(frozen=True)
class Bbox:
    south: float
    west: float
    north: float
    east: float

    @classmethod
    def from_csv(cls, value: str) -> "Bbox":
        parts = [part.strip() for part in value.split(",")]
        if len(parts) != 4:
            raise ValueError("bbox must be south,west,north,east")
        south, west, north, east = (float(part) for part in parts)
        if south > north or west > east:
            raise ValueError("bbox minimums must not exceed maximums")
        return cls(south=south, west=west, north=north, east=east)

    def contains(self, lat: float, lon: float) -> bool:
        return self.south <= lat <= self.north and self.west <= lon <= self.east

    @property
    def hash(self) -> str:
        key = f"{self.south},{self.west},{self.north},{self.east}"
        return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


_RELEASE_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._-]*$")


def validate_release(release: str) -> str:
    value = release.strip()
    if not value or ".." in value or not _RELEASE_RE.match(value):
        raise SteakScoutError(f"Invalid Overture release: {release}")
    return value


def resolve_bbox_selector(
    config: "Config",
    *,
    bbox: Bbox | str | None = None,
    state: str | None = None,
    metro: str | None = None,
) -> Bbox:
    """Resolve the mutually exclusive bbox/state/metro discovery selectors."""
    selectors = [value is not None for value in (bbox, state, metro)]
    if sum(selectors) > 1:
        raise SteakScoutError("--bbox, --state and --metro are mutually exclusive")
    if bbox is not None:
        if isinstance(bbox, Bbox):
            return bbox
        try:
            return Bbox.from_csv(bbox)
        except ValueError as exc:
            raise SteakScoutError(str(exc)) from exc
    if metro is not None:
        preset = metro.strip().lower()
        if preset != "melbourne":
            raise SteakScoutError(f"Unknown metro preset: {metro}")
        return config.trial_bbox
    if state is not None:
        code = state.strip().upper()
        if code not in STATE_BBOXES:
            raise SteakScoutError(f"Unknown state selector: {state}")
        return Bbox(*STATE_BBOXES[code])
    return config.trial_bbox


@dataclass(frozen=True)
class Config:
    root: Path = Path(".")
    overture_release: str = DEFAULT_OVERTURE_RELEASE
    national_bounds: Bbox = Bbox(*NATIONAL_BOUNDS)
    trial_bbox: Bbox = Bbox(*TRIAL_BBOX)
    user_agent: str = USER_AGENT
    # Per-Venue crawl caps (SPEC §6.1). Caps are retried 1.5x on resume
    # from pending_links (SPEC §6.1.2).
    max_html_pages: int = 8
    max_pdfs: int = 5
    max_ocr_pages: int = 8
    max_images: int = 8
    max_html_bytes: int = 3 * 1024 * 1024
    max_pdf_bytes: int = 15 * 1024 * 1024
    max_image_bytes: int = 12 * 1024 * 1024
    # PDF/image assets (SPEC §6.1; issue #10): text layers are free up to 30
    # pages per PDF; OCR is bounded per Venue and per subprocess.
    max_pdf_pages: int = 30
    ocr_timeout_seconds: float = 20.0
    tesseract_command: str = "tesseract"
    # Per-visit wall-clock cap (caps/resume); distinct from the per-page
    # browser navigation timeout below.
    max_render_ms: int = 20_000
    min_domain_delay_seconds: float = MIN_DOMAIN_DELAY_SECONDS
    renderer_version: str = RENDERER_VERSION
    render_timeout_ms: int = RENDER_TIMEOUT_MS
    render_timeout_retry_ms: int = RENDER_TIMEOUT_RETRY_MS
    http_timeout_seconds: float = HTTP_TIMEOUT_SECONDS
    http_timeout_retry_seconds: float = HTTP_TIMEOUT_RETRY_SECONDS
    rate_limit_persist_attempts: int = RATE_LIMIT_PERSIST_ATTEMPTS
    browser_workers: int = BROWSER_WORKER_COUNT
    render_recycle_pages: int = RENDER_RECYCLE_PAGES
    render_max_rss_bytes: int = RENDER_MAX_RSS_BYTES
    min_scratch_free_bytes: int = MIN_SCRATCH_FREE_BYTES
    # Optional Workers AI triage (SPEC §6.4, §8.6). Credentials fall back to
    # CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_AI_TOKEN; without both, the pipeline
    # stays rules-only.
    llm_account_id: str | None = None
    llm_api_token: str | None = None
    llm_model: str = DEFAULT_LLM_MODEL
    llm_base_url: str = DEFAULT_LLM_BASE_URL
    llm_max_calls: int = DEFAULT_LLM_MAX_CALLS
    llm_timeout_seconds: float = DEFAULT_LLM_TIMEOUT_SECONDS

    @classmethod
    def for_workspace(cls, root: Path | str = ".") -> "Config":
        return cls(root=Path(root))

    @property
    def fixtures_dir(self) -> Path:
        return self.root / "fixtures"

    @property
    def overture_fixture(self) -> Path:
        return self.fixtures_dir / "overture.jsonl"

    @property
    def brands_config_path(self) -> Path:
        # Mirror the repo layout (SPEC §18): a workspace's own
        # steakscout/brands.yaml overrides the packaged curated copy.
        local = self.root / "steakscout" / "brands.yaml"
        if local.exists():
            return local
        return Path(__file__).with_name("brands.yaml")

    @property
    def http_fixture(self) -> Path:
        return self.fixtures_dir / "http" / "responses.json"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def venues_dir(self) -> Path:
        return self.state_dir / "venues"

    @property
    def runs_dir(self) -> Path:
        return self.state_dir / "runs"

    @property
    def cache_dir(self) -> Path:
        return self.root / ".cache"

    @property
    def overture_cache_dir(self) -> Path:
        return self.cache_dir / "overture"

    def overture_extract_path(self, release: str, bbox: Bbox) -> Path:
        return self.overture_cache_dir / release / f"{bbox.hash}.jsonl"

    @property
    def geo_cache_dir(self) -> Path:
        return self.cache_dir / "geo"

    def geo_cache_path(self, edition: str = DEFAULT_ASGS_EDITION) -> Path:
        return self.geo_cache_dir / f"asgs-ed{edition}-sal-poa.parquet"

    @property
    def geo_fixture_dir(self) -> Path:
        return self.fixtures_dir / "geo"

    @property
    def http_cache_dir(self) -> Path:
        return self.cache_dir / "http"

    @property
    def render_cache_dir(self) -> Path:
        return self.cache_dir / "render"

    @property
    def asset_cache_dir(self) -> Path:
        return self.cache_dir / "assets"

    @property
    def render_fixture(self) -> Path:
        return self.fixtures_dir / "render" / "responses.json"

    @property
    def llm_cache_dir(self) -> Path:
        return self.cache_dir / "llm"

    @property
    def llm_fixture(self) -> Path:
        return self.fixtures_dir / "llm" / "responses.json"

    @property
    def scratch_root(self) -> Path:
        # SPEC §6.1.1: per-Venue scratch lives under $RUNNER_TEMP/sn/<venue-id>;
        # locally fall back to .cache/scratch/<venue-id>.
        runner_temp = os.environ.get("RUNNER_TEMP")
        if runner_temp:
            return Path(runner_temp) / "sn"
        return self.cache_dir / "scratch"

    @property
    def crawl_cache_dir(self) -> Path:
        return self.cache_dir / "crawl"

    @property
    def plan_queue_path(self) -> Path:
        return self.cache_dir / "plan.json"


def resolve_as_of(value: date | None) -> date:
    """Fix the pipeline clock to a reproducible UTC date."""
    if value is not None:
        return value
    return datetime.now(timezone.utc).date()
