"""Local OCR routing, model preparation boundaries, and opt-in live smoke."""

import hashlib
import importlib.util
import io
import os
import socket
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pagewise_extract import (
    DependencyMissingError, ExtractOptions, InvalidInputError, ProviderError, UnsupportedCapabilityError, extract,
)
from pagewise_extract.models import ProviderCapability
from pagewise_extract.providers import ocr_models, rapidocr

from test_document import NOTICE, synthetic_pdf


class OCRContractTests(unittest.TestCase):
    def test_named_ocr_options_override_profile_defaults(self):
        options = ExtractOptions.from_profile(
            {"ocr": "auto", "language": "en", "ocr_model": "pp-ocrv6-medium"},
            ocr="always", language="fr",
        )
        self.assertEqual((options.ocr, options.language, options.ocr_model), ("always", "fr", "pp-ocrv6-medium"))

    def test_enabled_ocr_preflights_even_for_native_text(self):
        source = synthetic_pdf((NOTICE, False))
        with patch.object(rapidocr, "check_runtime", side_effect=DependencyMissingError("Install the OCR extra.")):
            self.assertEqual(extract(source).text, NOTICE)
            with self.assertRaisesRegex(DependencyMissingError, "Install the OCR extra"):
                extract(source, options=ExtractOptions(ocr="auto"))

    def test_missing_and_corrupt_cache_is_read_only(self):
        asset = ocr_models.Artifact("test.onnx", hashlib.sha256(b"valid").hexdigest(), 5)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.onnx"
            options = ExtractOptions(model_cache=directory)
            with patch.object(ocr_models, "_locations", return_value=((asset, path),)), \
                    patch.object(ocr_models, "_download", side_effect=AssertionError("unexpected download")):
                with self.assertRaisesRegex(DependencyMissingError, "missing"):
                    ocr_models.prepared_paths(options)
                path.write_bytes(b"wrong")
                with self.assertRaisesRegex(DependencyMissingError, "corrupt"):
                    ocr_models.prepared_paths(options)
                self.assertEqual(path.read_bytes(), b"wrong")
                path.write_bytes(b"valid")
                self.assertEqual(ocr_models.prepare_models(options, announce=lambda _: None), (path,))

    def test_recognition_rejects_unreliable_lines_and_invalid_scores(self):
        cases = [
            (None, None, "quality_unresolved", "ocr_no_text"),
            (("Avis", "reçu"), (0.9, 0.1), "quality_unresolved", "ocr_low_confidence"),
            (("Avis",), (float("nan"),), "failed", "ocr_invalid_result"),
            (("Avis",), (0.9, 0.8), "failed", "ocr_invalid_result"),
        ]
        for lines, scores, status, reason in cases:
            with self.subTest(reason=reason):
                outcome = rapidocr._assess_output(SimpleNamespace(txts=lines, scores=scores), 0.5)
                self.assertEqual((outcome.text, outcome.status, outcome.reasons), ("", status, (reason,)))


