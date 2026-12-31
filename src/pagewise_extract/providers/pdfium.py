"""Native PDF text adapter using one PDFium document per extraction."""

from __future__ import annotations

import math
import re
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from importlib.metadata import PackageNotFoundError, version
from itertools import pairwise

from ..config import ExtractOptions
from ..exceptions import ConfigurationError, DependencyMissingError, InvalidInputError, ProviderError
from ..models import Diagnostic, PageReference, ProviderAttempt, ProviderCapability, ProviderResult, RegionOutcome
from ..quality import assess_embedded_text
from .base import CONTRACT_VERSION, PDF_MIME_TYPE, ProviderRequest, has_pdf_header

# PDFium requires serialized access even for different documents.
_PDFIUM_LOCK = threading.RLock()
_PAGE_NUMBER = re.compile(r"(?:page\s*)?\d+(?:\s*(?:/|of|sur)\s*\d+)?", re.IGNORECASE)
_WORD = re.compile(r"[^\W\d_]+")


def check_pdfium() -> ProviderCapability:
    try:
        import pypdfium2  # noqa: F401
    except (ImportError, OSError):
        return ProviderCapability("pdfium", False, missing_python_packages=["pypdfium2"])
    return ProviderCapability("pdfium", True)


def open_pdf(content: bytes, max_pages: int):
    import pypdfium2 as pdfium
    from pypdfium2 import raw

    if not has_pdf_header(content):
        raise InvalidInputError("Input is missing a PDF header.")
    try:
        document = pdfium.PdfDocument(content)
    except pdfium.PdfiumError as exc:
        if exc.err_code in (raw.FPDF_ERR_PASSWORD, raw.FPDF_ERR_SECURITY):
            raise InvalidInputError("Encrypted PDFs are unsupported.") from None
        raise InvalidInputError("PDFium could not open the PDF.") from None
    try:
        if raw.FPDF_GetSecurityHandlerRevision(document) != -1:
            raise InvalidInputError("Encrypted PDFs are unsupported.")
        if not 0 < len(document) <= max_pages:
            raise InvalidInputError("The PDF has no pages or exceeds max_pdf_pages.")
    except BaseException:
        document.close()
        raise
    return document


class _RenderLimitError(InvalidInputError):
    pass


@contextmanager
def render_raster(page, dpi: int, max_pixels: int):
    width, height = page.get_size()
    scale = dpi / 72
    if math.ceil(width * scale) * math.ceil(height * scale) > max_pixels:
        raise _RenderLimitError("The PDF page exceeds the render pixel limit.")
    with closing(page.render(scale=scale)) as bitmap, bitmap.to_pil() as image:
        if image.width * image.height > max_pixels:
            raise _RenderLimitError("The PDF page exceeds the render pixel limit.")
        yield image


@dataclass(slots=True)
class PageOutcome:
    number: int
    text: str
    status: str
    reasons: list[str]
    attempts: list[ProviderAttempt]
    regions: list[RegionOutcome]
    ocr_used: bool
    duration: float


def iter_physical_pages(total, read, selected=None):
    """Execute in physical order. The consumer can stop after any yielded page."""
    numbers = range(1, total + 1) if selected is None else selected
    previous = 0
    for number in numbers:
        if type(number) is not int or not previous < number <= total:
            raise ConfigurationError("Selected pages must be distinct and in physical order.")
        yield read(number)
        previous = number


