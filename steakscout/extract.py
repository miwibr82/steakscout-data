from __future__ import annotations

import json
import time
from datetime import date
from typing import cast

from .config import Config
from .crawl import page_cache_path
from .render import read_render_cache
from .menu import (
    extract_specials_from_html,
    extract_specials_from_text,
    special_identity_key,
)
from .models import (
    REVIEW_OCR_FAILED,
    REVIEW_PDF_UNREADABLE,
    CrawlResult,
    EvidenceStatus,
    SourceKind,
    Special,
    Venue,
)
from .state import read_venues, update_run_record, write_venues

ASSET_FAILURE_REASONS = frozenset({REVIEW_PDF_UNREADABLE, REVIEW_OCR_FAILED})

SOURCE_BASE_CONFIDENCE: dict[str, float] = {
    "pdf": 0.82,
    "browser": 0.78,
    "static_html": 0.72,
    "image_ocr": 0.55,
}


def _load_crawl_index(config: Config, venue_id: str) -> dict:
    index_path = config.crawl_cache_dir / f"{venue_id}.json"
    if not index_path.exists():
        return {}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _crawl_pages(config: Config, venue_id: str) -> list[tuple[dict, str]]:
    index = _load_crawl_index(config, venue_id)
    if not index:
        return []
    pages: list[tuple[dict, str]] = []
    for page in index.get("pages", []):
        url = page.get("url")
        if not isinstance(url, str):
            continue
        body: str | None = None
        source_page = page
        if page.get("source_kind") == "browser":
            rendered = read_render_cache(
                config, url, relaxed_tls=bool(page.get("relaxed_tls"))
            )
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


def _crawl_asset_pages(
    config: Config, venue_id: str
) -> list[tuple[dict, dict]]:
    index = _load_crawl_index(config, venue_id)
    asset_pages: list[tuple[dict, dict]] = []
    for asset in index.get("assets", []):
        if not isinstance(asset, dict):
            continue
        if asset.get("kind") not in {"pdf", "image"}:
            continue
        for page in asset.get("pages", []):
            if isinstance(page, dict) and str(page.get("text") or "").strip():
                asset_pages.append((asset, page))
    return asset_pages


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
        if venue.crawl_result in {
            CrawlResult.BLOCKED,
            CrawlResult.ERROR,
            CrawlResult.TRUNCATED,
        }:
            # A visit that could not evaluate the Venue must not re-confirm
            # old evidence or reset its staleness clock (SPEC §6.2.1, §8.1.2).
            continue
        pages = _crawl_pages(config, venue.id)
        asset_pages = _crawl_asset_pages(config, venue.id)
        if not pages and not asset_pages:
            continue
        verified_at = venue.last_checked_at or as_of
        merged: dict[tuple, Special] = {}

        def merge_specials(found: list[Special]) -> None:
            for special in found:
                key = special_identity_key(special)
                existing = merged.get(key)
                if existing is None or SOURCE_BASE_CONFIDENCE.get(
                    special.source_kind, 0.30
                ) > SOURCE_BASE_CONFIDENCE.get(existing.source_kind, 0.30):
                    # Higher-confidence source keeps provenance (SPEC §7.1.2).
                    merged[key] = special

        for page, body in pages:
            label = str(page.get("label") or "Specials")
            raw_source_kind = page.get("source_kind")
            source_kind: SourceKind = (
                cast(SourceKind, raw_source_kind)
                if raw_source_kind
                in {"static_html", "browser", "pdf", "image_ocr"}
                else "static_html"
            )
            merge_specials(
                extract_specials_from_html(
                    body,
                    source_url=page["url"],
                    source_label=label,
                    source_kind=source_kind,
                    verified_at=verified_at,
                )
            )

        for asset, asset_page in asset_pages:
            label = str(asset.get("label") or "Menu")
            kind = str(asset.get("kind"))
            source_kind = "pdf" if kind == "pdf" else "image_ocr"
            page_number = (
                int(asset_page["page_number"])
                if kind == "pdf" and asset_page.get("page_number") is not None
                else None
            )
            merge_specials(
                extract_specials_from_text(
                    str(asset_page.get("text") or ""),
                    source_url=str(asset.get("url") or venue.website or ""),
                    source_label=label,
                    source_kind=source_kind,  # type: ignore[arg-type]
                    verified_at=verified_at,
                    page_number=page_number,
                )
            )

        specials: list[Special] = list(merged.values())

        asset_failure = bool(set(venue.review_reasons) & ASSET_FAILURE_REASONS)
        positive = venue.evidence_status in {
            EvidenceStatus.STEAK_NIGHT,
            EvidenceStatus.STEAK_GENERAL,
        }
        preserved_evidence = positive and bool(
            venue.specials or venue.steak_items
        )
        updates: dict = {}
        if specials:
            updates["specials"] = specials
            updates["evidence_status"] = EvidenceStatus.STEAK_NIGHT
            updates["offer_confidence"] = max(
                SOURCE_BASE_CONFIDENCE.get(special.source_kind, 0.30)
                for special in specials
            )
            updates["last_verified_at"] = verified_at
        elif asset_failure and not (
            venue.crawl_result == CrawlResult.FOUND
            and venue.evidence_status == EvidenceStatus.STEAK_GENERAL
        ):
            # Unreadable PDF / OCR failure never becomes no_steak (issue #10).
            # If the Venue already carries positive evidence, keep it so a
            # failed subpage never overrides existing evidence (issue #12).
            if not preserved_evidence:
                updates["specials"] = []
                updates["evidence_status"] = EvidenceStatus.UNKNOWN
                updates["offer_confidence"] = None
        elif venue.crawl_result == CrawlResult.COMPLETE:
            if "partial_block" in venue.quality_flags:
                if not preserved_evidence:
                    # A high-priority uninspected page prevents a no-evidence
                    # result from becoming no_steak/T5 (SPEC §8.1.1).
                    updates["specials"] = []
                    updates["evidence_status"] = EvidenceStatus.UNKNOWN
                    updates["offer_confidence"] = None
                # Otherwise keep the existing evidence unchanged.
            else:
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
