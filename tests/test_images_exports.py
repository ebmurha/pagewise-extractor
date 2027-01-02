import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from pagewise_extract import (
    ConfigurationError, ExportError, ExtractOptions, ImageOptions, InvalidInputError, PreprocessOptions,
    ProviderError, UnsupportedCapabilityError, export_result, extract, extract_images, normalize_result, to_markdown,
    to_page_markdown,
)
from pagewise_extract.models import LayoutArtifact, PageReference, ProviderResult
from pagewise_extract.providers import pdfium, rapidocr
from test_document import NOTICE, synthetic_pdf
from test_ocr import OCR_CACHE, french_fixture

# Pillow-generated 2x2 grayscale JPEG, embedded verbatim to exercise a base-only install.
JPEG = base64.b64decode(
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0aHBwgJC4nICIsIxwc"
    "KDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAACAAIBAREA/8QAFAABAAAAAAAAAAAAAAAAAAAABv/EABQQAQAAAAAAAAAAAAAA"
    "AAAAAAD/2gAIAQEAAD8AMv/Z"
)


def cli(*args):
    return subprocess.run([sys.executable, "-B", "-m", "pagewise_extract.cli", *map(str, args)],
                          capture_output=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})


class EmbeddedImageTests(unittest.TestCase):
    def test_malformed_jpeg_frames_and_scans_are_incomplete(self):
        frame = JPEG.index(b"\xff\xc0")
        scan = JPEG.index(b"\xff\xda")
        entropy = scan + 2 + int.from_bytes(JPEG[scan + 2:scan + 4], "big")
        for label, payload in (
            ("empty frame", JPEG[:frame + 9] + b"\0" + JPEG[frame + 10:]),
            ("invalid sampling", JPEG[:frame + 11] + b"\x01" + JPEG[frame + 12:]),
            ("unknown scan component", JPEG[:scan + 5] + b"\x09" + JPEG[scan + 6:]),
            ("invalid scan range", JPEG[:scan + 7] + b"\x01" + JPEG[scan + 8:]),
            ("empty scan", JPEG[:entropy] + JPEG[-2:]),
        ):
            with self.subTest(label=label):
                content = synthetic_pdf(("", True), raster=(2, 2, payload), jpeg=True)
                result = extract_images(content)
                self.assertEqual((result.status, result.artifacts), ("partial_failure", ()))
                self.assertIn("image_unsupported", [warning.code for warning in result.warnings])

    def test_base_image_only_jpeg_occurrences_and_limits(self):
        from pypdfium2 import PdfDocument, PdfPage

        pdf = synthetic_pdf(("", True), ("", False), raster=(2, 2, JPEG), jpeg=True, repeated=True)
        stream = io.BytesIO(pdf)
        stream.seek(7)
        with (patch("pypdfium2.PdfDocument", wraps=PdfDocument) as opened,
              patch.object(PdfPage, "render", side_effect=AssertionError("unexpected rendering")),
              patch.object(PdfPage, "get_textpage", side_effect=AssertionError("unexpected text extraction"))):
            result = extract_images(stream)
        self.assertEqual((stream.tell(), opened.call_count, result.status, result.visited_pages), (7, 1, "ok", (1, 2)))
        first, second = result.artifacts
        self.assertNotEqual(first.id, second.id)
        for artifact in result.artifacts:
            self.assertEqual((artifact.data, artifact.width, artifact.height), (JPEG, 2, 2))
            self.assertEqual(artifact.payload_sha256, hashlib.sha256(JPEG).hexdigest())
            self.assertEqual(artifact.source_sha256, hashlib.sha256(pdf).hexdigest())
            self.assertIsNone(artifact.geometry)
        self.assertNotIn("data_base64", result.to_dict()["artifacts"][0])
        self.assertEqual(base64.b64decode(result.to_dict(inline=True)["artifacts"][0]["data_base64"]), JPEG)
        empty = extract_images(pdf, options=ImageOptions(pages=(2,)))
        self.assertEqual((empty.status, empty.artifacts), ("ok", ()))
        for settings, code in (
            (ImageOptions(max_artifacts=1), "image_artifact_limit"),
            (ImageOptions(max_artifact_bytes=10), "image_byte_limit"),
            (ImageOptions(max_total_bytes=len(JPEG)), "image_byte_limit"),
            (ImageOptions(max_image_pixels=3), "image_pixel_limit"),
            (ImageOptions(max_objects=1), "image_object_limit"),
        ):
            with self.subTest(code=code):
                restricted = extract_images(pdf, options=settings)
                self.assertEqual(restricted.status, "partial_failure")
                self.assertIn(code, {warning.code for warning in restricted.warnings})
        with self.assertRaises(ConfigurationError):
            extract_images(pdf, options=ImageOptions(max_inline_bytes=32)).to_dict(inline=True)
        with self.assertRaises(InvalidInputError):
            extract_images(pdf, options=ImageOptions(pages=(3,)))

    def test_combined_partial_and_unresolved_text(self):
        selection = ImageOptions()
        scan = synthetic_pdf(("", True), raster=(2, 2, JPEG), jpeg=True)
        held = extract(scan, options=ExtractOptions(image_options=selection))
        self.assertEqual((held.status, held.text, held.images.status), ("quality_unresolved", "", "ok"))
        combined = extract(synthetic_pdf((NOTICE, True)), options=ExtractOptions(image_options=selection))
        self.assertEqual((combined.status, combined.text, combined.images.status),
                         ("partial_failure", NOTICE, "partial_failure"))
        self.assertEqual(combined.images.warnings[0].code, "image_unsupported")
        with patch("pagewise_extract.images.ImageCollector", side_effect=AssertionError("unrequested image work")):
            ordinary = extract(synthetic_pdf((NOTICE, True)))
            self.assertNotIn("images", ordinary.to_dict())
        with self.assertRaises(UnsupportedCapabilityError):
            extract(scan, options=ExtractOptions(provider="example", image_options=selection))
        result = extract_images(scan)
        forged = replace(result, artifacts=(replace(result.artifacts[0], payload_sha256="a" * 64),))
        with self.assertRaises(ProviderError):
            normalize_result(ProviderResult(NOTICE, "ok", page_refs=[PageReference(1, 0, len(NOTICE), "ok")],
                                            images=forged),
                             source_sha256=result.source_sha256, source_type="application/pdf", provider_id="pdfium",
                             provider_version="test", image_options=selection)

    def test_nested_form_depth_is_reported(self):
        content = synthetic_pdf(("", True), raster=(2, 2, JPEG), jpeg=True, form=True)
        nested = extract_images(content)
        self.assertEqual((nested.status, nested.artifacts[0].data), ("ok", JPEG))
        shallow = extract_images(content, options=ImageOptions(max_depth=1))
        self.assertEqual((shallow.status, shallow.artifacts), ("partial_failure", ()))
        self.assertEqual(shallow.warnings[0].code, "image_depth_limit")

    def test_cli_image_export_and_json_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf = root / "scan.pdf"
            pdf.write_bytes(synthetic_pdf(("", True), raster=(2, 2, JPEG), jpeg=True))
            first = cli("images", pdf)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertNotIn("data_base64", json.loads(first.stdout)["artifacts"][0])
            self.assertEqual(list(root.iterdir()), [pdf])
            result = cli("images", pdf, "--export-dir", root / "out", "--export-images")
            self.assertEqual(result.returncode, 0, result.stderr)
            envelope = json.loads(result.stdout)
            filename = envelope["artifacts"][0]["file"]
            self.assertEqual((root / "out" / filename).read_bytes(), JPEG)
            self.assertEqual(envelope["exports"]["images"], {"p0001-e00001": filename})
            collision = cli("images", pdf, "--export-dir", root / "out", "--export-images")
            self.assertEqual(collision.returncode, 4)
            self.assertEqual(json.loads(collision.stdout)["errors"][0]["code"], "export_failed")


