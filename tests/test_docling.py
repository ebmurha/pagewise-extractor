"""Layout mapping controls and opt-in, local Docling integration."""

import os
import socket
import time
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from pagewise_extract import (
    ConfigurationError, DependencyMissingError, ExtractOptions, ImageOptions, ProviderError,
    UnsupportedCapabilityError, export_result, extract, normalize_result, to_markdown, to_page_markdown,
)
from pagewise_extract.cli import _options, build_parser
from pagewise_extract.document import compute_sha256
from pagewise_extract.models import LayoutArtifact, PageReference, ProviderResult
from pagewise_extract.providers.docling import DOCLING_VERSION, _converter, _prepared_artifacts, normalize_docling
from test_document import synthetic_pdf

ARTIFACTS = os.environ.get("PAGEWISE_TEST_DOCLING_ARTIFACTS")
HAS_CORE = find_spec("docling_core") is not None
SHA = "a" * 64
REQUESTED = ("text", "layout", "tables")


def _text(x, y, value, size=15):
    return f"BT /F1 {size} Tf {x} {y} Td ({value}) Tj ET\n".encode("ascii")


def layout_pdf(*, no_table=False):
    columns = _text(42, 663, "Case register", 25)
    for x, lines in (
        (42, ("Alpha intake", "First left record", "Second left record", "Third left record")),
        (277, ("Beta review", "First right record", "Second right record", "Third right record")),
    ):
        for i, label in enumerate(lines):
            columns += _text(x, 594 - 32 * i, label)
    if no_table:
        return synthetic_pdf(("", False), page_commands={1: columns})
    table = _text(45, 650, "Measured inventory", 25)
    for x in (45, 205, 315, 455):
        table += f"1 w {x} 577 m {x} 317 l S\n".encode("ascii")
    for y in range(317, 578, 52):
        table += f"1 w 45 {y} m 455 {y} l S\n".encode("ascii")
    for rank, row in enumerate((
        ("Region", "Units", "Total"), ("Harbor", "17", "910"),
        ("Ridge", "23", "740"), ("Grove", "39", "620"), ("Valley", "45", "830"),
    )):
        for x, value in zip((60, 224, 332), row):
            table += _text(x, 548 - 52 * rank, value)
    return synthetic_pdf(("", False), ("", False), page_commands={1: columns, 2: table})


class LayoutContractTests(unittest.TestCase):
    def test_cli_capability_and_provider_conflicts(self):
        args = build_parser().parse_args(
            ["extract", "input.pdf", "--provider", "docling", "--capability", "text", "--capability", "layout"]
        )
        self.assertEqual(_options(args).capabilities, ["text", "layout"])
        for options in (ExtractOptions(provider="docling", ocr="auto"),
                        ExtractOptions(provider="docling", image_options=ImageOptions())):
            with self.subTest(options=options), self.assertRaises(UnsupportedCapabilityError):
                extract(layout_pdf(), options=options)

    def test_missing_or_bad_local_assets_have_actionable_errors(self):
        import tempfile

        with tempfile.TemporaryDirectory() as name:
            path = Path(name)
            with self.assertRaisesRegex(DependencyMissingError, "config.json"):
                _prepared_artifacts({"artifacts_path": path}, True)
            model = path / "docling-project--docling-layout-heron"
            model.mkdir()
            (model / "config.json").write_bytes(b"x" * 3268)
            with self.assertRaisesRegex(DependencyMissingError, "config.json"):
                _prepared_artifacts({"artifacts_path": path}, False)
            with self.assertRaises(ConfigurationError):
                _prepared_artifacts({"artifacts_path": path, "other": 1}, False)

    def test_normalizer_rejects_invalid_geometry_cells_and_limits(self):
        def check(artifact, text="Content"):
            raw = ProviderResult(text, "ok", page_refs=[PageReference(1, 0, len(text), "ok")],
                                 layout_artifacts=[artifact], used_capabilities=("text", "tables"))
            return normalize_result(raw, source_sha256=SHA, source_type="application/pdf",
                                    provider_id="example", provider_version="1", requested_capabilities=("text", "tables"))
        missing = LayoutArtifact("section_header", 1, bbox=(float("nan"), 0, 10, 10))
        with self.assertRaises(ProviderError):
            check(missing)
        cell = dict(row_start=0, row_end=1, column_start=0, column_end=1, text="A",
                    row_header=False, column_header=True, row_section=False)
        bad = LayoutArtifact("table", 1, metadata={"row_count": 1, "column_count": 1, "cells": [cell, cell]})
        with self.assertRaises(ProviderError):
            check(bad)
        with patch("pagewise_extract.layout.MAX_STRUCTURED_BYTES", 7), self.assertRaises(ProviderError):
            check(LayoutArtifact("text", 1, text="abcdefghi"))


