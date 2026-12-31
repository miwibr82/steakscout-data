from __future__ import annotations

import json
from collections import defaultdict
from datetime import date
from typing import Any, Iterable

from .config import Config
from .errors import SteakScoutError
from .identity import state_shard_name
from .models import (
    CrawlResult,
    EvidenceStatus,
    ExclusionReason,
    PublicationState,
    Venue,
)


def read_venues(config: Config) -> dict[str, Venue]:
    venues: dict[str, Venue] = {}
    if not config.venues_dir.exists():
        return venues
    for shard in sorted(config.venues_dir.glob("*.jsonl")):
        with shard.open("r", encoding="utf-8") as handle:
            for line_number, line in enumerate(handle, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    venue = Venue.model_validate_json(stripped)
                except Exception as exc:  # pragma: no cover - defensive context
                    raise SteakScoutError(
                        f"Invalid state record in {shard.name}:{line_number}: {exc}"
                    ) from exc
                venues[venue.id] = venue
    return venues


def write_venues(config: Config, venues: Iterable[Venue]) -> None:
    grouped: dict[str, list[Venue]] = defaultdict(list)
    for venue in venues:
        grouped[state_shard_name(venue.state)].append(venue)

    directory = config.venues_dir
    directory.mkdir(parents=True, exist_ok=True)

    for shard_name, shard_venues in sorted(grouped.items()):
        path = directory / f"{shard_name}.jsonl"
        shard_venues.sort(key=lambda venue: venue.id)
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            for venue in shard_venues:
                handle.write(venue.model_dump_json(by_alias=True))
                handle.write("\n")

    # Empty shards are never committed (SPEC §8.5).
    for existing in directory.glob("*.jsonl"):
        if existing.stem not in grouped:
            existing.unlink()


def build_funnel(venues: Iterable[Venue]) -> dict[str, Any]:
    venue_list = list(venues)
    excluded_counts = {reason.value: 0 for reason in ExclusionReason}
    excluded_total = 0
    for venue in venue_list:
        if (
            venue.publication_state == PublicationState.EXCLUDED
            and venue.exclusion_reason is not None
        ):
            excluded_counts[venue.exclusion_reason.value] += 1
            excluded_total += 1
    crawled_static = sum(
        1
        for venue in venue_list
        if venue.last_checked_at is not None and venue.crawl_result is not None
    )
    return {
        "discovered": len(venue_list),
        "excluded": excluded_counts,
        "plausible": len(venue_list) - excluded_total,
        "crawled": crawled_static,
        "crawled_static": crawled_static,
        "crawled_browser": sum(
            1 for venue in venue_list if venue.rendered_with_browser
        ),
        "evidence_found": sum(
            1
            for venue in venue_list
            if venue.evidence_status
            in {EvidenceStatus.STEAK_NIGHT, EvidenceStatus.STEAK_GENERAL}
        ),
        "published": sum(
            1
            for venue in venue_list
            if venue.publication_state == PublicationState.PUBLISHED
        ),
    }


def build_error_counts(venues: Iterable[Venue]) -> dict[str, int]:
    venue_list = list(venues)
    return {
        "blocked": sum(
            1 for venue in venue_list if venue.evidence_status == EvidenceStatus.BLOCKED
        ),
        "error": sum(
            1 for venue in venue_list if venue.evidence_status == EvidenceStatus.ERROR
        ),
        "crawl_blocked": sum(
            1
            for venue in venue_list
            if venue.crawl_result == CrawlResult.BLOCKED
        ),
        "crawl_error": sum(
            1 for venue in venue_list if venue.crawl_result == CrawlResult.ERROR
        ),
        "with_last_error": sum(
            1 for venue in venue_list if venue.last_error is not None
        ),
    }


def _budget_usage(checked_today: Iterable[Venue]) -> dict[str, Any]:
    venues = list(checked_today)
    return {
        "venues_crawled": len(venues),
        "html_pages": sum(venue.crawl_stats.html for venue in venues),
        "pdfs": sum(venue.crawl_stats.pdfs for venue in venues),
        "ocr_pages": sum(venue.crawl_stats.ocr_pages for venue in venues),
        "images": sum(venue.crawl_stats.images for venue in venues),
        "render_ms": sum(venue.crawl_stats.render_ms for venue in venues),
        # Filled in by the crawl stage; later stages preserve the recorded use.
        "browser_minutes": 0.0,
        "bytes": 0,
    }


def update_run_record(
    config: Config,
    *,
    as_of: date,
    stage: str,
    duration_ms: float,
    budget: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge a stage's timing and current funnel into state/runs/<date>.json."""
    path = config.runs_dir / f"{as_of.isoformat()}.json"
    existing: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except json.JSONDecodeError:
            existing = {}

    venues = list(read_venues(config).values())
    checked_today = [
        venue
        for venue in venues
        if venue.last_checked_at == as_of and venue.crawl_result is not None
    ]
    timings = dict(existing.get("timings") or {})
    timings[stage] = round(duration_ms, 3)

    previous_budget = dict(existing.get("budget") or {})
    merged_budget: dict[str, Any] = {
        "max_venues": previous_budget.get("max_venues"),
        "max_browser_minutes": previous_budget.get("max_browser_minutes"),
        "max_bytes": previous_budget.get("max_bytes"),
        **_budget_usage(checked_today),
    }
    for usage_key in ("browser_minutes", "bytes"):
        if usage_key in previous_budget:
            merged_budget[usage_key] = previous_budget[usage_key]
    if budget:
        for key, value in budget.items():
            if value is not None:
                merged_budget[key] = value

    cap_hits: dict[str, int] = defaultdict(int)
    for venue in checked_today:
        for cap in venue.caps_hit:
            cap_hits[cap] += 1

    record: dict[str, Any] = {
        "date": as_of.isoformat(),
        "funnel": build_funnel(venues),
        "timings": timings,
        "error_counts": build_error_counts(checked_today),
        "budget": merged_budget,
        "cap_hits": dict(sorted(cap_hits.items())),
        "truncated_unknown": sum(
            1
            for venue in checked_today
            if venue.crawl_result == CrawlResult.TRUNCATED
            and venue.evidence_status == EvidenceStatus.UNKNOWN
        ),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(
        json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    tmp_path.replace(path)
    return record