@unittest.skipUnless(find_spec("PIL"), "requires images extra")
class RasterImageTests(unittest.TestCase):
    def test_standalone_progressive_jpeg_remains_byte_exact(self):
        from PIL import Image

        with Image.new("L", (19, 26), 127) as image, io.BytesIO() as buffer:
            image.save(buffer, format="JPEG", progressive=True)
            payload = buffer.getvalue()
        self.assertIn(b"\xff\xc2", payload)
        pdf = synthetic_pdf(("", True), raster=(19, 26, payload), jpeg=True)
        result = extract_images(pdf)
        self.assertEqual(result.status, "ok")
        artifact, = result.artifacts
        self.assertEqual((artifact.width, artifact.height, artifact.data), (19, 26, payload))

    def test_decoded_pixels_rotated_render_and_crop_geometry(self):
        from PIL import Image

        pdf = synthetic_pdf(("", True), ("", False), rotations={1: 90})
        settings = ImageOptions(("embedded", "rendered", "cropped"), (1,), 72,
                                crops={1: ((400, 100, 430, 130),)}, decode_embedded=True)
        image_result = extract_images(pdf, options=settings)
        self.assertEqual((image_result.status, image_result.visited_pages), ("ok", (1,)))
        decoded, rendered, crop = image_result.artifacts
        self.assertEqual([a.kind for a in image_result.artifacts],
                         ["embedded_decoded", "rendered_page", "cropped_region"])
        with Image.open(io.BytesIO(decoded.data)) as raster:
            self.assertEqual(list(raster.convert("L").tobytes()), [21, 153, 153, 21])
        with Image.open(io.BytesIO(rendered.data)) as raster, Image.open(io.BytesIO(crop.data)) as cut:
            self.assertEqual((raster.size, cut.size), ((700, 500), (30, 30)))
            self.assertEqual(cut.getpixel((5, 5)), raster.getpixel((405, 105)))
            self.assertNotEqual(cut.getpixel((5, 5)), raster.getpixel((0, 0)))
        self.assertEqual(crop.geometry.transform, (1, 0, 400, 0, 1, 100))
        self.assertEqual((crop.geometry.render_dpi, crop.geometry.page_number), (72, 1))
        with self.assertRaises(InvalidInputError):
            extract_images(pdf, options=replace(settings, crops={1: ((0, 0, 701, 2),)}))

    def test_masked_payload_is_not_page_appearance(self):
        from PIL import Image

        pdf = synthetic_pdf(("", True), masked=True)
        decoded, rendered = extract_images(
            pdf, options=ImageOptions(("embedded", "rendered"), render_dpi=72, decode_embedded=True)
        ).artifacts
        self.assertIn("mask_and_page_appearance_unverified", decoded.limitations)
        self.assertIsNone(decoded.geometry)
        with Image.open(io.BytesIO(decoded.data)) as pixels, Image.open(io.BytesIO(rendered.data)) as page:
            self.assertEqual(pixels.convert("L").getpixel((0, 0)), 21)
            self.assertEqual(page.convert("L").getpixel((50, 150)), 255)


