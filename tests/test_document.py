"""Document contracts exercised without any OCR or optional test dependency."""

import hashlib
import importlib.metadata
import io
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import pagewise_extract
from pagewise_extract import (
    CommandProvider,
    ConfigurationError,
    DependencyMissingError,
    ExtractOptions,
    InvalidInputError,
    PageReference,
    ProviderError,
    ProviderResult,
    UnsupportedCapabilityError,
    extract,
    normalize_result,
)
from pagewise_extract.models import ProviderCapability

NOTICE = "Avis reçu. Référence R-414 et date du dépôt au guichet de la mairie."
ENTRYPOINT_MODULE = "pagewise_example_provider"


def synthetic_pdf(*pages, raster=None, hidden_text_pages=(), prefix=b"", jpeg=False, repeated=False,
                  rotations=None, masked=False, form=False, page_commands=None):
    """Create a small WinAnsi PDF with optional image-only or image-backed pages."""
    width, height, pixels = raster or (2, 2, b"\x15\x99\x99\x15")
    compressed = pixels if jpeg else zlib.compress(pixels)
    rotations = rotations or {}
    mask_number = 5 + 2 * len(pages)
    page_image_object = mask_number + int(masked) if form else 4
    mask = b" /SMask %d 0 R" % mask_number if masked else b""
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Count %d /Kids [%s] >>" % (
            len(pages), b" ".join(b"%d 0 R" % (5 + 2 * i) for i in range(len(pages)))
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray "
        b"/BitsPerComponent 8 /Filter /%s /Length %d%s >>\nstream\n%s\nendstream"
        % (width, height, b"DCTDecode" if jpeg else b"FlateDecode", len(compressed), mask, compressed),
    ]
    for page_number, (text, image) in enumerate(pages, start=1):
        data = b"q 420 0 0 540 20 80 cm /Im0 Do Q\n" if image else b""
        if image and repeated:
            data += b"q 35 0 0 35 450 50 cm /Im0 Do Q\n"
        if text:
            rendering = b"3 Tr " if page_number in hidden_text_pages else b""
            data += b"BT " + rendering + b"/F1 12 Tf 40 40 Td (" + text.encode("cp1252") + b") Tj ET\n"
        if page_commands:
            data += page_commands.get(page_number, b"")
        objects.extend([
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 500 700] "
            b"/Resources << /Font << /F1 3 0 R >> /XObject << /Im0 %d 0 R >> >> "
            b"/Rotate %d /Contents %d 0 R >>"
            % (page_image_object, rotations.get(page_number, 0), len(objects) + 2),
            b"<< /Length %d >>\nstream\n" % len(data) + data + b"endstream",
        ])
    if masked:
        transparency = zlib.compress(bytes(width * height))
        objects.append(
            b"<< /Type /XObject /Subtype /Image /Width %d /Height %d /ColorSpace /DeviceGray "
            b"/BitsPerComponent 8 /Filter /FlateDecode /Length %d >>\nstream\n%s\nendstream"
            % (width, height, len(transparency), transparency)
        )
    if form:
        stream = b"/Photo Do\n"
        objects.append(
            b"<< /Type /XObject /Subtype /Form /BBox [0 0 1 1] /Resources << /XObject << /Photo 4 0 R >> >> "
            b"/Length %d >>\nstream\n%sendstream" % (len(stream), stream)
        )
    document = bytearray(prefix + b"%PDF-1.4\n")
    offsets = [0]
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(document))
        document.extend(b"%d 0 obj\n%s\nendobj\n" % (number, obj))
    xref = len(document)
    document.extend(b"xref\n0 %d\n0000000000 65535 f \n" % len(offsets))
    for offset in offsets[1:]:
        document.extend(b"%010d 00000 n \n" % offset)
    document.extend(b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(offsets), xref))
    return bytes(document)


