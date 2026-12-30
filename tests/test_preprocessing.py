import io
import json
import os
import socket
import tempfile
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from pagewise_extract import ExtractOptions, PreprocessOptions, extract, preprocess_image, preprocess_pdf_page
from pagewise_extract.cli import _options, build_parser
from pagewise_extract.exceptions import ConfigurationError, InvalidInputError, UnsupportedCapabilityError
from pagewise_extract.models import ProviderCapability
from pagewise_extract.providers import pdfium, rapidocr
from test_document import NOTICE, synthetic_pdf
from test_ocr import OCR_CACHE


class PreprocessingProfileTests(unittest.TestCase):
    def test_cli_split_and_rotation_override_nested_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "profile.json"
            path.write_text(json.dumps({"ocr": "auto", "preprocessing": {
                "split": "manual", "boxes": [[0, 0, 10, 10]], "max_regions": 2,
            }}), encoding="utf-8")
            args = build_parser().parse_args([
                "extract", "scan.pdf", "--profile", str(path), "--split", "auto", "--rotation-degrees", "90",
            ])
            self.assertEqual(_options(args).preprocessing, PreprocessOptions("auto", rotation_degrees=90, max_regions=2))


def notice_image():
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("L", (1560, 1000), 255)
    font = ImageFont.truetype("arial.ttf" if os.name == "nt" else "DejaVuSans.ttf", size=43)
    draw = ImageDraw.Draw(image)
    for x, y, code in ((70, 190, "R-414"), (850, 239, "R-725")):
        for i, line in enumerate(("Avis reçu", f"Référence {code}", "Date de dépôt", "Décision signée")):
            draw.text((x, y + i * 110), line, font=font, fill=0)
    return image


def png(image):
    with io.BytesIO() as stream:
        image.save(stream, format="PNG")
        return stream.getvalue()


SHARED_REFERENCE = "REFERENCE ZXC-947-528"


