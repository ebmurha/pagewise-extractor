"""Map supplied Docling objects into the shared provider result contract."""

from __future__ import annotations

import re

from ..config import IDENTIFIER
from ..exceptions import ConfigurationError, DependencyMissingError, InvalidInputError, ProviderError
from ..layout import MAX_ARTIFACTS, MAX_CELLS, MAX_STRUCTURED_BYTES
from ..models import Diagnostic, LayoutArtifact, PageReference, ProviderResult
from .base import PDF_MIME_TYPE


def map_docling(
    result, *, source_sha256, provider_version, requested, max_pdf_pages,
    analyzed_tables=False, analyzed_layout=False, live=False,
):
    try:
        from docling_core.transforms.serializer.markdown import MarkdownDocSerializer, MarkdownParams
        from docling_core.types.doc import DocItem, DoclingDocument, ImageRefMode, TableItem
        from docling_core.types.doc.document import DOCUMENT_TOKENS_EXPORT_LABELS
    except ImportError:
        raise DependencyMissingError("Install docling-core to normalize a Docling document.") from None
    if (not isinstance(source_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha256)
            or not isinstance(provider_version, str) or not IDENTIFIER.fullmatch(provider_version)):
        raise ConfigurationError("Provide the source SHA-256 and actual Docling producer version.")

    bare = isinstance(result, DoclingDocument)
    if bare:
        document = result
        total = None
        errors = ()
        completed = None
        findings = {"docling_coverage_unverified"}
    else:
        try:
            from docling.datamodel.document import ConversionResult
        except ImportError:
            raise ConfigurationError("Supply a DoclingDocument or ConversionResult.") from None
        if not isinstance(result, ConversionResult):
            raise ConfigurationError("Supply a DoclingDocument or ConversionResult.")
        document = result.document
        total, errors, findings = _conversion_evidence(result, source_sha256, provider_version, max_pdf_pages, live)
        completed = _completed_pages(result, total)

    origin = document.origin
    if origin is not None and origin.mimetype != PDF_MIME_TYPE:
        raise InvalidInputError("Docling normalization requires a PDF document.")
    if origin is not None and origin.binary_hash != int(source_sha256[-16:], 16):
        raise ConfigurationError("The supplied SHA-256 differs from the Docling document origin.")
    sizes = _page_sizes(document, total or max_pdf_pages)
    observed = set(sizes)
    uncertain_pages = set()
    failed_pages = set()
    for error in errors:
        if error.page_no is not None:
            number = _page_number(error.page_no, total or max_pdf_pages)
            failed_pages.add(number)
            observed.add(number)

    content_pages = set()
    artifacts = []
    cell_count = 0
    mapped_text_chars = 0
    try:
        for order, (item, _) in enumerate(document.iterate_items(), 1):
            if order > MAX_ARTIFACTS:
                raise ProviderError("The Docling item count exceeds the structured output limit.")
            if not isinstance(item, DocItem):
                continue
            is_table = isinstance(item, TableItem)
            text = getattr(item, "text", None)
            if text is not None and not isinstance(text, str):
                raise ProviderError("Docling returned invalid item text.")
            has_text = bool(text and text.strip())
            mapped_text_chars += len(text) if text else 0
            if is_table:
                cell_count += len(item.data.table_cells)
                if cell_count > MAX_CELLS:
                    raise ProviderError("Docling returned too many table cells.")
                for cell in item.data.table_cells:
                    if not isinstance(cell.text, str):
                        raise ProviderError("Docling returned invalid cell text.")
                    mapped_text_chars += len(cell.text)
                    has_text |= bool(cell.text.strip())
            if mapped_text_chars > MAX_STRUCTURED_BYTES:
                raise ProviderError("Docling text exceeds the structured output limit.")
            if len(item.prov) > 32:
                raise ProviderError("Docling returned too many item locations.")
            pages = {_page_number(prov.page_no, total or max_pdf_pages) for prov in item.prov}
            observed.update(pages)
            if len(pages) != 1:
                if has_text or is_table:
                    findings.add("docling_page_attribution_unavailable")
                    uncertain_pages.update(pages)
                continue
            number = next(iter(pages))
            if number in failed_pages or (completed is not None and number not in completed):
                continue
            if has_text:
                content_pages.add(number)
            if is_table:
                if "tables" in requested:
                    artifact = _artifact(item, order, number, sizes.get(number), text=None)
                    _table(item.data, artifact, sizes.get(number))
                    artifacts.append(artifact)
            elif "layout" in requested:
                artifacts.append(_artifact(item, order, number, sizes.get(number), text))
    except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
        raise ProviderError("Docling returned invalid item or page metadata.") from None

    total = total or max(observed, default=0)
    if not total:
        raise ProviderError("Docling supplied no physical PDF page references.")
    refs = []
    texts = []
    serialized_items = {}
    offset = 0
    for page in range(1, total + 1):
        status, reasons = "quality_unresolved", []
        text = ""
        if page in failed_pages:
            status, reasons = "failed", ["docling_page_failed"]
        elif page in uncertain_pages:
            reasons = ["docling_page_attribution_unavailable"]
        elif completed is not None and page not in completed:
            reasons = ["docling_page_coverage_unverified"]
        elif page not in content_pages:
            reasons = ["docling_page_text_unverified"]
        else:
            try:
                serialized = MarkdownDocSerializer(
                    doc=document,
                    params=MarkdownParams(
                        pages={page}, labels=DOCUMENT_TOKENS_EXPORT_LABELS,
                        image_mode=ImageRefMode.PLACEHOLDER, image_placeholder="",
                        enable_chart_tables=False, include_annotations=False, include_picture_classification=False,
                    ),
                ).serialize()
                text = serialized.text.replace("\r\n", "\n").replace("\r", "\n").strip()
                serialized_items[page] = {item.self_ref for item in serialized.get_unique_doc_items()}
            except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
                raise ProviderError("Docling could not serialize the supplied page contents.") from None
            if text:
                status = "ok"
            else:
                reasons = ["docling_page_text_unverified"]
        refs.append(PageReference(page, offset, offset + len(text), status, reasons))
        texts.append(text)
        offset += len(text) + 2
        if offset > MAX_STRUCTURED_BYTES + 2:
            raise ProviderError("Docling text exceeds the structured output limit.")

    usable = any(texts)
    if not usable and errors:
        raise ProviderError("Docling failed without usable output.")
    accepted_pages = {ref.page_number for ref in refs if ref.status == "ok"}
    discarded = {"tables" if artifact.kind == "table" else "layout"
                 for artifact in artifacts if artifact.page_number not in accepted_pages}
    artifacts = [artifact for artifact in artifacts if artifact.page_number in accepted_pages]
    for artifact in artifacts:
        if artifact.metadata["item_id"] in serialized_items[artifact.page_number]:
            artifact.metadata["in_page_text"] = True
    tables = [artifact for artifact in artifacts if artifact.kind == "table"]
    if any("cells" not in artifact.metadata for artifact in tables):
        findings.add("docling_table_structure_incomplete")

    complete = not findings
    used = {"text"} if usable else set()
    if "layout" in requested:
        if any(artifact.kind != "table" for artifact in artifacts) or (
            analyzed_layout and complete and "layout" not in discarded
        ):
            used.add("layout")
        else:
            findings.add("docling_layout_unverified")
    if "tables" in requested:
        verified_empty = analyzed_tables and complete and "tables" not in discarded
        if (tables or verified_empty) and "docling_table_structure_incomplete" not in findings:
            used.add("tables")
        else:
            findings.add("docling_tables_unverified")
    if any(ref.status != "ok" for ref in refs):
        findings.add("docling_pages_unresolved")
    status = ("partial_failure" if findings else "ok") if usable else "quality_unresolved"
    return ProviderResult(
        "\n\n".join(texts), status, page_refs=refs, layout_artifacts=artifacts,
        warnings=[Diagnostic(code, "Docling reported incomplete evidence.") for code in sorted(findings)],
        used_capabilities=tuple(capability for capability in requested if capability in used),
    )


