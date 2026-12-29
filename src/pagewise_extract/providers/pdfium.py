"""Native PDF text adapter using one PDFium document per extraction."""

from __future__ import annotations

import re
import threading
import time
from contextlib import closing
from importlib.metadata import PackageNotFoundError, version
from itertools import pairwise

from ..config import ExtractOptions
from ..exceptions import ConfigurationError, DependencyMissingError, InvalidInputError, ProviderError
from ..models import Diagnostic, PageReference, ProviderCapability, ProviderResult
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


class PDFiumProvider:
    id = "pdfium"
    contract_version = CONTRACT_VERSION
    input_types = (PDF_MIME_TYPE,)
    capabilities = ("text",)

    @property
    def version(self) -> str:
        try:
            return version("pypdfium2")
        except PackageNotFoundError:
            raise DependencyMissingError("Install pypdfium2 to use native PDF extraction.") from None

    def validate(self, options: ExtractOptions) -> ProviderCapability:
        if options.provider_config:
            raise ConfigurationError("PDFium does not accept provider_config keys.")
        return check_pdfium()

    def extract(self, request: ProviderRequest) -> ProviderResult:
        import pypdfium2 as pdfium
        from pypdfium2 import raw

        if not has_pdf_header(request.content):
            raise InvalidInputError("Input is missing a PDF header.")
        deadline = time.monotonic() + request.options.native_timeout
        with _PDFIUM_LOCK:
            if time.monotonic() >= deadline:
                raise ProviderError("The native extraction time budget was reached.")
            try:
                document = pdfium.PdfDocument(request.content)
            except pdfium.PdfiumError as exc:
                if exc.err_code in (raw.FPDF_ERR_PASSWORD, raw.FPDF_ERR_SECURITY):
                    raise InvalidInputError("Encrypted PDFs are unsupported.") from None
                raise InvalidInputError("PDFium could not open the PDF.") from None
            with closing(document):
                if raw.FPDF_GetSecurityHandlerRevision(document) != -1:
                    raise InvalidInputError("Encrypted PDFs are unsupported.")
                total = len(document)
                if not 0 < total <= request.options.max_pdf_pages:
                    raise InvalidInputError("The PDF has no pages or exceeds max_pdf_pages.")
                return self._read_pages(document, total, request, deadline, pdfium, raw)

    def _read_pages(self, document, total, request, deadline, pdfium, raw) -> ProviderResult:
        texts, refs, errors = [], [], []
        warning_codes = set()
        offset = 0
        for number in range(1, total + 1):
            if time.monotonic() >= deadline:
                text, status, reasons = "", "failed", ["native_timeout"]
            else:
                try:
                    with closing(document[number - 1]) as page:
                        text, status, reasons = _read_page(page, request.options, pdfium, raw)
                except (pdfium.PdfiumError, UnicodeError):
                    text, status, reasons = "", "failed", ["page_read_failed"]
            if status == "failed" and reasons[0] not in {error.code for error in errors}:
                errors.append(Diagnostic(reasons[0], "Native extraction failed."))
            if status == "quality_unresolved":
                warning_codes.add("unresolved_pages")
            refs.append(PageReference(number, offset, offset + len(text), status, reasons))
            texts.append(text)
            offset += len(text) + 2
            if request.report_page is not None:
                request.report_page(number, total, status)
        usable = any(texts)
        if not usable and errors:
            if any(error.code == "native_timeout" for error in errors):
                raise ProviderError("The native extraction time budget was reached.")
            raise ProviderError("PDFium could not read the document's pages.")
        status = "ok" if usable else "quality_unresolved"
        if usable and (warning_codes or errors):
            status = "partial_failure"
        warnings = [Diagnostic(code, "Some PDF pages need another provider.") for code in sorted(warning_codes)]
        return ProviderResult("\n\n".join(texts), status, page_refs=refs, warnings=warnings, errors=errors)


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
