from __future__ import annotations

import base64
import io
import json
from datetime import date
from pathlib import Path

from PIL import Image

from steakscout.assets import (
    REVIEW_OCR_FAILED,
    REVIEW_PDF_UNREADABLE,
    OcrOutcome,
    TesseractOcr,
    asset_cache_path,
    is_plausible_menu_image,
    process_image,
    process_pdf,
)
from steakscout.config import Config
from steakscout.crawl import crawl, link_priority
from steakscout.extract import extract
from steakscout.models import AppCategory, EvidenceStatus, Venue
from steakscout.state import read_venues, write_venues

HOME = "https://www.taylorslakeshotel.com.au/"


def make_pdf(pages: list[str]) -> bytes:
    """Build a small valid PDF with text or blank pages."""
    objects: dict[int, bytes] = {}
    next_id = 3
    page_ids: list[int] = []
    page_entries: list[tuple[int, bytes]] = []
    content_entries: list[tuple[int, bytes]] = []
    for text in pages:
        page_id, content_id = next_id, next_id + 1
        next_id += 2
        page_ids.append(page_id)
        if text:
            escaped = (
                text.replace("\\", "\\\\")
                .replace("(", "\\(")
                .replace(")", "\\)")
            )
            stream = f"BT /F1 18 Tf 72 720 Td ({escaped}) Tj ET".encode(
                "latin-1"
            )
        else:
            stream = b""
        content_entries.append((content_id, stream))
        page_entries.append(
            (
                page_id,
                (
                    "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                    "/Resources << /Font << /F1 << /Type /Font "
                    "/Subtype /Type1 /BaseFont /Helvetica >> >> >> "
                    f"/Contents {content_id} 0 R >>"
                ).encode("latin-1"),
            )
        )
    objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[2] = (
        f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>"
    ).encode("latin-1")
    for page_id, body in page_entries:
        objects[page_id] = body
    for content_id, stream in content_entries:
        objects[content_id] = (
            f"<< /Length {len(stream)} >>\nstream\n".encode("latin-1")
            + stream
            + b"\nendstream"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets: dict[int, int] = {}
    for obj_id in sorted(objects):
        offsets[obj_id] = len(out)
        out += f"{obj_id} 0 obj\n".encode("latin-1")
        out += objects[obj_id] + b"\nendobj\n"
    xref_offset = len(out)
    max_id = max(objects)
    out += f"xref\n0 {max_id + 1}\n".encode("latin-1")
    out += b"0000000000 65535 f \n"
    for obj_id in range(1, max_id + 1):
        out += f"{offsets[obj_id]:010d} 00000 n \n".encode("latin-1")
    out += (
        f"trailer\n<< /Size {max_id + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n"
    ).encode("latin-1")
    return bytes(out)


def png_bytes(width: int = 400, height: int = 400) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    return buffer.getvalue()


def _config(workspace: Path, **kwargs) -> Config:
    return Config(
        root=workspace,
        min_domain_delay_seconds=0.0,
        **kwargs,
    )


def _venue() -> Venue:
    return Venue(
        id="01J8Z6Q2M3N4P5R6S7T8V9W0A1",
        overture_id="ov-1",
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


def test_pdf_extracts_text_layer_first_and_ocrs_only_scanned_pages(
    workspace: Path,
) -> None:
    config = _config(workspace)
    pdf = make_pdf(["Every Tuesday night rump steak $25", ""])
    scratch = config.scratch_root / _venue().id
    ocr_calls: list[Path] = []

    def ocr(image_path: Path) -> OcrOutcome:
        ocr_calls.append(image_path)
        return OcrOutcome(text="Every Thursday night porterhouse $30")

    result = process_pdf(
        config,
        pdf,
        url="https://example.com/menu.pdf",
        label="Dinner Menu",
        remaining_ocr_pages=8,
        scratch_dir=scratch,
        ocr_runner=ocr,
    )

    assert not result.unreadable
    assert not result.ocr_failed
    assert [page.page_number for page in result.pages] == [1, 2]
    assert result.pages[0].source == "text_layer"
    assert "rump steak" in result.pages[0].text
    assert result.pages[1].source == "ocr"
    assert "porterhouse" in result.pages[1].text
    assert len(ocr_calls) == 1
    assert result.ocr_pages == 1

    # Raw bytes never remain in scratch and never enter the derived cache.
    assert not scratch.exists() or not list(scratch.rglob("*.pdf"))
    cache_path = asset_cache_path(config, result.sha256)
    assert cache_path.exists()
    cached_payload = cache_path.read_text(encoding="utf-8")
    assert "rump steak" in cached_payload
    assert "%PDF" not in cached_payload
    assert base64.b64encode(pdf[:20]).decode() not in cached_payload


def test_pdf_text_extraction_is_capped_at_30_pages(workspace: Path) -> None:
    config = _config(workspace)
    pdf = make_pdf([f"Menu item page {index} steak" for index in range(1, 36)])
    result = process_pdf(
        config,
        pdf,
        url="https://example.com/menu.pdf",
        label="Menu",
        remaining_ocr_pages=8,
        scratch_dir=config.scratch_root / _venue().id,
        ocr_runner=lambda _path: OcrOutcome(text=""),
    )
    assert len(result.pages) == 30
    assert result.pages[-1].page_number == 30


def test_pdf_ocr_cap_exceeded_skips_ocr_and_marks_cap(
    workspace: Path,
) -> None:
    config = _config(workspace)
    pdf = make_pdf(["" for _ in range(10)])
    calls: list[Path] = []

    def ocr(image_path: Path) -> OcrOutcome:
        calls.append(image_path)
        return OcrOutcome(text="rump steak")

    result = process_pdf(
        config,
        pdf,
        url="https://example.com/menu.pdf",
        label="Menu",
        remaining_ocr_pages=8,
        scratch_dir=config.scratch_root / _venue().id,
        ocr_runner=ocr,
    )

    assert result.cap_exceeded
    assert result.ocr_pages_required == 10
    assert result.ocr_pages == 8
    assert len(calls) == 8
    assert not asset_cache_path(config, result.sha256).exists()


def test_pdf_ocr_uses_highest_signal_pages_first(workspace: Path) -> None:
    config = _config(workspace)
    # Page 2 has a short steak fragment (below usable-text length) that gives
    # it the highest page-level signal despite page 1 being earlier.
    pdf = make_pdf(["no", "steak", "ok"])
    scratch = config.scratch_root / _venue().id
    overrides = {
        1: "Ordinary page",
        2: "Every Wednesday night rump steak $28",
        3: "Another page",
    }
    seen: list[int | None] = []

    def override(page_number: int | None, _index: int) -> str | None:
        seen.append(page_number)
        return overrides.get(page_number or 0)

    result = process_pdf(
        config,
        pdf,
        url="https://example.com/steak-night-menu.pdf",
        label="Steak Night Specials",
        remaining_ocr_pages=1,
        scratch_dir=scratch,
        ocr_override=override,
    )
    assert result.cap_exceeded
    assert result.ocr_pages == 1
    assert result.ocr_pages_required == 3
    assert seen == [2]
    assert any("rump steak" in page.text for page in result.pages)


def test_pdf_unreadable_and_ocr_failure_have_review_reasons(
    workspace: Path,
) -> None:
    config = _config(workspace)
    scratch = config.scratch_root / _venue().id

    unreadable = process_pdf(
        config,
        b"not a pdf at all",
        url="https://example.com/broken.pdf",
        label="Menu",
        remaining_ocr_pages=8,
        scratch_dir=scratch,
    )
    assert unreadable.unreadable
    assert REVIEW_PDF_UNREADABLE in unreadable.review_reasons

    pdf = make_pdf([""])
    failed = process_pdf(
        config,
        pdf,
        url="https://example.com/scan.pdf",
        label="Menu",
        remaining_ocr_pages=8,
        scratch_dir=scratch,
        ocr_runner=lambda _path: OcrOutcome(
            text="", ok=False, error="boom"
        ),
    )
    assert failed.ocr_failed
    assert REVIEW_OCR_FAILED in failed.review_reasons
    assert not asset_cache_path(config, failed.sha256).exists()
    # Failed assets still clean up scratch raw bytes.
    assert not scratch.exists() or not list(scratch.rglob("*.*"))


def test_image_ocr_skips_icons_and_decor_and_caches_result(
    workspace: Path,
) -> None:
    config = _config(workspace)
    scratch = config.scratch_root / _venue().id
    png = png_bytes()
    calls = 0

    def ocr(_path: Path) -> OcrOutcome:
        nonlocal calls
        calls += 1
        return OcrOutcome(text="Every Wednesday night scotch fillet $29")

    first = process_image(
        config,
        png,
        url="https://example.com/images/specials-menu.png",
        label="Specials Menu",
        scratch_dir=scratch,
        ocr_runner=ocr,
    )
    assert not first.skipped
    assert first.pages and "scotch fillet" in first.pages[0].text
    assert first.pages[0].page_number is None
    assert calls == 1
    assert asset_cache_path(config, first.sha256).exists()
    assert not list(scratch.rglob("*.png"))

    second = process_image(
        config,
        png,
        url="https://example.com/images/specials-menu.png",
        label="Specials Menu",
        scratch_dir=scratch,
        ocr_runner=ocr,
    )
    assert second.cached
    assert second.pages and "scotch fillet" in second.pages[0].text
    assert calls == 1  # immutable content cache avoided re-OCR

    icon = process_image(
        config,
        png_bytes(100, 100),
        url="https://example.com/images/icon-menu.png",
        label="Menu",
        scratch_dir=scratch,
        ocr_runner=ocr,
    )
    assert icon.skipped

    hero = process_image(
        config,
        png,
        url="https://example.com/images/menu-hero.png",
        label="Menu",
        scratch_dir=scratch,
        ocr_runner=ocr,
    )
    assert hero.skipped
    assert calls == 1


def test_tesseract_ocr_runs_bounded_subprocess(
    workspace: Path, monkeypatch
) -> None:
    import subprocess

    config = _config(workspace)
    calls: list[tuple] = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(
            args[0], 0, stdout="Every Tuesday night rump steak $25\n", stderr=""
        )

    monkeypatch.setattr("steakscout.assets.subprocess.run", fake_run)
    ocr = TesseractOcr(config, timeout_seconds=7.5)
    result = ocr(Path("scratch/page.png"))
    assert result.ok
    assert "rump steak" in result.text
    args, kwargs = calls[0]
    command = args[0]
    assert command[0] == "tesseract"
    assert command[1] == str(Path("scratch/page.png"))
    assert command[2] == "stdout"
    assert kwargs["timeout"] == 7.5
    assert kwargs["check"] is False
    assert "shell" not in kwargs

    # Blank successful OCR is not an OCR failure.
    monkeypatch.setattr(
        "steakscout.assets.subprocess.run",
        lambda *a, **k: subprocess.CompletedProcess(a[0], 0, stdout="", stderr=""),
    )
    blank = ocr(Path("scratch/blank.png"))
    assert blank.ok and blank.text == ""

    # Timeout is a bounded failure, not a crash.
    def timeout_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs["timeout"])

    monkeypatch.setattr("steakscout.assets.subprocess.run", timeout_run)
    timed_out = ocr(Path("scratch/page.png"))
    assert not timed_out.ok
    assert "TimeoutExpired" in (timed_out.error or "")


def test_successful_empty_ocr_is_not_failure(workspace: Path) -> None:
    config = _config(workspace)
    scratch = config.scratch_root / _venue().id
    pdf = make_pdf([""])
    pdf_result = process_pdf(
        config,
        pdf,
        url="https://example.com/scan.pdf",
        label="Menu",
        remaining_ocr_pages=8,
        scratch_dir=scratch,
        ocr_runner=lambda _path: OcrOutcome(text="", ok=True),
    )
    assert not pdf_result.ocr_failed
    assert pdf_result.review_reasons == ()
    assert pdf_result.pages == []

    image_result = process_image(
        config,
        png_bytes(),
        url="https://example.com/menu-photo.png",
        label="Menu Photo",
        scratch_dir=scratch,
        ocr_runner=lambda _path: OcrOutcome(text="", ok=True),
    )
    assert not image_result.ocr_failed
    assert image_result.review_reasons == ()


def test_image_ocr_failure_reports_ocr_failed(workspace: Path) -> None:
    config = _config(workspace)
    scratch = config.scratch_root / _venue().id
    result = process_image(
        config,
        png_bytes(),
        url="https://example.com/menu-photo.png",
        label="Menu Photo",
        scratch_dir=scratch,
        ocr_runner=lambda _path: OcrOutcome(
            text="", ok=False, error="ocr_down"
        ),
    )
    assert result.ocr_failed
    assert REVIEW_OCR_FAILED in result.review_reasons
    assert not scratch.exists() or not list(scratch.rglob("*.*"))


def test_asset_candidate_admission_and_plausible_image_filter() -> None:
    assert link_priority(
        "https://example.com/images/menu-photo.jpg", "Menu Photo"
    ) == "P2"
    assert link_priority(
        "https://example.com/images/specials-menu.png", "Specials"
    ) == "P1"
    assert link_priority(
        "https://example.com/images/logo.png", "Menu"
    ) is None
    assert link_priority(
        "https://example.com/images/menu-hero.jpg", "Menu"
    ) is None
    assert link_priority(
        "https://example.com/brochure.pdf", "About us"
    ) is None
    assert is_plausible_menu_image(
        "https://example.com/images/menu.png", "Dinner Menu"
    )
    assert not is_plausible_menu_image(
        "https://example.com/images/icon-menu.png", "Menu"
    )
    assert not is_plausible_menu_image(
        "https://example.com/images/menu-hero.png", "Menu"
    )
    assert not is_plausible_menu_image(
        "https://example.com/images/decor-flower.png", "Menu"
    )


def _prepare_asset_crawl(
    workspace: Path,
    responses: dict[str, object],
    *,
    links: str = (
        "<a href='/menus/dinner.pdf'>Dinner Menu</a>"
        "<a href='/images/specials-menu.png'>Specials Menu</a>"
    ),
) -> Config:
    http_dir = workspace / "fixtures" / "http"
    http_dir.mkdir(parents=True, exist_ok=True)
    (http_dir / "home.html").write_text(
        f"<html><body>{links}</body></html>",
        encoding="utf-8",
    )
    all_responses: dict[str, object] = {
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
        **responses,
    }
    (http_dir / "responses.json").write_text(
        json.dumps(all_responses), encoding="utf-8"
    )
    config = _config(workspace)
    venue = _venue()
    from steakscout.state import write_venues

    write_venues(config, [venue])
    queue_path = config.plan_queue_path
    queue_path.parent.mkdir(parents=True, exist_ok=True)
    queue_path.write_text(
        json.dumps({"as_of": "2026-12-21", "venue_ids": [venue.id]}),
        encoding="utf-8",
    )
    return config


def test_crawl_extracts_pdf_evidence_from_recorded_fixtures(
    workspace: Path,
) -> None:
    pdf = make_pdf(["Every Tuesday night rump steak $25", ""])
    responses = {
        "https://www.taylorslakeshotel.com.au/menus/dinner.pdf": {
            "status": 200,
            "headers": {"content-type": "application/pdf"},
            "body_base64": base64.b64encode(pdf).decode("ascii"),
            "ocr_pages": {2: "Every Wednesday night porterhouse $30"},
        },
    }
    config = _prepare_asset_crawl(
        workspace,
        responses,
        links="<a href='/menus/dinner.pdf'>Dinner Menu</a>",
    )

    assert crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21)) == 1
    venue = next(iter(read_venues(config).values()))
    assert venue.crawl_stats.pdfs == 1
    assert venue.crawl_stats.ocr_pages == 1
    assert venue.crawl_result is not None
    assert venue.crawl_result.value == "found"
    assert "ocr_failed" not in venue.review_reasons
    assert "pdf_unreadable" not in venue.review_reasons
    # Raw assets and rendered scratch pages are removed after the visit.
    assert not config.scratch_root.exists() or not any(
        config.scratch_root.rglob("*")
    )
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    pdf_asset = next(a for a in index["assets"] if a["kind"] == "pdf")
    assert [page["page_number"] for page in pdf_asset["pages"]] == [1, 2]
    assert pdf_asset["pages"][1]["source"] == "ocr"
    assert "%PDF" not in json.dumps(pdf_asset)

    extract(config, as_of=date(2026, 12, 21))
    extracted = next(iter(read_venues(config).values()))
    assert extracted.evidence_status == EvidenceStatus.STEAK_NIGHT
    pdf_special = next(
        s
        for s in extracted.specials
        if s.source_kind == "pdf" and s.page_number == 1
    )
    assert pdf_special.days == ["tue"]
    pdf_ocr_special = next(
        s
        for s in extracted.specials
        if s.source_kind == "pdf" and s.page_number == 2
    )
    assert pdf_ocr_special.days == ["wed"]