def _conversion_evidence(result, source_sha256, provider_version, max_pages, live):
    source = result.input
    if getattr(source.format, "value", source.format) != "pdf":
        raise InvalidInputError("Docling normalization requires a PDF document.")
    if not source.valid and live:
        raise InvalidInputError("Docling could not open the PDF within the selected input limits.")
    if source.document_hash and source.document_hash != source_sha256:
        raise ConfigurationError("The supplied SHA-256 differs from the Docling conversion source.")
    known = result.version.docling_slim_version
    if known in ("", "unknown", "not-installed"):
        known = result.version.docling_version
    if known and re.fullmatch(r"\d[0-9a-zA-Z.+-]*", known) and known != provider_version:
        raise ConfigurationError("The supplied provider version differs from the Docling producer.")
    if result.status.value not in ("success", "partial_success"):
        raise ProviderError("Docling did not complete conversion.")
    total = _page_number(source.page_count, max_pages)
    if not isinstance(result.errors, list) or len(result.errors) > MAX_ARTIFACTS:
        raise ProviderError("Docling returned invalid conversion error evidence.")
    findings = set()
    if result.errors or result.status.value != "success":
        findings.add("docling_conversion_incomplete")
    if not source.document_hash:
        findings.add("docling_source_unverified")
    return total, result.errors, findings