class NativeDocumentTests(unittest.TestCase):
    def test_pdf_header_after_leading_bytes(self):
        document = synthetic_pdf(("Avis reçu", False), prefix=b"% leading comment\n")
        result = extract(document)
        self.assertEqual((result.source_type, result.text), ("application/pdf", "Avis reçu"))

    def test_real_pdf_inputs_and_one_open_without_rendering(self):
        import pypdfium2

        content = synthetic_pdf((NOTICE, False), ("Avis reçu", False), ("", False))
        stream = io.BytesIO(content)
        stream.seek(9)
        logger = logging.getLogger("document.test")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "native.pdf"
            path.write_bytes(content)
            with patch.object(pypdfium2, "PdfDocument", wraps=pypdfium2.PdfDocument) as open_pdf, \
                    patch.object(pypdfium2.PdfPage, "render", side_effect=AssertionError("unexpected render")), \
                    self.assertLogs(logger, logging.INFO) as log:
                result = extract(stream, options=ExtractOptions(pagewise=True), logger=logger)
            self.assertEqual(open_pdf.call_count, 1)
            self.assertEqual(extract(path).to_dict(), extract(content).to_dict())
            self.assertEqual(list(Path(directory).iterdir()), [path])
        self.assertEqual(stream.tell(), 9)
        self.assertEqual(result.source_sha256, hashlib.sha256(content).hexdigest())
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.text, NOTICE + "\n\nAvis reçu\n\n")
        self.assertEqual([r.status for r in result.page_refs], ["ok", "ok", "blank"])
        self.assertEqual(result.pages[1]["text"], "Avis reçu")
        self.assertEqual(result.text[result.page_refs[1].start:result.page_refs[1].end], "Avis reçu")
        self.assertNotIn("pages", extract(content).to_dict())
        self.assertEqual((log.records[1].page_number, log.records[1].total_pages), (2, 3))
        self.assertNotIn(NOTICE, "\n".join(log.output))

    def test_native_quality_and_blank_outcomes(self):
        content = synthetic_pdf((NOTICE, False), ("7", True), ("/12 /34 /56", False), ("7", False))
        result = extract(content)
        self.assertEqual(result.status, "partial_failure")
        self.assertEqual(result.text.strip(), NOTICE)
        self.assertIn("image_without_usable_text", result.page_refs[1].reasons)
        self.assertIn("encoded_glyph_stream", result.page_refs[2].reasons)
        self.assertIn("page_number_only", result.page_refs[3].reasons)
        self.assertEqual(extract(synthetic_pdf(("", False))).status, "quality_unresolved")
        self.assertEqual(extract(synthetic_pdf(("", True))).page_refs[0].status, "quality_unresolved")

    def test_input_and_configuration_limits(self):
        content = synthetic_pdf(("Avis reçu", False), ("", False))
        result = extract(content, options=ExtractOptions(max_input_bytes=len(content), max_pdf_pages=2))
        self.assertEqual(result.status, "ok")
        stream = io.BytesIO(content)
        stream.seek(7)
        with self.assertRaises(InvalidInputError):
            extract(stream, options=ExtractOptions(max_input_bytes=len(content) - 1))
        self.assertFalse(stream.closed)
        self.assertEqual(stream.tell(), 7)
        with self.assertRaises(InvalidInputError):
            extract(content, options=ExtractOptions(max_pdf_pages=1))
        for invalid in (b"", b"%PDF-1.7\ninvalid", io.StringIO("text")):
            with self.subTest(invalid=type(invalid)), self.assertRaises(InvalidInputError):
                extract(invalid)
        with self.assertRaises(ConfigurationError):
            extract(content, options=ExtractOptions(native_timeout=float("inf")))
        with patch("pagewise_extract.providers.pdfium.time.monotonic", side_effect=[0, 0, 121, 121]):
            with self.assertRaisesRegex(ProviderError, "time budget"):
                extract(content)


class LocalAdapter:
    id = "local"
    version = "1.0"
    contract_version = "1"
    input_types = ("text/plain",)
    capabilities = ("text",)

    def validate(self, options):
        if set(options.provider_config) - {"uppercase"}:
            raise ConfigurationError("Unknown option")
        return ProviderCapability(self.id, True)

    def extract(self, request):
        text = request.content.decode("utf-8")
        if request.options.provider_config.get("uppercase"):
            text = text.upper()
        return ProviderResult(text, "ok")