def test_crawl_extracts_image_ocr_evidence_and_skips_icons(
    workspace: Path,
) -> None:
    png = png_bytes()
    responses = {
        "https://www.taylorslakeshotel.com.au/images/specials-menu.png": {
            "status": 200,
            "headers": {"content-type": "image/png"},
            "body_base64": base64.b64encode(png).decode("ascii"),
            "ocr_text": "Every Thursday night scotch fillet $29",
        },
        "https://www.taylorslakeshotel.com.au/images/menu-hero.png": {
            "status": 200,
            "headers": {"content-type": "image/png"},
            "body_base64": base64.b64encode(png).decode("ascii"),
            "ocr_text": "Should never be OCR'd",
        },
    }
    config = _prepare_asset_crawl(
        workspace,
        responses,
        links=(
            "<a href='/images/specials-menu.png'>Specials Menu</a>"
            "<a href='/images/menu-hero.png'>Menu Hero</a>"
        ),
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = next(iter(read_venues(config).values()))
    assert venue.crawl_stats.images == 1
    assert venue.crawl_result is not None
    assert venue.crawl_result.value == "found"
    extract(config, as_of=date(2026, 12, 21))
    extracted = next(iter(read_venues(config).values()))
    assert extracted.evidence_status == EvidenceStatus.STEAK_NIGHT
    assert [(s.days, s.source_kind, s.page_number) for s in extracted.specials] == [
        (["thu"], "image_ocr", None)
    ]
    assert not any("never be OCR" in s.deal for s in extracted.specials)


def test_crawl_asset_failure_produces_unknown_with_review_reason(
    workspace: Path,
) -> None:
    responses = {
        "https://www.taylorslakeshotel.com.au/menus/dinner.pdf": {
            "status": 200,
            "headers": {"content-type": "application/pdf"},
            "body_base64": base64.b64encode(b"corrupt pdf").decode("ascii"),
        },
        "https://www.taylorslakeshotel.com.au/images/specials-menu.png": {
            "status": 200,
            "headers": {"content-type": "image/png"},
            "body_base64": base64.b64encode(b"not an image").decode("ascii"),
        },
    }
    config = _prepare_asset_crawl(
        workspace,
        responses,
        links=(
            "<a href='/menus/dinner.pdf'>Dinner Menu</a>"
            "<a href='/images/specials-menu.png'>Specials Menu</a>"
        ),
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = next(iter(read_venues(config).values()))
    assert "pdf_unreadable" in venue.review_reasons
    assert "ocr_failed" in venue.review_reasons
    assert venue.evidence_status == EvidenceStatus.UNKNOWN

    extract(config, as_of=date(2026, 12, 21))
    extracted = next(iter(read_venues(config).values()))
    assert extracted.evidence_status == EvidenceStatus.UNKNOWN
    assert extracted.evidence_status != EvidenceStatus.NO_STEAK

    # Even if the Venue carried positive evidence on an earlier run, a fresh
    # complete crawl whose asset failed must not become no_steak.
    write_venues(
        config,
        [extracted.model_copy(update={"evidence_status": EvidenceStatus.STEAK_NIGHT})],
    )
    extract(config, as_of=date(2026, 12, 21))
    retried = next(iter(read_venues(config).values()))
    assert retried.evidence_status == EvidenceStatus.UNKNOWN


def test_crawl_asset_size_cap_rejects_oversize_pdf(workspace: Path) -> None:
    pdf = make_pdf(["Every Tuesday night rump steak $25"])
    responses = {
        "https://www.taylorslakeshotel.com.au/menus/dinner.pdf": {
            "status": 200,
            "headers": {"content-type": "application/pdf"},
            "body_base64": base64.b64encode(pdf).decode("ascii"),
        },
    }
    _prepare_asset_crawl(
        workspace,
        responses,
        links="<a href='/menus/dinner.pdf'>Dinner Menu</a>",
    )
    config = Config(
        root=workspace,
        min_domain_delay_seconds=0.0,
        max_pdf_bytes=10,
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = next(iter(read_venues(config).values()))
    assert "pdf_bytes" in venue.caps_hit
    assert venue.crawl_stats.pdfs == 0


def test_crawl_asset_size_cap_rejects_oversize_image(workspace: Path) -> None:
    responses = {
        "https://www.taylorslakeshotel.com.au/images/specials-menu.png": {
            "status": 200,
            "headers": {"content-type": "image/png"},
            "body_base64": base64.b64encode(png_bytes()).decode("ascii"),
            "ocr_text": "Every Thursday night scotch fillet $29",
        },
    }
    _prepare_asset_crawl(
        workspace,
        responses,
        links="<a href='/images/specials-menu.png'>Specials Menu</a>",
    )
    config = Config(
        root=workspace,
        min_domain_delay_seconds=0.0,
        max_image_bytes=10,
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = next(iter(read_venues(config).values()))
    assert "image_bytes" in venue.caps_hit
    assert venue.crawl_stats.images == 0


def test_runtime_skipped_icon_does_not_consume_image_cap(
    workspace: Path,
) -> None:
    tiny = png_bytes(100, 100)
    responses = {
        "https://www.taylorslakeshotel.com.au/images/menu-photo.png": {
            "status": 200,
            "headers": {"content-type": "image/png"},
            "body_base64": base64.b64encode(tiny).decode("ascii"),
            "ocr_text": "Should not be OCR'd",
        },
    }
    config = _prepare_asset_crawl(
        workspace,
        responses,
        links="<a href='/images/menu-photo.png'>Menu Photo</a>",
    )
    crawl(config, offline=True, refresh=False, as_of=date(2026, 12, 21))
    venue = next(iter(read_venues(config).values()))
    assert venue.crawl_stats.images == 0
    index = json.loads(
        (config.crawl_cache_dir / f"{venue.id}.json").read_text(encoding="utf-8")
    )
    assert index.get("assets", []) == []