def draw_shared_reference(image):
    from PIL import ImageDraw, ImageFont

    font = ImageFont.truetype("arial.ttf" if os.name == "nt" else "DejaVuSans.ttf", size=58)
    crossing = font.getlength("REFERENCE ZXC-9") + font.getlength("4") / 2
    ImageDraw.Draw(image).text((image.width // 2 - crossing, 20), SHARED_REFERENCE, font=font, fill=0)


@unittest.skipUnless(find_spec("PIL") and find_spec("numpy"), "requires preprocessing extra")
class PreprocessingTests(unittest.TestCase):
    def assert_partition(self, image, expected, *, max_regions=4):
        options = PreprocessOptions(split="auto", max_regions=max_regions)
        with preprocess_image(image, options=options) as result:
            boxes = [region.geometry.bbox for region in result.regions]
            self.assertEqual(len(boxes), len(expected), boxes)
            self.assertEqual([r.geometry.logical_index for r in result.regions], list(range(1, len(boxes) + 1)))
            self.assertEqual(sum((r - l) * (b - t) for l, t, r, b in boxes), image.width * image.height)
            for i, (box, target) in enumerate(zip(boxes, expected)):
                self.assertTrue(all(abs(x - y) <= 18 for x, y in zip(box, target)), boxes)
                for l, t, r, b in boxes[:i]:
                    self.assertTrue(box[2] <= l or r <= box[0] or box[3] <= t or b <= box[1], boxes)

    def test_sparse_two_up_and_bounded_strips(self):
        from PIL import Image, ImageDraw

        for count in (2, 3, 4):
            with self.subTest(count=count), Image.new("L", (count * 580, 800), 255) as image:
                draw = ImageDraw.Draw(image)
                for panel in range(count):
                    for row in range(4):
                        x, y = panel * 580 + 100, 173 + row * 95 + panel * 19
                        draw.rectangle((x, y, x + 335, y + 4), fill=0)
                self.assert_partition(image, [(p * 580, 0, (p + 1) * 580, 800) for p in range(count)])
                if count == 3:
                    with image.transpose(Image.Transpose.TRANSPOSE) as horizontal:
                        self.assert_partition(horizontal, [(0, p * 580, 800, (p + 1) * 580) for p in range(3)])
                if count == 4:
                    self.assert_partition(image, [(0, 0, 1160, 800), (1160, 0, 2320, 800)], max_regions=2)

    def test_grid_in_reading_order(self):
        from PIL import Image, ImageDraw

        with Image.new("L", (1600, 1200), 255) as image:
            draw = ImageDraw.Draw(image)
            for row in range(2):
                for col in range(2):
                    for line in range(5):
                        x, y = col * 800 + 125 + row * 185, row * 600 + 125 + col * 23 + line * 47
                        draw.rectangle((x, y, x + 300, y + 7), fill=0)
            self.assert_partition(image, [(0, 0, 800, 600), (800, 0, 1600, 600),
                                          (0, 600, 800, 1200), (800, 600, 1600, 1200)])
            draw.rectangle((740, 14, 860, 24), fill=0)
            draw.rectangle((14, 540, 24, 660), fill=0)
            self.assert_partition(image, [(0, 0, 1600, 1200)])

    def test_shared_reference_keeps_raster_intact_in_either_orientation(self):
        from PIL import Image

        with notice_image() as image:
            draw_shared_reference(image)
            self.assert_partition(image, [(0, 0, *image.size)])
            for orientation in (Image.Transpose.FLIP_TOP_BOTTOM, Image.Transpose.TRANSPOSE):
                with image.transpose(orientation) as transformed:
                    self.assert_partition(transformed, [(0, 0, *transformed.size)])

    def test_separator_rule_allows_split_until_shared_content_crosses(self):
        from PIL import Image, ImageDraw

        with Image.new("L", (1200, 800), 255) as image:
            draw = ImageDraw.Draw(image)
            for y in range(171, 587, 83):
                draw.rectangle((100, y, 594, y + 7), fill=0)
                draw.rectangle((606, y + 22, 1100, y + 29), fill=0)
            draw.line((600, 100, 600, 760), fill=0, width=3)
            self.assert_partition(image, [(0, 0, 600, 800), (600, 0, 1200, 800)])
            draw.rectangle((520, 22, 680, 29), fill=0)
            self.assert_partition(image, [(0, 0, 1200, 800)])

    def test_aligned_columns_table_rule_and_blank_are_unsplit(self):
        from PIL import Image, ImageDraw

        with Image.new("L", (1200, 800), 255) as image:
            self.assert_partition(image, [(0, 0, 1200, 800)])
            draw = ImageDraw.Draw(image)
            for y in range(130, 651, 52):
                for x in (100, 700):
                    draw.rectangle((x, y, x + 340, y + 7), fill=0)
            self.assert_partition(image, [(0, 0, 1200, 800)])
            draw.line((600, 40, 600, 760), fill=0, width=3)
            self.assert_partition(image, [(0, 0, 1200, 800)])

    def test_manual_crop_rotation_landmark_and_bounds(self):
        from PIL import Image

        settings = PreprocessOptions(split="manual", boxes=((7, 1, 11, 6), (1, 2, 5, 8)), rotation_degrees=90)
        with Image.new("RGB", (12, 10), "white") as image:
            image.putpixel((10, 2), (23, 45, 67))
            with preprocess_image(image, options=settings) as result:
                first, second = result.regions
                self.assertEqual((first.geometry.bbox, second.geometry.bbox), settings.boxes)
                self.assertEqual(first.image.size, (5, 4))
                self.assertEqual(first.image.getpixel((1, 0)), (23, 45, 67))
                a, b, c, d, e, f = first.geometry.transform
                self.assertEqual((a * 1.5 + b * 0.5 + c, d * 1.5 + e * 0.5 + f), (10.5, 2.5))
            with self.assertRaises(ValueError):
                first.image.load()
            self.assertEqual(image.getpixel((10, 2)), (23, 45, 67))
            with self.assertRaises(InvalidInputError):
                preprocess_image(image, options=PreprocessOptions(split="manual", boxes=((9, 2, 13, 5),)))
            with self.assertRaises(InvalidInputError):
                preprocess_image(image, options=PreprocessOptions(max_image_pixels=119))
        with self.assertRaises(ConfigurationError):
            PreprocessOptions(rotation_degrees=2)
        with self.assertRaises(ConfigurationError):
            PreprocessOptions(split="manual", boxes=((0, 0, 4, 4), (3, 3, 5, 5)))

    def test_independent_pdf_and_integrated_manual_scope(self):
        from pypdfium2 import PdfDocument

        stream = io.BytesIO(synthetic_pdf((NOTICE, False), ("", True)))
        stream.seek(7)
        with (patch("pypdfium2.PdfDocument", wraps=PdfDocument) as opened,
              patch.object(pdfium, "render_raster", wraps=pdfium.render_raster) as rendered):
            with preprocess_pdf_page(stream, 2, render_dpi=100) as result:
                info = result.regions[0].geometry
                self.assertEqual((info.page_number, info.render_dpi), (2, 100))
                self.assertEqual(info.bbox, (0, 0, *info.source_size))
            self.assertEqual((stream.tell(), opened.call_count, rendered.call_count), (7, 1, 1))
        settings = PreprocessOptions(split="manual", boxes=((0, 0, 4, 4),))
        options = ExtractOptions(ocr="auto", preprocessing=settings)
        with patch.object(rapidocr.RapidOCRProvider, "validate", return_value=ProviderCapability("rapidocr", True)):
            with self.assertRaises(ConfigurationError):
                extract(stream, options=options)
        with self.assertRaises(UnsupportedCapabilityError):
            ExtractOptions(preprocessing=settings).validate()
        with self.assertRaises(UnsupportedCapabilityError):
            ExtractOptions(ocr="auto", provider="example", preprocessing=settings).validate()

    def test_unresolved_region_holds_pdf_and_image(self):
        from pypdfium2 import PdfDocument

        with notice_image() as image:
            scan = synthetic_pdf((NOTICE, False), ("", True), raster=(*image.size, image.tobytes()))
            photo = png(image)
        options = ExtractOptions(ocr="auto", pagewise=True, render_dpi=144,
                                 preprocessing=PreprocessOptions(split="auto"))
        ok = rapidocr.Recognition("Avis reçu", "ok", confidence=0.9, invoked=True)
        hold = rapidocr.Recognition("", "quality_unresolved", reasons=("low_ocr_confidence",), invoked=True)
        with (patch.object(rapidocr.RapidOCRProvider, "validate", return_value=ProviderCapability("rapidocr", True)),
              patch.object(rapidocr.RapidOCRProvider, "recognize", side_effect=(ok, hold, ok, hold)) as recognize,
              patch("pypdfium2.PdfDocument", wraps=PdfDocument) as opened,
              patch.object(pdfium, "render_raster", wraps=pdfium.render_raster) as rendered):
            pdf = extract(scan, options=options)
            image_result = extract(photo, options=replace(options, pagewise=False))
            self.assertEqual((opened.call_count, rendered.call_count, recognize.call_count), (1, 1, 4))
        self.assertEqual((pdf.status, pdf.text, pdf.pages[0]["text"]), ("partial_failure", NOTICE + "\n\n", NOTICE))
        self.assertEqual(pdf.pages[1]["text"], "")
        self.assertEqual(sum(a.page_number == 2 for a in pdf.attempts), 2)
        self.assertEqual((image_result.status, image_result.text, image_result.page_refs), ("quality_unresolved", "", []))
        for result, page in ((pdf, 2), (image_result, None)):
            regions = result.to_dict()["preprocessing"]["regions"]
            self.assertEqual([r["page_number"] for r in regions], [page, page])
            self.assertEqual([r["status"] for r in regions], ["ok", "quality_unresolved"])
            self.assertEqual([(r["start"], r["end"]) for r in regions], [(None, None), (None, None)])


@unittest.skipUnless(OCR_CACHE, "requires explicitly prepared models")
class LivePreprocessingTests(unittest.TestCase):
    def test_small_preserves_shared_reference_with_auto_split(self):
        from rapidocr.utils.download_file import DownloadFile

        with notice_image() as image:
            draw_shared_reference(image)
            photo = png(image)
        options = ExtractOptions(ocr="always", language="fr", model_cache=OCR_CACHE)
        with (patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")),
              patch.object(DownloadFile, "run", side_effect=AssertionError("unexpected download"))):
            whole = extract(photo, options=options)
            auto = extract(photo, options=replace(options, preprocessing=PreprocessOptions(split="auto")))
        self.assertEqual((whole.status, auto.status), ("ok", "ok"))
        self.assertIn(SHARED_REFERENCE, whole.text)
        self.assertEqual(auto.text, whole.text)
        preparation = auto.to_dict()["preprocessing"]
        self.assertEqual(preparation["outcome"], "not_needed")
        self.assertEqual([region["bbox"] for region in preparation["regions"]], [(0, 0, 1560, 1000)])

    def test_small_reads_both_regions_in_order_offline(self):
        from rapidocr.utils.download_file import DownloadFile

        with notice_image() as image:
            photo = png(image)
            pdf = synthetic_pdf(("", True), raster=(*image.size, image.tobytes()))
        config = dict(ocr="always", language="fr", model_cache=OCR_CACHE, render_dpi=144)
        options = ExtractOptions(**config, preprocessing=PreprocessOptions(split="auto"))
        rapidocr._SESSIONS.clear()
        with (patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")),
              patch.object(DownloadFile, "run", side_effect=AssertionError("unexpected download")),
              patch.object(rapidocr, "_new_engine", wraps=rapidocr._new_engine) as new_engine):
            whole = extract(photo, options=ExtractOptions(**config))
            self.assertNotIn("preprocessing", whole.to_dict())
            for source in (photo, pdf):
                result = extract(source, options=options)
                self.assertEqual(result.status, "ok", result.to_dict())
                first, second = result.to_dict()["preprocessing"]["regions"]
                for region, code in ((first, "R-414"), (second, "R-725")):
                    span = result.text[region["start"]:region["end"]]
                    for field in ("Avis reçu", f"Référence {code}", "Date de dépôt", "Décision signée"):
                        self.assertIn(field, span)
                self.assertEqual(result.text[first["end"]:second["start"]], "\n\n")
            self.assertEqual(new_engine.call_count, 1)
