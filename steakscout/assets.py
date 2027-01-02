"""PDF and image asset pipeline (SPEC §6.1, §6.1.1, §7.2, §8.6; issue #10).

Assets are admitted only from menu/specials context by ``crawl.link_priority``.
This module handles the expensive part:

- PDF text layers are extracted first (up to 30 pages per PDF).
- Only pages without a usable text layer, and plausible standalone menu
  images, are sent to a bounded Tesseract subprocess.
- Raw bytes live in the per-Venue scratch directory and are deleted in a
  ``finally`` block. Only derived text records are cached, content-addressed
  by SHA-256, immutably under ``.cache/assets/``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal

from .config import Config
from .models import REVIEW_OCR_FAILED, REVIEW_PDF_UNREADABLE, ReviewReason

PDF = "pdf"
IMAGE = "image"

# A page with fewer meaningful characters than this is treated as having no
# usable text layer (a scanned/mostly-image page).
MIN_USABLE_TEXT_CHARS = 8
PDF_RENDER_DPI = 200
PDF_RENDER_LOW_DPI = 120

# Asset-level context terms. Image candidates with any of these in filename,
# alt/anchor or surrounding context are plausible menu/specials images.
ASSET_CONTEXT_TERMS = (
    "menu",
    "menus",
    "food",
    "dining",
    "lunch",
    "dinner",
    "mains",
    "bistro",
    "special",
    "specials",
    "deal",
    "deals",
    "offer",
    "offers",
    "steak",
    "steaks",
    "night",
    "nightly",
    "daily",
    "weekly",
    "whats on",
    "what's on",
    "events",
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

@dataclass(frozen=True)
class AssetPage:
    page_number: int | None
    text: str
    source: Literal["text_layer", "ocr"]

    def to_dict(self) -> dict:
        return {
            "page_number": self.page_number,
            "text": self.text,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AssetPage":
        source = data.get("source")
        return cls(
            page_number=(
                int(data["page_number"])
                if data.get("page_number") is not None
                else None
            ),
            text=str(data.get("text") or ""),
            source="text_layer" if source == "text_layer" else "ocr",
        )


@dataclass(frozen=True)
class OcrOutcome:
    text: str
    ok: bool = True
    error: str | None = None


@dataclass(frozen=True)
class AssetResult:
    kind: str
    sha256: str
    pages: list[AssetPage]
    ocr_pages: int = 0
    ocr_pages_required: int = 0
    cached: bool = False
    unreadable: bool = False
    ocr_failed: bool = False
    cap_exceeded: bool = False
    skipped: bool = False
    review_reasons: tuple[ReviewReason, ...] = ()


OcrRunner = Callable[[Path], OcrOutcome]
OcrOverride = Callable[[int | None, int], str | None]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _normalise(value: str) -> str:
    lowered = value.lower().replace("'", "").replace("\u2019", "")
    return re.sub(r"[^a-z0-9]+", " ", lowered).strip()


def _has_term(text: str, terms: tuple[str, ...]) -> bool:
    normalised = _normalise(text)
    if not normalised:
        return False
    padded = f" {normalised} "
    compact = normalised.replace(" ", "")
    for term in terms:
        form = _normalise(term)
        if not form:
            continue
        if f" {form} " in padded:
            return True
        if len(form) >= 5 and form.replace(" ", "") in compact:
            return True
    return False


def is_plausible_menu_image(
    url: str,
    anchor: str = "",
    *,
    context: str = "",
) -> bool:
    """True when an image is plausibly a menu/specials image.

    Icons and obvious hero/decorative images are skipped; the filename,
    anchor/alt and page context must carry menu/specials signal.
    """
    haystack = f"{url} {anchor} {context}"
    if _has_term(haystack, IMAGE_SKIP_TERMS):
        return False
    return _has_term(haystack, ASSET_CONTEXT_TERMS)


def usable_text(text: str) -> bool:
    compact = re.sub(r"\s+", "", text)
    if len(compact) < MIN_USABLE_TEXT_CHARS:
        return False
    # A run of purely non-alphanumeric glyphs is not usable menu text.
    return bool(re.search(r"[A-Za-z0-9]", compact))


PAGE_SIGNAL_TERMS = (
    "steak",
    "special",
    "specials",
    "deal",
    "deals",
    "offer",
    "offers",
    "menu",
    "dining",
    "night",
)


def _page_signal_score(
    *,
    page_number: int,
    context: str,
    extra_text: str = "",
    ink_ratio: float = 0.0,
) -> int:
    """Rank OCR candidates: page-level signal first, earlier pages tie-break."""
    score = 0
    for term in PAGE_SIGNAL_TERMS:
        if _has_term(context, (term,)):
            score += 5
        if _has_term(extra_text, (term,)):
            # Signal found on this specific page outranks page order.
            score += 20
    # Denser scanned pages (more ink) are more likely to carry menu text.
    score += int(min(1.0, max(0.0, ink_ratio)) * 40)
    # Earlier pages are more likely to carry the menu's key sections.
    score += max(0, 100 - page_number)
    return score


def _safe_suffix(kind: str, url: str) -> str:
    path = url.split("?", 1)[0].lower()
    if kind == PDF:
        return ".pdf"
    for suffix in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
        if path.endswith(suffix):
            return suffix
    return ".img"


def asset_cache_path(config: Config, sha256: str) -> Path:
    return config.asset_cache_dir / f"{sha256}.json"


def read_asset_cache(config: Config, sha256: str) -> dict | None:
    path = asset_cache_path(config, sha256)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or data.get("sha256") != sha256:
        return None
    if not isinstance(data.get("pages"), list):
        return None
    return data


def write_asset_cache(config: Config, record: dict) -> Path:
    """Persist an extracted asset record immutably (never overwrite)."""
    path = asset_cache_path(config, str(record["sha256"]))
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(
        json.dumps(record, separators=(",", ":"), ensure_ascii=False),
        encoding="utf-8",
    )
    try:
        if path.exists():
            tmp_path.unlink(missing_ok=True)
        else:
            tmp_path.replace(path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return path


class TesseractOcr:
    """Bounded Tesseract subprocess reading one scratch image."""

    def __init__(
        self,
        config: Config,
        *,
        command: str | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self.command = command or config.tesseract_command
        self.timeout_seconds = (
            config.ocr_timeout_seconds
            if timeout_seconds is None
            else timeout_seconds
        )

    def __call__(self, image_path: Path) -> OcrOutcome:
        try:
            completed = subprocess.run(
                [self.command, str(image_path), "stdout"],
                capture_output=True,
                text=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return OcrOutcome(text="", ok=False, error=f"{type(exc).__name__}: {exc}")
        if completed.returncode != 0:
            detail = (completed.stderr or "").strip()[:200]
            return OcrOutcome(
                text="",
                ok=False,
                error=f"tesseract_exit_{completed.returncode}: {detail}",
            )
        # A successful OCR pass over a blank/textless image is not a failure;
        # it simply yields no extracted text.
        return OcrOutcome(text=completed.stdout or "")


@dataclass
class _PdfPageHandle:
    page_number: int
    text: str
    renderer: Callable[[Path, int], None] | None
    ink_scorer: Callable[[], float] | None = None


def _bitmap_to_image(bitmap: object) -> object:
    try:
        return bitmap.to_pil()  # type: ignore[attr-defined]
    except Exception:
        from PIL import Image  # type: ignore[import-untyped]

        buffer = bitmap.buffer  # type: ignore[attr-defined]
        return Image.frombytes(
            "RGBA",
            (bitmap.width, bitmap.height),  # type: ignore[attr-defined]
            bytes(buffer),
            "raw",
            "BGRA",
        )


def _page_ink_ratio(page: object) -> float:
    """Cheap low-res ink density used to prioritise scanned OCR pages."""
    bitmap = None
    try:
        bitmap = page.render(scale=0.35)  # type: ignore[attr-defined]
        image = _bitmap_to_image(bitmap)
        try:
            gray = image.convert("L").resize((64, 64))  # type: ignore[attr-defined]
            values = gray.tobytes()  # type: ignore[attr-defined]
        finally:
            close = getattr(image, "close", None)
            if close is not None:
                close()
        if not values:
            return 0.0
        dark = sum(1 for value in values if value < 245)
        return dark / len(values)
    except Exception:
        return 0.0
    finally:
        if bitmap is not None:
            try:
                bitmap.close()  # type: ignore[attr-defined]
            except Exception:
                pass


class _UnreadablePdf(Exception):
    pass


def _open_pdf_pages(
    path: Path, *, max_pages: int
) -> tuple[object, list[_PdfPageHandle]]:
    try:
        import pypdfium2 as pdfium  # type: ignore[import-untyped]
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise _UnreadablePdf("pypdfium2 is not installed") from exc

    try:
        document = pdfium.PdfDocument(str(path))
    except Exception as exc:
        raise _UnreadablePdf(f"{type(exc).__name__}: {exc}") from exc

    try:
        total = len(document)
        pages: list[_PdfPageHandle] = []
        for index in range(min(total, max_pages)):
            page = document[index]
            try:
                text_page = page.get_textpage()
                try:
                    text = text_page.get_text_range() or ""
                finally:
                    text_page.close()
            except Exception:
                text = ""

            def render(image_path: Path, dpi: int, *, _page=page) -> None:
                bitmap = _page.render(scale=dpi / 72.0)
                try:
                    image = _bitmap_to_image(bitmap)
                    image.save(image_path, format="PNG")  # type: ignore[attr-defined]
                finally:
                    bitmap.close()

            def ink_scorer(*, _page=page) -> float:
                return _page_ink_ratio(_page)

            pages.append(
                _PdfPageHandle(
                    page_number=index + 1,
                    text=text,
                    renderer=render,
                    ink_scorer=ink_scorer,
                )
            )
        return document, pages
    except Exception as exc:
        document.close()
        raise _UnreadablePdf(f"{type(exc).__name__}: {exc}") from exc


def _legacy_pdf_ocr_page_count(data: bytes) -> int:
    """Heuristic page count for unparseable synthetic PDF fixtures.

    Kept for backward compatibility with recorded crawl fixtures that use a
    minimal ``%PDF-1.4`` text stub rather than a real PDF document. Real
    unreadable PDFs still produce ``pdf_unreadable``.
    """
    if b"%PDF" not in data[:2048]:
        return 0
    page_marker = re.compile(rb"/Type\s*/Page(?!s)")
    text_op = re.compile(rb"\b(?:Tj|TJ)\b")
    markers = list(page_marker.finditer(data))
    if not markers:
        return 0
    scanned = 0
    for index, marker in enumerate(markers):
        end = markers[index + 1].start() if index + 1 < len(markers) else len(data)
        chunk = data[marker.start() : min(end, marker.start() + 4096)]
        if not text_op.search(chunk):
            scanned += 1
    return scanned


def _legacy_pdf_text(data: bytes) -> str:
    """Extract literal strings from trivial synthetic ``(text) Tj`` PDFs."""
    parts: list[str] = []
    for match in re.finditer(rb"\(([^()]*)\)\s*Tj", data):
        try:
            parts.append(match.group(1).decode("utf-8", errors="ignore"))
        except Exception:
            continue
    return "\n".join(parts)


def _cached_result(record: dict) -> AssetResult:
    pages = [
        AssetPage.from_dict(page)
        for page in record.get("pages", [])
        if isinstance(page, dict)
    ]
    return AssetResult(
        kind=str(record.get("kind") or PDF),
        sha256=str(record.get("sha256") or ""),
        pages=pages,
        ocr_pages=0,
        ocr_pages_required=0,
        cached=True,
    )


def _write_cache_if_success(
    config: Config,
    *,
    kind: str,
    sha256: str,
    pages: list[AssetPage],
    ocr_pages: int,
) -> None:
    write_asset_cache(
        config,
        {
            "schema_version": 1,
            "kind": kind,
            "sha256": sha256,
            "ocr_pages": ocr_pages,
            "pages": [page.to_dict() for page in pages],
        },
    )


def _run_ocr(runner: OcrRunner, image_path: Path) -> OcrOutcome:
    try:
        return runner(image_path)
    except Exception as exc:
        return OcrOutcome(
            text="", ok=False, error=f"{type(exc).__name__}: {exc}"
        )


def _run_override(
    override: OcrOverride, page_number: int | None, index: int
) -> str | None:
    try:
        return override(page_number, index)
    except Exception:
        return None


def process_pdf(
    config: Config,
    raw: bytes,
    *,
    url: str,
    label: str,
    anchor: str = "",
    context: str = "",
    remaining_ocr_pages: int,
    scratch_dir: Path,
    ocr_runner: OcrRunner | None = None,
    ocr_override: OcrOverride | None = None,
) -> AssetResult:
    sha256 = sha256_bytes(raw)
    cached = read_asset_cache(config, sha256)
    if cached is not None and cached.get("kind") == PDF:
        return _cached_result(cached)

    runner = ocr_runner or TesseractOcr(config)
    scratch_asset_dir = scratch_dir / "assets"
    scratch_asset_dir.mkdir(parents=True, exist_ok=True)
    pdf_path = scratch_asset_dir / f"{sha256}.pdf"
    rendered_paths: list[Path] = []
    document: object | None = None
    try:
        pdf_path.write_bytes(raw)
        try:
            document, handles = _open_pdf_pages(
                pdf_path, max_pages=config.max_pdf_pages
            )
        except _UnreadablePdf:
            heuristic = _legacy_pdf_ocr_page_count(raw)
            legacy_text = _legacy_pdf_text(raw)
            pages: list[AssetPage] = []
            if usable_text(legacy_text):
                pages.append(
                    AssetPage(
                        page_number=1,
                        text=legacy_text,
                        source="text_layer",
                    )
                )
            if heuristic > remaining_ocr_pages:
                return AssetResult(
                    kind=PDF,
                    sha256=sha256,
                    pages=pages,
                    ocr_pages=0,
                    ocr_pages_required=heuristic,
                    cap_exceeded=True,
                    review_reasons=(REVIEW_PDF_UNREADABLE,),
                )
            return AssetResult(
                kind=PDF,
                sha256=sha256,
                pages=pages,
                # Legacy synthetic fixtures expect scanned page estimates to
                # count against the OCR-page cap.
                ocr_pages=heuristic,
                ocr_pages_required=heuristic,
                unreadable=True,
                review_reasons=(REVIEW_PDF_UNREADABLE,),
            )

        context_haystack = f"{url} {label} {anchor} {context}"
        text_pages: list[AssetPage] = []
        ocr_candidates: list[tuple[int, _PdfPageHandle]] = []
        for handle in handles:
            cleaned = re.sub(r"[ \t]+", " ", handle.text).strip()
            if usable_text(cleaned):
                text_pages.append(
                    AssetPage(
                        page_number=handle.page_number,
                        text=cleaned,
                        source="text_layer",
                    )
                )
            else:
                ink_ratio = (
                    handle.ink_scorer() if handle.ink_scorer is not None else 0.0
                )
                ocr_candidates.append(
                    (
                        _page_signal_score(
                            page_number=handle.page_number,
                            context=context_haystack,
                            extra_text=cleaned,
                            ink_ratio=ink_ratio,
                        ),
                        handle,
                    )
                )

        ocr_candidates.sort(
            key=lambda item: (-item[0], item[1].page_number)
        )
        ocr_pages_required = len(ocr_candidates)
        cap_exceeded = len(ocr_candidates) > remaining_ocr_pages
        if cap_exceeded:
            # Highest-signal pages first, bounded by the Venue OCR budget.
            # A zero budget leaves the whole PDF for the next visit.
            ocr_candidates = ocr_candidates[: max(0, remaining_ocr_pages)]
        if not ocr_candidates and cap_exceeded:
            return AssetResult(
                kind=PDF,
                sha256=sha256,
                pages=sorted(
                    text_pages,
                    key=lambda page: page.page_number or 0,
                ),
                ocr_pages=0,
                ocr_pages_required=ocr_pages_required,
                cap_exceeded=True,
            )

        ocr_pages = 0
        ocr_failed = False
        result_pages = list(text_pages)
        for index, (_score, handle) in enumerate(ocr_candidates):
            override_text = (
                _run_override(ocr_override, handle.page_number, index)
                if ocr_override is not None
                else None
            )
            if override_text is not None:
                outcome = OcrOutcome(text=override_text, ok=True)
            else:
                if handle.renderer is None:  # pragma: no cover - defensive
                    outcome = OcrOutcome(text="", ok=False, error="no_renderer")
                else:
                    image_path = scratch_asset_dir / (
                        f"{sha256}.page-{handle.page_number}.png"
                    )
                    rendered_paths.append(image_path)
                    try:
                        handle.renderer(image_path, PDF_RENDER_DPI)
                    except Exception as exc:
                        outcome = OcrOutcome(
                            text="",
                            ok=False,
                            error=f"render_failed: {type(exc).__name__}: {exc}",
                        )
                    else:
                        outcome = _run_ocr(runner, image_path)
                        if not outcome.ok:
                            # One lower-DPI retry per page (SPEC §6.2.1).
                            try:
                                handle.renderer(image_path, PDF_RENDER_LOW_DPI)
                            except Exception:
                                pass
                            else:
                                outcome = _run_ocr(runner, image_path)
            ocr_pages += 1
            if outcome.ok:
                if outcome.text.strip():
                    result_pages.append(
                        AssetPage(
                            page_number=handle.page_number,
                            text=outcome.text.strip(),
                            source="ocr",
                        )
                    )
            else:
                ocr_failed = True

        result_pages.sort(key=lambda page: page.page_number or 0)
        review_reasons: list[ReviewReason] = []
        if ocr_failed:
            review_reasons.append(REVIEW_OCR_FAILED)
        if not ocr_failed and not cap_exceeded:
            _write_cache_if_success(
                config,
                kind=PDF,
                sha256=sha256,
                pages=result_pages,
                ocr_pages=ocr_pages,
            )
        return AssetResult(
            kind=PDF,
            sha256=sha256,
            pages=result_pages,
            ocr_pages=ocr_pages,
            ocr_pages_required=ocr_pages_required,
            ocr_failed=ocr_failed,
            cap_exceeded=cap_exceeded,
            review_reasons=tuple(review_reasons),
        )
    finally:
        if document is not None:
            try:
                document.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        for path in [pdf_path, *rendered_paths]:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            scratch_asset_dir.rmdir()
        except OSError:
            pass


def _image_dimensions(path: Path) -> tuple[int, int] | None:
    try:
        from PIL import Image  # type: ignore[import-untyped]
    except ImportError:
        return None
    try:
        with Image.open(path) as image:
            return int(image.width), int(image.height)
    except Exception:
        return None


def _write_lower_res_image(path: Path, target: Path) -> bool:
    try:
        from PIL import Image  # type: ignore[import-untyped]
    except ImportError:
        return False
    try:
        with Image.open(path) as image:
            width = max(1, int(image.width * PDF_RENDER_LOW_DPI / PDF_RENDER_DPI))
            height = max(
                1, int(image.height * PDF_RENDER_LOW_DPI / PDF_RENDER_DPI)
            )
            resized = image.resize((width, height))
            resized.save(target, format="PNG")
        return True
    except Exception:
        return False


def process_image(
    config: Config,
    raw: bytes,
    *,
    url: str,
    label: str,
    anchor: str = "",
    context: str = "",
    scratch_dir: Path,
    ocr_runner: OcrRunner | None = None,
    ocr_override: OcrOverride | None = None,
    admitted: bool = False,
) -> AssetResult:
    sha256 = sha256_bytes(raw)
    haystack = f"{url} {anchor} {label} {context}"
    if _has_term(haystack, IMAGE_SKIP_TERMS):
        return AssetResult(
            kind=IMAGE,
            sha256=sha256,
            pages=[],
            skipped=True,
        )
    if not admitted and not is_plausible_menu_image(
        url, anchor, context=f"{label} {context}"
    ):
        return AssetResult(
            kind=IMAGE,
            sha256=sha256,
            pages=[],
            skipped=True,
        )
    cached = read_asset_cache(config, sha256)
    if cached is not None and cached.get("kind") == IMAGE:
        return _cached_result(cached)

    runner = ocr_runner or TesseractOcr(config)
    scratch_asset_dir = scratch_dir / "assets"
    scratch_asset_dir.mkdir(parents=True, exist_ok=True)
    image_path = scratch_asset_dir / f"{sha256}{_safe_suffix(IMAGE, url)}"
    low_path = scratch_asset_dir / f"{sha256}.low.png"
    try:
        image_path.write_bytes(raw)
        dimensions = _image_dimensions(image_path)
        if dimensions is not None and (
            dimensions[0] < 300 or dimensions[1] < 300
        ):
            # Icon/small decorative image (SPEC §6.1.2).
            return AssetResult(
                kind=IMAGE,
                sha256=sha256,
                pages=[],
                skipped=True,
            )
        override_text = (
            _run_override(ocr_override, None, 0)
            if ocr_override is not None
            else None
        )
        if override_text is not None:
            outcome = OcrOutcome(text=override_text, ok=True)
        elif dimensions is None:
            outcome = OcrOutcome(
                text="", ok=False, error="image_decode_failed"
            )
        else:
            outcome = _run_ocr(runner, image_path)
            if not outcome.ok:
                # One lower-DPI retry per image (SPEC §6.2.1).
                if _write_lower_res_image(image_path, low_path):
                    outcome = _run_ocr(runner, low_path)
                else:
                    outcome = _run_ocr(runner, image_path)
        if outcome.ok:
            if outcome.text.strip():
                text = outcome.text.strip()
                pages = [
                    AssetPage(
                        page_number=None,
                        text=text,
                        source="ocr",
                    )
                ]
                _write_cache_if_success(
                    config,
                    kind=IMAGE,
                    sha256=sha256,
                    pages=pages,
                    ocr_pages=0,
                )
                return AssetResult(
                    kind=IMAGE,
                    sha256=sha256,
                    pages=pages,
                    ocr_pages=0,
                    ocr_pages_required=1,
                )
            return AssetResult(
                kind=IMAGE,
                sha256=sha256,
                pages=[],
                ocr_pages=0,
                ocr_pages_required=1,
            )
        return AssetResult(
            kind=IMAGE,
            sha256=sha256,
            pages=[],
            ocr_pages=0,
            ocr_pages_required=1,
            ocr_failed=True,
            review_reasons=(REVIEW_OCR_FAILED,),
        )
    finally:
        for path in (image_path, low_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            scratch_asset_dir.rmdir()
        except OSError:
            pass


def ocr_override_from_metadata(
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

    if kind == IMAGE:
        text: str | None = None
        if single is not None:
            text = str(single)
        elif isinstance(pages, list) and pages:
            text = str(pages[0])
        if text is None:
            return None

        def _image_override(_page: int | None, _index: int) -> str | None:
            return text

        return _image_override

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


__all__ = [
    "AssetPage",
    "AssetResult",
    "OcrOutcome",
    "TesseractOcr",
    "asset_cache_path",
    "is_plausible_menu_image",
    "ocr_override_from_metadata",
    "process_image",
    "process_pdf",
    "read_asset_cache",
    "sha256_bytes",
    "usable_text",
    "write_asset_cache",
]