class ProviderTests(unittest.TestCase):
    def test_positional_provider_config_reaches_registered_adapter(self):
        configuration = {"uppercase": True}
        options = ExtractOptions(
            "local", "never", False, "text/plain", ("text",), 50, 64 * 1024 * 1024, 1000, 120, configuration,
        )
        adapter = LocalAdapter()
        with patch.object(adapter, "validate", wraps=adapter.validate) as validate:
            result = extract(b"notice", options=options, providers={"local": adapter})
        self.assertIs(validate.call_args.args[0].provider_config, configuration)
        self.assertEqual(result.text, "NOTICE")

    def test_pdf_provider_must_account_for_each_known_physical_page(self):
        class PDFAdapter(LocalAdapter):
            input_types = ("application/pdf",)

            def extract(self, request):
                return supplied

        source = synthetic_pdf(("First", False), ("Second", False), ("Third", False))
        options = ExtractOptions(provider="local", pagewise=True)
        adapter = PDFAdapter()
        with patch("pypdfium2.PdfDocument", side_effect=AssertionError("unexpected PDF open")):
            for first, second in [(1, 3), (2, 3)]:
                supplied = ProviderResult("First\n\nThird", "ok", page_refs=[
                    PageReference(first, 0, 5, "ok"), PageReference(second, 7, 12, "ok"),
                ])
                with self.subTest(pages=(first, second)), self.assertRaisesRegex(ProviderError, "consecutive"):
                    extract(source, options=options, providers={"local": adapter})
            supplied = ProviderResult("First\n\n\n\nThird", "partial_failure", page_refs=[
                PageReference(1, 0, 5, "ok"), PageReference(2, 7, 7, "quality_unresolved"),
                PageReference(3, 9, 14, "ok"),
            ])
            result = extract(source, options=options, providers={"local": adapter})
            self.assertEqual(result.status, "partial_failure")
            self.assertEqual([p["text"] for p in result.pages], ["First", "", "Third"])
            supplied.status = "ok"
            with self.assertRaisesRegex(ProviderError, "inconsistent"):
                extract(source, options=options, providers={"local": adapter})

    def test_local_and_precomputed_result_without_pdf_open(self):
        with patch("pypdfium2.PdfDocument", side_effect=AssertionError("unexpected PDF open")):
            registered = LocalAdapter()
            result = extract(
                b"Avis", providers={"local": registered},
                options=ExtractOptions(provider="local", source_type="text/plain", provider_config={"uppercase": True}),
            )
            self.assertEqual((result.text, result.page_refs), ("AVIS", []))
            normalized = normalize_result(
                ProviderResult("é\r\n\r\nx", "ok", page_refs=[
                    PageReference(1, 0, 1, "ok"), PageReference(2, 5, 6, "ok"),
                ]),
                source_sha256="a" * 64, source_type="application/pdf", provider_id="supplied", provider_version="1",
            )
        self.assertEqual(normalized.text, "é\n\nx")
        self.assertEqual(normalized.page_refs[1].start, 3)
        self.assertEqual(normalized.attempts[1].page_number, 2)

    def test_provider_selection_failures_and_lazy_discovery(self):
        options = ExtractOptions(provider="local", source_type="text/plain")
        adapter = LocalAdapter()
        with self.assertRaises(DependencyMissingError):
            extract(b"test", options=options)
        with self.assertRaisesRegex(ConfigurationError, "Duplicate"):
            extract(synthetic_pdf(("Avis reçu", False)), providers={"pdfium": adapter})
        adapter.contract_version = "2"
        with self.assertRaisesRegex(ProviderError, "contract version 1"):
            extract(b"test", options=options, providers={"local": adapter})
        with patch("pagewise_extract.providers.registry.entry_points") as discover:
            from importlib.metadata import EntryPoint

            unselected = EntryPoint("unused", "missing_pagewise_module:factory", "pagewise_extract.providers")
            discover.return_value = (unselected,)
            self.assertEqual(extract(synthetic_pdf(("Avis reçu", False))).status, "ok")
            with self.assertRaisesRegex(ConfigurationError, "Duplicate"):
                extract(synthetic_pdf(("Avis reçu", False)), providers={"unused": adapter})
            with self.assertRaisesRegex(DependencyMissingError, "Install"):
                extract(b"test", options=ExtractOptions(provider="unused"))
        with self.assertRaisesRegex(UnsupportedCapabilityError, "physical page references"):
            normalize_result(
                ProviderResult("text", "ok"), source_sha256="a" * 64, source_type="application/pdf",
                provider_id="local", provider_version="1",
            )

    def test_command_round_trip_and_bounded_failures(self):
        def run(code, **limits):
            command = CommandProvider(
                "example-command", "1", (sys.executable, "-c", code), ("text/plain",), **limits
            )
            return extract(
                "déjà".encode(), options=ExtractOptions(provider=command.id, source_type="text/plain"),
                providers={command.id: command},
            )

        script = (
            "import base64, hashlib, json, sys;"
            "r=json.load(sys.stdin); data=base64.b64decode(r['content_base64']);"
            "assert r['contract_version']=='1' and r['source_type']=='text/plain';"
            "assert r['source_sha256']==hashlib.sha256(data).hexdigest();"
            "assert r['requested_capabilities']==['text'];"
            "print(json.dumps(dict(contract_version='1', status='ok', text=data.decode().upper())))"
        )
        with patch("pypdfium2.PdfDocument", side_effect=AssertionError("unexpected PDF open")):
            self.assertEqual(run(script).text, "DÉJÀ")
        for code, limits, message in [
            ("print('private-source-text')", {}, "invalid JSON"),
            ("print('x'*2048)", {"stdout_limit": 256}, "stdout limit"),
            ("import sys; sys.stderr.write('x'*2048)", {"stderr_limit": 256}, "stderr limit"),
            ("import time; time.sleep(10)", {"timeout": 0.2}, "timed out"),
            ("import sys; sys.exit(5)", {}, "exited unsuccessfully"),
            ("print('{\"contract_version\":\"2\",\"status\":\"ok\",\"text\":\"valid\"}')", {}, "contract version"),
            ("print('{\"contract_version\":\"1\",\"status\":\"ok\",\"text\":\"valid\",\"page_refs\":["
             "{\"page_number\":1,\"start\":0,\"end\":50,\"status\":\"ok\"}]}')", {}, "require a PDF source"),
        ]:
            with self.subTest(message=message), self.assertRaisesRegex(ProviderError, message) as raised:
                run(code, **limits)
            self.assertNotIn("private-source-text", str(raised.exception))
        with self.assertRaisesRegex(ProviderError, "invalid page numbers or text offsets"):
            normalize_result(
                ProviderResult("text", "ok", page_refs=[PageReference(1, 0, 10, "ok")]),
                source_sha256="a" * 64, source_type="application/pdf", provider_id="local", provider_version="1",
            )