@unittest.skipUnless(importlib.util.find_spec("PIL"), "requires the OCR image dependency")
class OCRRoutingTests(unittest.TestCase):
    def test_png_signature_wins_over_pdf_header_in_metadata(self):
        from PIL import Image, PngImagePlugin

        metadata = PngImagePlugin.PngInfo()
        metadata.add_text("Comment", "Conversion notes\n%PDF-1.7\nPNG preview")
        encoded = io.BytesIO()
        with Image.new("RGB", (20, 20), "white") as image:
            image.save(encoded, format="PNG", pnginfo=metadata)
        source = encoded.getvalue()
        self.assertIn(b"\n%PDF-1.7\n", source[:1024])
        outcome = rapidocr.Recognition("École", "ok", confidence=0.95, invoked=True)
        with patch.object(rapidocr.RapidOCRProvider, "validate", return_value=ProviderCapability("rapidocr", True)), \
                patch.object(rapidocr.RapidOCRProvider, "recognize", return_value=outcome) as recognize, \
                patch("pypdfium2.PdfDocument", side_effect=AssertionError("unexpected PDF open")) as open_pdf:
            for source_type in (None, "image/png"):
                with self.subTest(source_type=source_type):
                    result = extract(source, options=ExtractOptions(ocr="auto", source_type=source_type))
                    self.assertEqual((result.source_type, result.source_sha256, result.page_refs),
                                     ("image/png", hashlib.sha256(source).hexdigest(), []))
                    self.assertEqual((result.status, result.text, result.attempts[0].provider),
                                     ("ok", "École", "rapidocr"))
            open_pdf.assert_not_called()
            self.assertEqual(recognize.call_count, 2)

    def test_mixed_routes_only_unresolved_pages_and_keeps_partial_status(self):
        source = synthetic_pdf((NOTICE, False), ("2", True), ("", False), ("Avis reçu", False))
        options = ExtractOptions(ocr="auto", pagewise=True)
        outcome = rapidocr.Recognition("", "quality_unresolved", ("ocr_low_confidence",), 0.2, invoked=True)
        import pypdfium2

        with patch.object(rapidocr.RapidOCRProvider, "validate"), \
                patch.object(rapidocr.RapidOCRProvider, "recognize", return_value=outcome) as recognize, \
                patch.object(pypdfium2, "PdfDocument", wraps=pypdfium2.PdfDocument) as open_pdf, \
                self.assertLogs("pagewise_extract.document", "INFO") as logs:
            result = extract(source, options=options)
        self.assertEqual((open_pdf.call_count, recognize.call_count), (1, 1))
        self.assertEqual(result.status, "partial_failure")
        self.assertEqual([ref.status for ref in result.page_refs], ["ok", "quality_unresolved", "blank", "ok"])
        self.assertEqual(result.pages[1]["text"], "")
        self.assertEqual([(a.page_number, a.provider) for a in result.attempts],
                         [(1, "pdfium"), (2, "pdfium"), (2, "rapidocr"), (3, "pdfium"), (4, "pdfium")])
        self.assertTrue(result.ocr["used"])
        self.assertEqual(result.attempts[2].confidence, 0.2)
        self.assertIn("page 2/4 provider=rapidocr outcome=quality_unresolved", "\n".join(logs.output))

    def test_forced_ocr_bypasses_native_text_and_preserves_errors(self):
        source = synthetic_pdf((NOTICE, False))
        with patch.object(rapidocr.RapidOCRProvider, "validate"), \
                patch("pypdfium2.PdfPage.get_textpage", side_effect=AssertionError("native text opened")), \
                patch.object(rapidocr.RapidOCRProvider, "recognize", return_value=rapidocr.Recognition(
                    "", "failed", ("ocr_execution_failed",)
                )):
            with self.assertRaisesRegex(ProviderError, "could not process"):
                extract(source, options=ExtractOptions(ocr="always"))
            with self.assertRaisesRegex(ProviderError, "render pixel limit"):
                extract(source, options=ExtractOptions(ocr="always", max_image_pixels=10))

    def test_ocr_page_number_alone_is_unresolved(self):
        with patch.object(rapidocr.RapidOCRProvider, "validate"), \
                patch.object(rapidocr.RapidOCRProvider, "recognize", return_value=rapidocr.Recognition(
                    "2", "ok", confidence=0.99, invoked=True,
                )):
            result = extract(synthetic_pdf(("2", True)), options=ExtractOptions(ocr="auto"))
        self.assertEqual((result.status, result.text), ("quality_unresolved", ""))
        self.assertIn("ocr_page_number_only", result.page_refs[0].reasons)

    def test_supported_standalone_source_checks(self):
        from PIL import Image

        content = io.BytesIO()
        with Image.new("RGBA", (20, 20)) as image:
            image.save(content, format="PNG")
        source = content.getvalue()
        with self.assertRaises(UnsupportedCapabilityError):
            extract(source)
        with self.assertRaises(UnsupportedCapabilityError):
            extract(source, options=ExtractOptions(ocr="auto", pagewise=True))
        outcome = rapidocr.Recognition("École", "ok", confidence=0.95, invoked=True)
        with patch.object(rapidocr.RapidOCRProvider, "validate", return_value=ProviderCapability("rapidocr", True)), \
                patch.object(rapidocr.RapidOCRProvider, "recognize", return_value=outcome) as recognize, \
                patch("pypdfium2.PdfDocument", side_effect=AssertionError("unexpected PDF open")):
            with self.assertRaisesRegex(InvalidInputError, "max_image_pixels"):
                extract(source, options=ExtractOptions(ocr="auto", max_image_pixels=10))
            with self.assertRaises(InvalidInputError):
                extract(source[:20], options=ExtractOptions(ocr="auto"))
            result = extract(source, options=ExtractOptions(ocr="always", provider="rapidocr"))
        self.assertEqual((result.text, result.source_type, result.source_sha256),
                         ("École", "image/png", hashlib.sha256(source).hexdigest()))
        self.assertEqual(result.page_refs, [])
        self.assertIsNone(result.attempts[0].page_number)
        self.assertEqual(recognize.call_count, 1)