class PDFiumProvider:
    id = "pdfium"
    contract_version = CONTRACT_VERSION
    input_types = (PDF_MIME_TYPE,)
    capabilities = ("text",)

    def __init__(self) -> None:
        self._ocr = None

    @property
    def version(self) -> str:
        try:
            return version("pypdfium2")
        except PackageNotFoundError:
            raise DependencyMissingError("Install pypdfium2 to use native PDF extraction.") from None

    def validate(self, options: ExtractOptions) -> ProviderCapability:
        if options.provider_config:
            raise ConfigurationError("PDFium does not accept provider_config keys.")
        if options.image_options is not None:
            from ..images import require_pillow

            require_pillow(options.image_options)
        if options.ocr != "never":
            from .rapidocr import RapidOCRProvider

            self._ocr = RapidOCRProvider()
            self._ocr.validate(options)
        return check_pdfium()

    def extract(self, request: ProviderRequest) -> ProviderResult:
        with self.open_pages(request.content, request.options) as (document, total, deadline):
            collector = None
            if request.options.image_options is not None:
                from ..images import ImageCollector

                collector = ImageCollector(request.options.image_options, request.source_sha256, total,
                                           request.options.preprocessing)
            return self._read_pages(document, total, request, deadline, collector)

    @contextmanager
    def open_pages(self, content, options):
        deadline = time.monotonic() + options.native_timeout
        with _PDFIUM_LOCK:
            if options.ocr != "always" and time.monotonic() >= deadline:
                raise ProviderError("The native extraction time budget was reached.")
            with closing(open_pdf(content, options.max_pdf_pages)) as document:
                total = len(document)
                prep = options.preprocessing
                if prep is not None and prep.split == "manual" and total != 1:
                    raise ConfigurationError("Inline manual preprocessing requires a single-page PDF.")
                yield document, total, deadline

    def _read_pages(self, document, total, request, deadline, collector) -> ProviderResult:
        texts, refs, attempts, regions = [], [], [], []
        errors = {}
        warning_codes = set()
        offset = 0
        ocr_used = False
        for outcome in self.iter_pages(document, total, request.options, deadline, collector=collector):
            number, text, status, reasons = outcome.number, outcome.text, outcome.status, outcome.reasons
            ocr_used |= outcome.ocr_used
            page_attempts = outcome.attempts
            regions.extend(outcome.regions)
            if status == "failed":
                errors[reasons[0]] = Diagnostic(reasons[0], "A PDF page could not be extracted.")
            if status == "quality_unresolved":
                warning_codes.add("unresolved_pages")
            refs.append(PageReference(number, offset, offset + len(text), status, reasons))
            texts.append(text)
            offset += len(text) + 2
            if request.report_page is not None:
                if page_attempts:
                    for attempt in page_attempts:
                        request.report_page(number, total, attempt.status, attempt.provider)
                else:
                    request.report_page(number, total, status)
            attempts.extend(page_attempts)
        usable = any(texts)
        if not usable and errors:
            if "ocr_timeout" in errors:
                raise ProviderError("The local OCR time budget was reached.")
            if "native_timeout" in errors:
                raise ProviderError("The native extraction time budget was reached.")
            if any(code.startswith("ocr_") for code in errors):
                from .rapidocr import OCR_ERRORS

                raise ProviderError(OCR_ERRORS[next(code for code in errors if code.startswith("ocr_"))])
            raise ProviderError("PDFium could not read the document's pages.")
        status = "ok" if usable else "quality_unresolved"
        if usable and (warning_codes or errors):
            status = "partial_failure"
        warnings = [Diagnostic(code, "Some PDF pages need another provider.") for code in sorted(warning_codes)]
        return ProviderResult(
            "\n\n".join(texts), status, page_refs=refs, warnings=warnings,
            errors=list(errors.values()), attempts=attempts if self._ocr else None, ocr_used=ocr_used,
            regions=regions,
            images=collector.result() if collector is not None else None,
        )

    def iter_pages(self, document, total, options, deadline, *, selected=None, collector=None):
        import pypdfium2 as pdfium
        from pypdfium2 import raw

        ocr_deadline = time.monotonic() + options.ocr_timeout if self._ocr else None
        native_version = self.version if self._ocr else None

        def read(number):
            start = time.perf_counter()
            regions = []
            invoked = False
            page_attempts = []
            text_expired = not self._ocr and time.monotonic() >= deadline
            image_selected = collector is not None and number in collector.selected and collector.ready()
            if text_expired:
                text, status, reasons = "", "failed", ["native_timeout"]
            if not text_expired or image_selected:
                try:
                    with closing(document[number - 1]) as page:
                        collect_raster = None
                        if image_selected:
                            collector.embedded(page, number, raw)

                            def collect_raster(image=None, prepared=None):
                                settings = collector.options
                                if image is not None and settings.render_dpi != options.render_dpi:
                                    return
                                collector.raster(number, lambda: render_raster(
                                    page, settings.render_dpi, settings.max_image_pixels,
                                ), image=image, prepared=prepared)

                        if not text_expired:
                            text, status, reasons, invoked = self._extract_page(
                                page, number, options, deadline, ocr_deadline, native_version, page_attempts,
                                regions, pdfium, raw, collect_raster,
                            )
                        if collect_raster is not None and number not in collector.raster_pages:
                            collect_raster()
                except pdfium.PdfiumError:
                    if image_selected:
                        collector.issue("image_read_failed", error=True)
                    text, status, reasons = "", "failed", ["page_read_failed"]
                    if self._ocr:
                        page_attempts.append(ProviderAttempt(
                            self.id, status, version=native_version, page_number=number, reasons=reasons,
                        ))
            return PageOutcome(number, text, status, reasons, page_attempts, regions, invoked,
                               round(time.perf_counter() - start, 3))

        yield from iter_physical_pages(total, read, selected)

    def _extract_page(
        self, page, number, options, deadline, ocr_deadline, native_version, attempts, regions, pdfium, raw,
        collect_raster=None,
    ):
        if options.ocr != "always":
            if self._ocr and time.monotonic() >= deadline:
                text, status, reasons = "", "failed", ["native_timeout"]
            else:
                try:
                    text, status, reasons = _read_page(page, options, pdfium, raw)
                except (pdfium.PdfiumError, UnicodeError):
                    text, status, reasons = "", "failed", ["page_read_failed"]
            if self._ocr:
                attempts.append(ProviderAttempt(
                    self.id, status, version=native_version, page_number=number, reasons=reasons,
                ))
            if not self._ocr or status in ("ok", "blank"):
                return text, status, reasons, False

        from .rapidocr import Recognition

        if time.monotonic() >= ocr_deadline:
            outcome = Recognition("", "failed", ("ocr_timeout",))
        else:
            try:
                prep = options.preprocessing
                limit = min(options.max_image_pixels, prep.max_image_pixels) if prep else options.max_image_pixels
                with render_raster(page, options.render_dpi, limit) as image:
                    if prep is None:
                        outcome = self._ocr.recognize(image, options, ocr_deadline)
                        if collect_raster is not None:
                            collect_raster(image)
                    else:
                        outcome, page_regions = self._ocr.recognize_prepared(
                            image, options, ocr_deadline, page_number=number, dpi=options.render_dpi,
                            collect_raster=collect_raster,
                        )
                        regions.extend(page_regions)
            except _RenderLimitError:
                outcome = Recognition("", "failed", ("ocr_render_limit",))
            except (pdfium.PdfiumError, ValueError, OverflowError):
                outcome = Recognition("", "failed", ("ocr_render_failed",))
        if outcome.status == "ok" and _PAGE_NUMBER.fullmatch(outcome.text):
            outcome = replace(outcome, text="", status="quality_unresolved", reasons=("ocr_page_number_only",))
        attempts.append(outcome.attempt(number))
        return outcome.text, outcome.status, list(outcome.reasons), outcome.invoked