def _page_number(number, limit):
    if type(number) is not int or not 1 <= number <= limit:
        raise ProviderError("Docling returned a physical page outside the extraction limit.")
    return number


def _completed_pages(result, total):
    if not isinstance(result.pages, list) or len(result.pages) > total:
        raise ProviderError("Docling returned invalid conversion page coverage.")
    pages = {_page_number(page.page_no, total) for page in result.pages}
    if len(pages) != len(result.pages):
        raise ProviderError("Docling returned duplicate conversion page evidence.")
    return pages


def _page_sizes(document, limit):
    if not isinstance(document.pages, dict) or len(document.pages) > limit:
        raise ProviderError("Docling returned invalid physical page metadata.")
    sizes = {}
    for number, page in document.pages.items():
        _page_number(number, limit)
        if page.page_no != number:
            raise ProviderError("Docling page metadata does not match its physical page.")
        size = page.size
        sizes[number] = None if size is None else (size.width, size.height)
    return sizes


def _coordinates(bbox, size):
    if bbox is None:
        return None
    origin = getattr(bbox.coord_origin, "value", bbox.coord_origin)
    if str(origin).lower() == "topleft":
        return bbox.l, bbox.t, bbox.r, bbox.b
    if str(origin).lower() == "bottomleft" and size is not None:
        return bbox.l, size[1] - bbox.t, bbox.r, size[1] - bbox.b
    return None


def _artifact(item, order, number, size, text):
    label = getattr(item.label, "value", item.label)
    locations = []
    for prov in item.prov:
        bbox = _coordinates(prov.bbox, size)
        span = tuple(prov.charspan)
        if len(span) != 2 or any(type(value) is not int for value in span) or not 0 <= span[0] <= span[1]:
            raise ProviderError("Docling returned invalid provenance offsets.")
        locations.append({"bbox": bbox, "charspan": span})
    bbox = locations[0]["bbox"] if len(locations) == 1 else None
    return LayoutArtifact(label, number, bbox, text=text, metadata={
        "item_id": item.self_ref, "order": order, "page_size": size,
        "coordinate_space": "pdf_page_points_top_left", "provenance": locations,
        "geometry": "single_box" if bbox is not None else "multiple_or_unavailable",
    })


def _table(data, artifact, size):
    rows, columns = data.num_rows, data.num_cols
    if not data.table_cells and rows == columns == 0:
        artifact.metadata["rows_projection"] = "structure_unavailable"
        return
    if (type(rows) is not int or type(columns) is not int or rows <= 0 or columns <= 0
            or rows * columns > MAX_CELLS):
        raise ProviderError("Docling returned invalid table dimensions.")
    cells = []
    projection = {}
    regular = True
    for cell in data.table_cells:
        a, b = cell.start_row_offset_idx, cell.end_row_offset_idx
        c, d = cell.start_col_offset_idx, cell.end_col_offset_idx
        if (any(type(edge) is not int for edge in (a, b, c, d)) or not (0 <= a < b <= rows and 0 <= c < d <= columns)
                or cell.row_span != b - a or cell.col_span != d - c):
            raise ProviderError("Docling returned inconsistent table cell spans.")
        text = cell.text
        available = bool(text) or not hasattr(cell, "ref")
        regular &= b - a == d - c == 1 and available
        projection[(a, c)] = text
        cells.append({
            "row_start": a, "row_end": b, "column_start": c, "column_end": d,
            "text": text, "text_available": available, "bbox": _coordinates(cell.bbox, size),
            "row_header": cell.row_header, "column_header": cell.column_header, "row_section": cell.row_section,
        })
    if not cells:
        artifact.metadata["rows_projection"] = "structure_unavailable"
        return
    regular = regular and len(projection) == rows * columns
    artifact.metadata.update(row_count=rows, column_count=columns, cells=cells,
                             rows_projection="complete" if regular else "unavailable")
    if regular:
        artifact.rows = [[projection[(r, c)] for c in range(columns)] for r in range(rows)]
