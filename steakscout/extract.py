from __future__ import annotations

import json
import time
from datetime import date
from typing import cast

from .config import Config
from .crawl import page_cache_path
from .render import read_render_cache
from .menu import extract_specials_from_html, special_identity_key
from .models import CrawlResult, EvidenceStatus, SourceKind, Special, Venue
from .state import read_venues, update_run_record, write_venues

SOURCE_BASE_CONFIDENCE: dict[str, float] = {
    "pdf": 0.82,
    "browser": 0.78,
    "static_html": 0.72,
    "image_ocr": 0.55,
}


def _crawl_pages(config: Config, venue_id: str) -> list[tuple[dict, str]]:
    index_path = config.crawl_cache_dir / f"{venue_id}.json"
    if not index_path.exists():
        return []
    try:
        index = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    pages: list[tuple[dict, str]] = []
    for page in index.get("pages", []):
        url = page.get("url")
        if not isinstance(url, str):
            continue
        body: str | None = None
        source_page = page
        if page.get("source_kind") == "browser":
            rendered = read_render_cache(config, url)
            if rendered is not None:
                body = rendered.html
            else:
                # A missing/pruned render must never masquerade as browser
                # evidence; fall back to the static body with its true kind.
                source_page = {**page, "source_kind": "static_html"}
        if body is None:
            cache_file = page_cache_path(config, url)
            if not cache_file.exists():
                continue
            try:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
            except json.JSONDecodeError:
                continue
            candidate = cached.get("body")
            if isinstance(candidate, str):
                body = candidate
        if body is not None:
            pages.append((source_page, body))
    return pages


def extract(
    config: Config,
    *,
    as_of: date,
    ruleset_version: str | None = None,
) -> int:
    del ruleset_version  # Extraction cache keying arrives with a later ticket.
    started_at = time.perf_counter()
    venues = read_venues(config)
    processed = 0
    for venue in venues.values():
        pages = _crawl_pages(config, venue.id)
        if not pages:
            continue
        verified_at = venue.last_checked_at or as_of
        merged: dict[tuple, Special] = {}
        for page, body in pages:
            label = str(page.get("label") or "Specials")
            raw_source_kind = page.get("source_kind")
            source_kind: SourceKind = (
                cast(SourceKind, raw_source_kind)
                if raw_source_kind
                in {"static_html", "browser", "pdf", "image_ocr"}
                else "static_html"
            )
            for special in extract_specials_from_html(
                body,
                source_url=page["url"],
                source_label=label,
                source_kind=source_kind,
                verified_at=verified_at,
            ):
                key = special_identity_key(special)
                existing = merged.get(key)
                if existing is None or SOURCE_BASE_CONFIDENCE.get(
                    special.source_kind, 0.30
                ) > SOURCE_BASE_CONFIDENCE.get(existing.source_kind, 0.30):
                    # Higher-confidence source keeps provenance (SPEC §7.1.2).
                    merged[key] = special
        specials: list[Special] = list(merged.values())

        updates: dict = {}
        if specials:
            updates["specials"] = specials
            updates["evidence_status"] = EvidenceStatus.STEAK_NIGHT
            updates["offer_confidence"] = max(
                SOURCE_BASE_CONFIDENCE.get(special.source_kind, 0.30)
                for special in specials
            )
        elif venue.crawl_result == CrawlResult.COMPLETE:
            updates["specials"] = []
            updates["evidence_status"] = EvidenceStatus.NO_STEAK
            updates["offer_confidence"] = None
        venues[venue.id] = venue.model_copy(update=updates)
        processed += 1

    if processed:
        write_venues(config, venues.values())
    update_run_record(
        config,
        as_of=as_of,
        stage="extract",
        duration_ms=(time.perf_counter() - started_at) * 1000,
    )
    return processed