@unittest.skipUnless(HAS_CORE, "requires docling-core")
class PrecomputedDoclingTests(unittest.TestCase):
    def test_bare_docling_document_preserves_spans_and_reports_unverified_coverage(self):
        from docling_core.types.doc import (
            BoundingBox, CoordOrigin, DocItemLabel, DoclingDocument, ProvenanceItem, Size, TableCell, TableData,
        )

        doc = DoclingDocument(name="generated")
        doc.add_page(page_no=1, size=Size(width=200, height=300))
        doc.add_page(page_no=2, size=Size(width=200, height=300))
        prov = ProvenanceItem(page_no=1, bbox=BoundingBox(l=5, t=280, r=150, b=250,
                                                        coord_origin=CoordOrigin.BOTTOMLEFT), charspan=(0, 4))
        doc.add_text(label=DocItemLabel.TEXT, text="Café", prov=prov)
        table = doc.add_table(
            data=TableData(num_rows=2, num_cols=2, table_cells=[
                TableCell(text=label, start_row_offset_idx=row, end_row_offset_idx=row+1,
                          start_col_offset_idx=col, end_col_offset_idx=end, row_span=1,
                          col_span=end-col, column_header=row == 0)
                for label, row, col, end in (("Items", 0, 0, 2), ("Harbor", 1, 0, 1), ("17", 1, 1, 2))
            ]),
            prov=prov,
        )
        self.assertEqual(table.data.table_cells[0].col_span, 2)
        with patch("pagewise_extract.providers.docling._converter", side_effect=AssertionError("unexpected converter")):
            result = normalize_docling(doc, source_sha256=SHA, provider_version="2.150.1", pagewise=True)
        self.assertEqual(result.status, "partial_failure")
        self.assertIn("docling_coverage_unverified", [warning.code for warning in result.warnings])
        self.assertEqual([page.status for page in result.page_refs], ["ok", "quality_unresolved"])
        self.assertIn("Café", result.pages[0]["text"])
        self.assertEqual(result.attempts[0].version, "2.150.1")
        self.assertEqual(result.layout_artifacts[0].bbox, (5, 20, 150, 50))
        entry = result.layout_artifacts[1]
        self.assertEqual(entry.rows, [])
        self.assertEqual(entry.metadata["cells"][0]["column_end"], 2)

    def test_unattributed_cross_page_item_never_duplicates_text(self):
        from docling_core.types.doc import (
            BoundingBox, DocItemLabel, DoclingDocument, ProvenanceItem, Size, TableCell, TableData,
        )

        doc = DoclingDocument(name="generated")
        bbox = BoundingBox(l=0, t=0, r=20, b=10)
        for page in (1, 2, 3):
            doc.add_page(page_no=page, size=Size(width=200, height=300))
        provenances = [ProvenanceItem(page_no=page, bbox=bbox, charspan=(0, 3)) for page in (1, 2, 3)]
        ambiguous = doc.add_text(label=DocItemLabel.TEXT, text="Ambiguous", prov=provenances[0])
        ambiguous.prov.append(provenances[1])
        doc.add_text(label=DocItemLabel.TEXT, text="Usable neighbor", prov=provenances[2])
        def add_table(provenance, label):
            doc.add_table(
                data=TableData(num_rows=1, num_cols=1, table_cells=[
                    TableCell(text=label, start_row_offset_idx=0, end_row_offset_idx=1,
                              start_col_offset_idx=0, end_col_offset_idx=1, row_span=1, col_span=1),
                ]),
                prov=provenance,
            )

        add_table(provenances[0], "Discarded table")
        result = normalize_docling(doc, source_sha256=SHA, provider_version="2.150.1", pagewise=True)
        self.assertEqual([p.status for p in result.page_refs], ["quality_unresolved", "quality_unresolved", "ok"])
        self.assertNotIn("Ambiguous", result.text)
        self.assertIn("Usable neighbor", result.text)
        self.assertEqual(result.used_capabilities, ["text", "layout"])
        self.assertIn("docling_tables_unverified", [warning.code for warning in result.warnings])
        self.assertEqual([artifact.page_number for artifact in result.layout_artifacts], [3])

        add_table(provenances[2], "Retained table")
        result = normalize_docling(doc, source_sha256=SHA, provider_version="2.150.1", pagewise=True)
        self.assertEqual(result.used_capabilities, list(REQUESTED))
        table, = (artifact for artifact in result.layout_artifacts if artifact.kind == "table")
        self.assertEqual((table.page_number, table.rows), (3, [["Retained table"]]))
        self.assertNotIn("Discarded table", result.text)

    def test_markdown_exports_serialize_escaped_and_multiline_blocks_once(self):
        from tempfile import TemporaryDirectory
        from docling_core.types.doc import BoundingBox, DocItemLabel, DoclingDocument, ProvenanceItem, Size

        doc = DoclingDocument(name="generated")
        doc.add_page(page_no=1, size=Size(width=200, height=300))
        prov = ProvenanceItem(page_no=1, bbox=BoundingBox(l=0, t=0, r=50, b=30), charspan=(0, 4))
        doc.add_text(label=DocItemLabel.TEXT, text="Policy ID_42", prov=prov)
        doc.add_text(label=DocItemLabel.TEXT, text="Unique first line\nUnique second line", prov=prov)
        result = normalize_docling(doc, source_sha256=SHA, provider_version="2.150.1",
                                   requested_capabilities=("text", "layout"))
        self.assertEqual(result.layout_artifacts[0].text, "Policy ID_42")
        result.layout_artifacts.append(LayoutArtifact("caption", 1, text="Supplemental caption"))
        with TemporaryDirectory() as directory:
            out = Path(directory) / "export"
            export_result(result, out, markdown=True, pages=True)
            combined = (out / "document.md").read_text(encoding="utf-8")
            page = (out / "page_0001.md").read_text(encoding="utf-8")
        self.assertEqual(combined, to_markdown(result))
        self.assertEqual(page, to_page_markdown(result, 1))
        for output in (combined, page):
            for fragment in ("Policy ID", "Unique first line", "Unique second line", "Supplemental caption"):
                self.assertEqual(output.count(fragment), 1)
            self.assertIn("## Layout Artifacts", output)
            self.assertIn("bbox=", output)