@unittest.skipUnless(os.environ.get("PAGEWISE_TEST_INSTALLED"), "requires the installed core and adapter wheels")
class InstalledWheelTests(unittest.TestCase):
    def test_installed_cli_json_isolated_from_provider_stdout(self):
        command = shutil.which("pagewise-extract")
        self.assertIsNotNone(command)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "example.txt"
            argv = [command, "extract", str(path), "--provider", "wheel-example", "--format", "json"]
            env = dict(os.environ, PAGEWISE_TEST_PROVIDER_OUTPUT="1")
            for text, exit_code in [("example text", 0), ("provider failure", 4)]:
                with self.subTest(exit_code=exit_code):
                    path.write_text(text, encoding="utf-8")
                    response = subprocess.run(argv, cwd=directory, capture_output=True, text=True, env=env, timeout=10)
                    self.assertEqual(response.returncode, exit_code, response.stderr)
                    data = json.loads(response.stdout)
                    self.assertEqual(data["schema_version"], "1")
                    if exit_code == 0:
                        self.assertEqual(data["text"], text)
                        self.assertIn("provider=wheel-example outcome=ok", response.stderr)
                    else:
                        self.assertEqual(data["errors"][0]["code"], "provider_failed")

    def test_installed_artifact_and_independent_entry_point(self):
        self.assertTrue(Path(pagewise_extract.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()))
        distribution = importlib.metadata.distribution("pagewise-extract")
        self.assertTrue(all("pagewise_pdf_extractor" not in str(file) for file in distribution.files))
        self.assertEqual([ep.name for ep in distribution.entry_points if ep.group == "console_scripts"],
                         ["pagewise-extract"])
        self.assertEqual([requirement for requirement in distribution.requires if "extra ==" not in requirement],
                         ["pypdfium2==5.13.0"])
        self.assertNotIn(ENTRYPOINT_MODULE, sys.modules)
        self.assertEqual(extract(synthetic_pdf(("Avis reçu", False))).text, "Avis reçu")
        self.assertNotIn(ENTRYPOINT_MODULE, sys.modules)
        with patch("pypdfium2.PdfDocument", side_effect=AssertionError("unexpected PDF open")):
            external = extract(b"external", options=ExtractOptions(provider="wheel-example", source_type="text/plain"))
        self.assertEqual((external.status, external.text, external.page_refs), ("ok", "external", []))
        self.assertIn(ENTRYPOINT_MODULE, sys.modules)

    def test_installed_cli_json_status_and_progress(self):
        command = shutil.which("pagewise-extract")
        self.assertIsNotNone(command)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "synthetic.pdf"
            path.write_bytes(synthetic_pdf((NOTICE, False), ("2", True), ("Avis reçu", False)))
            profile = root / "profile.json"
            profile.write_text('{"provider":"unavailable","pagewise":false}', encoding="utf-8")
            base = [command, "extract", str(path), "--format", "json"]
            partial = subprocess.run(base + ["--profile", str(profile), "--provider", "pdfium", "--pagewise"],
                                     cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(partial.returncode, 3, partial.stderr)
            data = json.loads(partial.stdout)
            self.assertEqual((data["schema_version"], data["status"]), ("1", "partial_failure"))
            self.assertEqual(len(data["pages"]), 3)
            self.assertIn("page 2/3", partial.stderr)
            self.assertNotIn("R-414", partial.stderr)
            for extra, exit_code, error_code in [
                (["--ocr", "auto", "--model-cache", str(root / "unprepared")], 4, "dependency_missing"),
                (["--provider", "missing"], 4, "dependency_missing"),
                (["--provider"], 2, "invalid_arguments"),
            ]:
                failure = subprocess.run(base + extra, cwd=root, capture_output=True, text=True, timeout=10)
                self.assertEqual(failure.returncode, exit_code)
                self.assertEqual(json.loads(failure.stdout)["errors"][0]["code"], error_code)


if __name__ == "__main__":
    unittest.main()