class ExportTests(unittest.TestCase):
    def test_source_image_markup_is_inert_in_document_and_page_exports(self):
        text = (
            "**Caption** ![inline](https://example.invalid/inline.png)\n\n"
            "![reference][photo]\n\n[photo]: https://example.invalid/reference.png\n\n"
            '<picture><SOURCE srcset="https://example.invalid/responsive.png">'
            '<Img src="https://example.invalid/photo.png"></picture>'
        )
        artifact = LayoutArtifact("caption", 1, text='<svg><image href="local.png" /></svg>')
        result = normalize_result(
            ProviderResult(text, "ok", page_refs=[PageReference(1, 0, len(text), "ok")],
                           layout_artifacts=[artifact]),
            source_sha256="a" * 64, source_type="application/pdf", provider_id="example", provider_version="1",
        )
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "out"
            export_result(result, target, markdown=True, pages=True)
            self.assertEqual(sorted(p.name for p in target.iterdir()), ["document.md", "page_0001.md"])
            self.assertEqual((target / "document.md").read_text(encoding="utf-8"), to_markdown(result))
            self.assertEqual((target / "page_0001.md").read_text(encoding="utf-8"), to_page_markdown(result, 1))
        self.assertEqual(result.text, text)
        standalone = normalize_result(
            ProviderResult(text, "ok", layout_artifacts=[artifact]), source_sha256="b" * 64,
            source_type="text/plain", provider_id="example", provider_version="1",
        )
        for markdown in (to_markdown(result), to_page_markdown(result, 1), to_markdown(standalone)):
            self.assertIn("**Caption**", markdown)
            self.assertIn(r"!\[inline]", markdown)
            self.assertIn(r"!\[reference][photo]", markdown)
            self.assertIn("&lt;Img", markdown)
            self.assertIn("&lt;SOURCE", markdown)
            self.assertIn("&lt;image", markdown)
            self.assertIn("https://example.invalid/inline.png", markdown)
            self.assertNotIn("![", markdown)
            self.assertNotRegex(markdown, r"(?i)<(?:img|picture|source|svg|image)\b")

    def test_pure_serialization_and_independent_output_modes(self):
        text = "Résumé\n\n| Name |\n| --- |\n\n"
        provider = ProviderResult(text, "ok", page_refs=[
            PageReference(1, 0, len(text) - 2, "ok"), PageReference(2, len(text), len(text), "blank"),
        ], layout_artifacts=[LayoutArtifact("table", 1, text="| Name |\n| --- |")])
        result = normalize_result(provider, source_sha256="a" * 64, source_type="application/pdf",
                                  provider_id="example", provider_version="1")
        combined = to_markdown(result)
        self.assertEqual(combined.count("| Name |"), 1)
        self.assertLess(combined.index("# Page 1"), combined.index("# Page 2"))
        self.assertIn("_Blank page._", combined)
        self.assertNotIn("pages", result.to_dict())
        with tempfile.TemporaryDirectory() as directory, patch(
            "pagewise_extract.document.extract", side_effect=AssertionError("unexpected extraction")
        ):
            root = Path(directory)
            for name, options, expected in (
                ("combined", {"markdown": True}, ["document.md"]),
                ("pages", {"pages": True}, ["page_0001.md", "page_0002.md"]),
                ("both", {"markdown": True, "pages": True}, ["document.md", "page_0001.md", "page_0002.md"]),
            ):
                export_result(result, root / name, **options)
                self.assertEqual(sorted(p.name for p in (root / name).iterdir()), expected)
            self.assertEqual((root / "combined" / "document.md").read_text(encoding="utf-8"), combined)

    def test_reject_paths_and_cleanup_after_write_and_publish_failures(self):
        result = extract(synthetic_pdf((NOTICE, False), ("", False)))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            outside = root / "existing"
            outside.mkdir()
            sentinel = outside / "sentinel"
            sentinel.write_bytes(b"keep")
            for path in (outside, root / "existing" / ".." / "traversal", root / "missing" / "child",
                         root / "invalid\0name"):
                with self.assertRaises(ExportError):
                    export_result(result, path, markdown=True)
            alias = root / "alias"
            try:
                alias.symlink_to(outside, target_is_directory=True)
            except OSError:
                pass
            else:
                for path in (alias, alias / "child"):
                    with self.assertRaises(ExportError):
                        export_result(result, path, markdown=True)

            from pagewise_extract import export
            original = export._write_file

            def fail_second(path, payload):
                if path.name == "page_0002.md":
                    raise OSError("simulated write failure")
                original(path, payload)

            with patch.object(export, "_write_file", side_effect=fail_second), self.assertRaises(ExportError):
                export_result(result, root / "failed", pages=True)
            self.assertFalse((root / "failed").exists())

            original_rename = export._rename_new

            def concurrent_directory(stage, target, fd):
                target.mkdir()
                original_rename(stage, target, fd)

            with patch.object(export, "_rename_new", side_effect=concurrent_directory), self.assertRaises(ExportError):
                export_result(result, root / "race", markdown=True)
            self.assertEqual(list((root / "race").iterdir()), [])
            self.assertFalse(list(root.glob(".pagewise-export-*")))
            self.assertEqual(sentinel.read_bytes(), b"keep")

    def test_combined_cli_markdown_links_status_and_payload_rules(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf = root / "source.pdf"
            pdf.write_bytes(synthetic_pdf((NOTICE, True), ("", True), raster=(2, 2, JPEG), jpeg=True))
            result = cli("extract", pdf, "--format", "markdown")
            self.assertEqual(result.returncode, 3)
            self.assertIn("# Page 2\n\n_Page held:", result.stdout)
            self.assertNotIn("![", result.stdout)
            export_dir = root / "out"
            result = cli("extract", pdf, "--image-kind", "embedded", "--format", "json",
                         "--export-dir", export_dir, "--export-markdown", "--export-pages", "--export-images")
            self.assertEqual(result.returncode, 3, result.stderr)
            envelope = json.loads(result.stdout)
            filename = envelope["images"]["artifacts"][0]["file"]
            self.assertEqual((export_dir / filename).read_bytes(), JPEG)
            self.assertIn(f"]({filename})", (export_dir / "document.md").read_text(encoding="utf-8"))
            self.assertEqual(envelope["page_refs"][1]["start"], envelope["page_refs"][1]["end"])
            self.assertNotIn("data_base64", envelope["images"]["artifacts"][0])


@unittest.skipUnless(OCR_CACHE, "requires explicitly prepared models")
class CombinedImageOCRTests(unittest.TestCase):
    def test_live_ocr_reuses_one_render_and_prepared_crop(self):
        import socket

        from pypdfium2 import PdfDocument
        from rapidocr.utils.download_file import DownloadFile

        with french_fixture() as image:
            source = synthetic_pdf(("", True), raster=(*image.size, image.tobytes()))
        options = ExtractOptions(
            ocr="always", language="fr", model_cache=OCR_CACHE, render_dpi=144,
            preprocessing=PreprocessOptions(),
            image_options=ImageOptions(("rendered", "cropped"), render_dpi=144, prepared_regions=True),
        )
        with (patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")),
              patch.object(DownloadFile, "run", side_effect=AssertionError("unexpected download")),
              patch("pypdfium2.PdfDocument", wraps=PdfDocument) as opened,
              patch.object(pdfium, "render_raster", wraps=pdfium.render_raster) as rendered,
              patch.object(rapidocr, "_new_engine", wraps=rapidocr._new_engine) as new_engine):
            rapidocr._SESSIONS.clear()
            result = extract(source, options=options)
        self.assertEqual((opened.call_count, rendered.call_count, new_engine.call_count), (1, 1, 1))
        self.assertEqual((result.status, result.images.status), ("ok", "ok"))
        self.assertIn("Référence", result.text)
        page, crop = result.images.artifacts
        self.assertEqual(page.data, crop.data)
        self.assertEqual(crop.geometry.bbox, result.preprocessing["regions"][0]["bbox"])