@unittest.skipUnless(ARTIFACTS, "requires explicitly prepared Docling CPU models")
class LiveDoclingTests(unittest.TestCase):
    def test_real_table_associations_order_and_independent_normalization(self):
        from docling.document_converter import DocumentConverter

        pdf = layout_pdf()
        options = ExtractOptions(provider="docling", capabilities=REQUESTED, pagewise=True,
                                 provider_config={"artifacts_path": ARTIFACTS})
        supplied = []
        original = DocumentConverter.convert

        def capture(converter, *args, **kwargs):
            outcome = original(converter, *args, **kwargs)
            supplied.append(outcome)
            return outcome

        with (patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")),
              patch.object(socket.socket, "connect_ex", side_effect=AssertionError("unexpected network")),
              patch("huggingface_hub.file_download.http_get", side_effect=AssertionError("unexpected model download")),
              patch.object(DocumentConverter, "convert", autospec=True, side_effect=capture) as convert,
              patch("pagewise_extract.providers.pdfium.PDFiumProvider.extract",
                    side_effect=AssertionError("unexpected Pagewise PDFium extraction")),
              patch("pagewise_extract.providers.rapidocr.RapidOCRProvider.extract",
                    side_effect=AssertionError("unexpected RapidOCR extraction"))):
            start = time.perf_counter()
            result = extract(pdf, options=options)
            self.assertEqual(convert.call_count, 1)
        if os.environ.get("PAGEWISE_MEASURE_DOCLING"):
            print(f"warm table fixture: {time.perf_counter() - start:.3f}s", flush=True)
            if os.name == "nt":
                import psutil

                peak = psutil.Process().memory_info().peak_wset
            else:
                import resource

                peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
            print(f"test process peak RSS: {peak} bytes", flush=True)
        self.assertEqual(result.status, "ok", result.to_dict())
        self.assertEqual(result.used_capabilities, list(REQUESTED))
        text = result.pages[0]["text"]
        labels = ["Alpha intake", "First left record", "Third left record", "Beta review", "First right record"]
        orders = [text.index(label) for label in labels]
        self.assertEqual(orders, sorted(orders))
        table, = (artifact for artifact in result.layout_artifacts if artifact.kind == "table")
        self.assertEqual(table.page_number, 2)
        expected = [["Region", "Units", "Total"], ["Harbor", "17", "910"], ["Ridge", "23", "740"],
                    ["Grove", "39", "620"], ["Valley", "45", "830"]]
        self.assertEqual(table.rows, expected)
        self.assertEqual([(cell["row_start"], cell["column_start"], cell["text"])
                          for cell in table.metadata["cells"]],
                         [(r, c, value) for r, row in enumerate(expected) for c, value in enumerate(row)])
        self.assertEqual(to_markdown(result).count("Harbor"), 1)
        with (patch.object(DocumentConverter, "convert", side_effect=AssertionError("independent conversion")),
              patch("pagewise_extract.providers.docling._converter", side_effect=AssertionError("independent loading"))):
            normalized = normalize_docling(
                supplied[0], source_sha256=compute_sha256(pdf), provider_version=DOCLING_VERSION, pagewise=True,
            )
            with self.assertRaises(ConfigurationError):
                normalize_docling(supplied[0], source_sha256=SHA, provider_version=DOCLING_VERSION)
            from docling.datamodel.base_models import ConversionStatus, DoclingComponentType, ErrorItem

            partial = supplied[0].model_copy(update={
                "status": ConversionStatus.PARTIAL_SUCCESS, "pages": supplied[0].pages[:1],
                "errors": [ErrorItem(component_type=DoclingComponentType.PIPELINE, module_name="test",
                                     error_message="private upstream detail", page_no=2)],
            })
            held = normalize_docling(partial, source_sha256=compute_sha256(pdf), provider_version=DOCLING_VERSION)
            self.assertEqual((held.status, held.page_refs[1].status), ("partial_failure", "failed"))
            self.assertNotIn("Harbor", held.text)
            fatal = partial.model_copy(update={"status": ConversionStatus.FAILURE})
            with self.assertRaises(ProviderError):
                normalize_docling(fatal, source_sha256=compute_sha256(pdf), provider_version=DOCLING_VERSION)
        self.assertEqual(normalized.to_dict(), result.to_dict())

    def test_live_table_switch_and_no_table_evidence(self):
        pdf = layout_pdf(no_table=True)
        options = ExtractOptions(provider="docling", capabilities=("text", "layout"),
                                 provider_config={"artifacts_path": ARTIFACTS})
        with patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")):
            start = time.perf_counter()
            simple = extract(pdf, options=options)
            if os.environ.get("PAGEWISE_MEASURE_DOCLING"):
                print(f"cold layout fixture: {time.perf_counter() - start:.3f}s", flush=True)
            converter = _converter(Path(ARTIFACTS).resolve(), False, options.native_timeout)
            self.assertFalse(next(iter(converter.format_to_options.values())).pipeline_options.do_table_structure)
            scan = extract(synthetic_pdf(("", True), ("", False)), options=options)
            start = time.perf_counter()
            complete = extract(pdf, options=replace(options, capabilities=REQUESTED))
            if os.environ.get("PAGEWISE_MEASURE_DOCLING"):
                print(f"cold table-enabled fixture: {time.perf_counter() - start:.3f}s", flush=True)
        self.assertEqual((simple.status, complete.status), ("ok", "ok"))
        self.assertIn("tables", complete.used_capabilities)
        self.assertFalse(any(artifact.kind == "table" for artifact in complete.layout_artifacts))
        self.assertEqual((scan.status, [ref.status for ref in scan.page_refs]),
                         ("quality_unresolved", ["quality_unresolved", "quality_unresolved"]))