def _read_page(page, options: ExtractOptions, pdfium, raw) -> tuple[str, str, list[str]]:
    with closing(page.get_textpage()) as text_page:
        text = text_page.get_text_bounded(errors="replace").replace("\r\n", "\n").replace("\r", "\n").strip()
        try:
            spacing = _word_spacing(text_page, text, raw)
        except (pdfium.PdfiumError, ValueError):
            spacing = (None, None)
    quality = assess_embedded_text(
        text, min_chars=options.min_text_chars, prefer_visual_tables=False,
        table_count=None, suspicious_spacing_ratio=spacing[0], suspicious_spacing_pairs=spacing[1],
    )
    reasons = list(quality.reasons)
    if "\ufffd" in text:
        reasons.append("unmapped_glyphs")
    number_only = bool(_PAGE_NUMBER.fullmatch(text))
    if not text or number_only or reasons == ["below_minimum_characters"]:
        has_objects = bool(raw.FPDFPage_CountObjects(page))
        has_annotations = bool(raw.FPDFPage_GetAnnotCount(page))
        if not text and not has_objects and not has_annotations:
            return "", "blank", reasons
        # Inspect objects without decoding image bytes or rendering a bitmap.
        has_image = any(obj.type == raw.FPDF_PAGEOBJ_IMAGE for obj in page.get_objects())
        if has_image and (not text or number_only):
            reasons.append("image_without_usable_text")
        elif not text:
            reasons.append("blankness_unverified")
        if number_only:
            reasons.append("page_number_only")
        elif text and (has_image or sum(char.isalpha() for char in text) < 2):
            reasons.append("short_text_coverage_unverified")
    if any(reason != "below_minimum_characters" for reason in reasons):
        return "", "quality_unresolved", reasons
    return text, "ok", reasons


def _word_spacing(text_page, text: str, raw) -> tuple[float | None, int | None]:
    # There cannot be eight suspicious word gaps if the text has fewer words.
    if len(text.split(None, 8)) < 9:
        return None, None
    count = text_page.count_chars()
    if count <= 0 or count > 100_000:
        return None, None
    characters = "".join(chr(raw.FPDFText_GetUnicode(text_page, index)) for index in range(count))
    pairs = suspicious = 0
    for left, right in pairwise(_WORD.finditer(characters)):
        if not re.fullmatch(r" +", characters[left.end():right.start()]):
            continue
        box = text_page.get_charbox
        left_start, left_end = box(left.start()), box(left.end() - 1)
        right_start, right_end = box(right.start()), box(right.end() - 1)
        if min(left_end[3], right_start[3]) <= max(left_end[1], right_start[1]):
            continue
        left_width = (left_end[2] - left_start[0]) / len(left[0])
        right_width = (right_end[2] - right_start[0]) / len(right[0])
        if min(left_width, right_width) <= 0 or right_start[0] <= left_start[0]:
            continue
        pairs += 1
        if (right_start[0] - left_end[2]) / min(left_width, right_width) < 0.3:
            suspicious += 1
    return (suspicious / pairs, suspicious) if pairs else (None, None)