OCR_CACHE = os.environ.get("PAGEWISE_TEST_OCR_CACHE")
FIELDS = (
    "Référence R-414",
    "Employeur Mairie de Lyon",
    "Poste Chargé de projet",
    "Lieu Lyon",
    "Publication 14 mai 2026",
    "Date limite 28 juin 2026",
    "Contrat Temps plein",
    "Contact mairie@example.org",
)


def french_fixture():
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("L", (980, 1260), 255)
    draw = ImageDraw.Draw(image)
    font = ImageFont.truetype("arial.ttf" if os.name == "nt" else "DejaVuSans.ttf", size=43)
    for number, field in enumerate(FIELDS):
        draw.text((65, 85 + 105 * number), field, fill=0, font=font)
    return image


@unittest.skipUnless(OCR_CACHE, "requires explicitly prepared models")
class LiveOCRTests(unittest.TestCase):
    def test_offline_french_image_and_pdf_routes_reuse_cpu_session(self):
        from rapidocr.utils.download_file import DownloadFile
        from pypdfium2 import PdfDocument

        options = ExtractOptions(ocr="auto", language="fr", model_cache=OCR_CACHE, pagewise=True)
        with french_fixture() as image:
            photo = io.BytesIO()
            image.save(photo, format="JPEG", quality=91)
            raster = (*image.size, image.tobytes())
        scan = synthetic_pdf(("", True), raster=raster)
        mixed = synthetic_pdf(
            (NOTICE, False), ("2", True), ("/12 /34 /56", True), ("", False),
            raster=raster, hidden_text_pages=(3,),
        )
        image_options = ExtractOptions(ocr="always", language="fr", model_cache=OCR_CACHE)
        assets = {path: path.stat().st_mtime_ns for path in Path(OCR_CACHE).rglob("*.onnx")}
        rapidocr._SESSIONS.clear()
        with patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")), \
                patch.object(DownloadFile, "run", side_effect=AssertionError("unexpected model download")), \
                patch.object(rapidocr, "_new_engine", wraps=rapidocr._new_engine) as create_engine, \
                patch("pypdfium2.PdfDocument", wraps=PdfDocument) as open_pdf:
            native = extract(synthetic_pdf((NOTICE, False)), options=options)
            self.assertEqual((native.text, native.ocr["used"], create_engine.call_count), (NOTICE, False, 0))
            direct = extract(photo.getvalue(), options=image_options)
            self.assertEqual(open_pdf.call_count, 1)
            self.assert_fields(direct.text)
            self.assertEqual(direct.page_refs, [])
            scanned = extract(scan, options=options)
            self.assert_fields(scanned.text)
            result = extract(mixed, options=options)
            self.assertEqual((result.status, len(result.page_refs)), ("ok", 4))
            self.assertEqual(result.pages[0]["text"], NOTICE)
            self.assert_fields(result.pages[1]["text"])
            self.assert_fields(result.pages[2]["text"])
            self.assertIn("encoded_glyph_stream", next(
                a.reasons for a in result.attempts if a.provider == "pdfium" and a.page_number == 3
            ))
            self.assertEqual(result.pages[3]["status"], "blank")
            self.assertEqual(open_pdf.call_count, 3)
            self.assertEqual(create_engine.call_count, 1)
            medium = extract(photo.getvalue(), options=ExtractOptions(
                ocr="always", language="fr", model_cache=OCR_CACHE, ocr_model="pp-ocrv6-medium",
            ))
            self.assert_fields(medium.text)
            self.assertEqual(create_engine.call_count, 2)
        self.assertEqual({path: path.stat().st_mtime_ns for path in Path(OCR_CACHE).rglob("*.onnx")}, assets)

    def assert_fields(self, text):
        for field in FIELDS:
            self.assertIn(field, text, f"{ascii(field)} missing from {ascii(text)}")
