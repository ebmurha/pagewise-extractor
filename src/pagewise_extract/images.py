"""Bounded PDF image extraction and image result serialization."""

from __future__ import annotations

import base64
import hashlib
import io
import re
import time
from contextlib import closing
from dataclasses import asdict
from struct import unpack

from .config import MAX_IMAGE_INLINE_BYTES, ExtractOptions, ImageOptions, boxes_overlap
from .exceptions import ConfigurationError, DependencyMissingError, InvalidInputError, ProviderError
from .models import Diagnostic, ImageArtifact, ImageResult, RegionGeometry
from .preprocessing import region_transform
from .providers.base import PDF_MIME_TYPE

_KINDS = {
    "embedded_original": "embedded", "embedded_decoded": "embedded",
    "rendered_page": "rendered", "cropped_region": "cropped",
}
_APPEARANCE = ("placement_unavailable", "mask_and_page_appearance_unverified")
_IMAGE_ID = re.compile(r"p[0-9]{4}-[erc][0-9]{5}")
_SOF_MARKERS = frozenset((0xC0, 0xC1, 0xC2))
_IMAGE_CODES = {
    "image_object_limit": "The PDF image inspection limit was reached.",
    "image_depth_limit": "A nested form was beyond the image inspection depth.",
    "image_timeout": "The image collection time budget was reached.",
    "image_pixel_limit": "An image exceeded the pixel limit.",
    "image_byte_limit": "An image exceeded the encoded byte budget.",
    "image_artifact_limit": "The image artifact count limit was reached.",
    "image_unsupported": "An embedded image could not be returned in a supported encoding.",
    "image_read_failed": "PDFium could not read a selected image or page.",
    "image_render_failed": "PDFium could not render a selected image or page.",
}


def require_pillow(options: ImageOptions) -> None:
    if options.decode_embedded or set(options.kinds) & {"rendered", "cropped"}:
        try:
            from PIL import Image  # noqa: F401
        except (ImportError, OSError):
            raise DependencyMissingError("Install pagewise-extract[images] for PNG image output.") from None


def extract_images(source, *, options: ImageOptions | None = None) -> ImageResult:
    """Collect encoded images from a PDF without text extraction or OCR."""
    from .document import _read_source, _source_type, compute_sha256
    from .providers.pdfium import _PDFIUM_LOCK, check_pdfium, open_pdf, render_raster

    options = ImageOptions() if options is None else options
    if not isinstance(options, ImageOptions):
        raise ConfigurationError("options must be ImageOptions.")
    if options.prepared_regions:
        raise ConfigurationError("Use manual boxes or combined extraction for prepared crops.")
    source_limits = ExtractOptions()
    content = _read_source(source, source_limits.max_input_bytes)
    if _source_type(source, content, None) != PDF_MIME_TYPE:
        raise InvalidInputError("Image collection requires a PDF source.")
    if not check_pdfium().available:
        raise DependencyMissingError("Install pypdfium2 to extract PDF images.")
    require_pillow(options)
    from pypdfium2 import PdfiumError, raw

    source_sha256 = compute_sha256(content)
    with _PDFIUM_LOCK, closing(open_pdf(content, source_limits.max_pdf_pages)) as document:
        total = len(document)
        collector = ImageCollector(options, source_sha256, total)
        for number in collector.selected:
            if not collector.ready():
                break
            try:
                with closing(document[number - 1]) as page:
                    collector.embedded(page, number, raw)
                    collector.raster(number, lambda: render_raster(
                        page, options.render_dpi, options.max_image_pixels,
                    ))
            except PdfiumError:
                collector.issue("image_read_failed", error=True)
    return validate_images(collector.result(), options, source_sha256, total)


class _ImageByteLimit(Exception):
    pass


class _BoundedOutput(io.BytesIO):
    def __init__(self, limit: int):
        super().__init__()
        self.limit = limit

    def write(self, data):
        if self.tell() + len(data) > self.limit:
            raise _ImageByteLimit
        return super().write(data)


def _jpeg_size(data: bytes):
    """Return dimensions of a self-contained baseline/extended/progressive JPEG."""
    if not data.startswith(b"\xff\xd8") or not data.endswith(b"\xff\xd9"):
        return None
    pos, size = 2, None
    for _ in range(4096):
        if pos + 4 >= len(data) or data[pos] != 0xFF:
            return None
        while pos < len(data) and data[pos] == 0xFF:
            pos += 1
        if pos + 3 >= len(data):
            return None
        marker = data[pos]
        length = int.from_bytes(data[pos + 1:pos + 3], "big")
        if length < 2 or pos + 1 + length >= len(data):
            return None
        if marker in _SOF_MARKERS and length >= 11:
            height, width = unpack(">HH", data[pos + 4:pos + 8])
            size = (width, height) if width and height else None
        if marker == 0xDA:
            return size
        pos += length + 1
    return None


def _png_size(data: bytes):
    if (len(data) >= 45 and data.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            and data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82")):
        return unpack(">II", data[16:24])
    return None


def _image_geometry(number, index, size, box, dpi) -> RegionGeometry:
    l, t, r, b = box
    return RegionGeometry(index, size, box, (r - l, b - t), region_transform(box, 0),
                          "pdf_page_raster_pixels", number, dpi)


class ImageCollector:
    def __init__(self, options: ImageOptions, source_sha256: str, total: int, preprocessing=None):
        self.options = options
        self.source = source_sha256
        if not options.pages and total > 1000:
            raise InvalidInputError("Select physical pages to collect images from PDFs over 1,000 pages.")
        self.selected = options.pages or tuple(range(1, total + 1))
        self.preprocessing = preprocessing
        if any(page > total for page in (*options.pages, *options.crops)):
            raise InvalidInputError("An image selection exceeds the number of physical PDF pages.")
        self.deadline = time.monotonic() + options.timeout
        self.pages = []
        self.raster_pages = set()
        self.artifacts = []
        self.warnings = {}
        self.errors = {}
        self.visits = 0
        self.encoded_bytes = 0

    def issue(self, code, *, error=False):
        target = self.errors if error else self.warnings
        target[code] = Diagnostic(code, _IMAGE_CODES[code])

    def ready(self):
        if time.monotonic() >= self.deadline:
            self.issue("image_timeout")
            return False
        return True

    def _budget(self):
        if len(self.artifacts) >= self.options.max_artifacts:
            self.issue("image_artifact_limit")
            return 0
        remaining = min(self.options.max_artifact_bytes, self.options.max_total_bytes - self.encoded_bytes)
        if not remaining:
            self.issue("image_byte_limit")
        return remaining

    def _add(self, number, key, kind, mime, size, data, geometry=None, limitations=()):
        if self.ready():
            self.artifacts.append(ImageArtifact(
                f"p{number:04d}-{key}", kind, self.source, number, mime, *size,
                hashlib.sha256(data).hexdigest(), data, geometry, limitations,
            ))
            self.encoded_bytes += len(data)

    def _png(self, number, key, kind, image, *, geometry=None, limitations=()):
        limit = self._budget()
        if not limit or not self.ready():
            return
        if not 0 < image.width * image.height <= self.options.max_image_pixels:
            self.issue("image_pixel_limit")
            return
        try:
            with _BoundedOutput(limit) as buffer:
                image.save(buffer, format="PNG")
                data = buffer.getvalue()
        except _ImageByteLimit:
            self.issue("image_byte_limit")
        except (OSError, ValueError):
            self.issue("image_render_failed", error=True)
        else:
            self._add(number, key, kind, "image/png", image.size, data, geometry, limitations)

    def embedded(self, page, number, raw):
        """Visit an opened page, bounding even non-image and repeated objects."""
        if number not in self.selected or not self.ready():
            return
        self.pages.append(number)
        if "embedded" not in self.options.kinds:
            return
        from pypdfium2 import PdfiumError

        occurrence = 0
        try:
            for obj in page.get_objects(max_depth=self.options.max_depth):
                if self.visits >= self.options.max_objects:
                    self.issue("image_object_limit")
                    break
                if not self.ready():
                    break
                self.visits += 1
                if obj.type == raw.FPDF_PAGEOBJ_FORM and obj.level + 1 == self.options.max_depth:
                    if raw.FPDFFormObj_CountObjects(obj) != 0:
                        self.issue("image_depth_limit")
                if obj.type != raw.FPDF_PAGEOBJ_IMAGE:
                    continue
                occurrence += 1
                try:
                    self._embedded_image(obj, number, f"e{occurrence:05d}", raw)
                except (PdfiumError, ValueError, OverflowError):
                    self.issue("image_read_failed", error=True)
        except PdfiumError:
            self.issue("image_read_failed", error=True)

    def _embedded_image(self, obj, number, key, raw):
        limit = self._budget()
        if not limit:
            return
        size = obj.get_px_size()
        if not 0 < size[0] * size[1] <= self.options.max_image_pixels:
            self.issue("image_pixel_limit")
            return
        count = raw.FPDFImageObj_GetImageFilterCount(obj)
        if not 0 <= count <= 8 or any(
            not 1 < raw.FPDFImageObj_GetImageFilter(obj, index, None, 0) <= 64 for index in range(count)
        ):
            self.issue("image_unsupported")
            return
        filters = obj.get_filters()
        nbytes = raw.FPDFImageObj_GetImageDataRaw(obj, None, 0)
        if nbytes <= 0:
            self.issue("image_unsupported")
        elif nbytes > self.options.max_artifact_bytes or (filters == ["DCTDecode"] and nbytes > limit):
            self.issue("image_byte_limit")
        elif filters == ["DCTDecode"]:
            data = bytes(obj.get_data())
            if len(data) != nbytes or _jpeg_size(data) != size:
                self.issue("image_unsupported")
            else:
                self._add(number, key, "embedded_original", "image/jpeg", size, data, limitations=_APPEARANCE)
        elif self.options.decode_embedded and set(filters) <= {"FlateDecode", "ASCIIHexDecode",
                "ASCII85Decode", "RunLengthDecode", "DCTDecode", "LZWDecode", "CCITTFaxDecode"}:
            with closing(obj.get_bitmap(render=False)) as bitmap, bitmap.to_pil() as image:
                if image.size != size:
                    self.issue("image_unsupported")
                else:
                    self._png(number, key, "embedded_decoded", image, limitations=_APPEARANCE)
        else:
            self.issue("image_unsupported")

    def raster(self, number, render, *, image=None, prepared=None):
        from pypdfium2 import PdfiumError
        from .providers.pdfium import _RenderLimitError

        if number not in self.selected or not self.ready():
            return
        self.raster_pages.add(number)
        crops = self.options.crops.get(number, ())
        if not (crops or self.options.prepared_regions or "rendered" in self.options.kinds):
            return
        if not self._budget():
            return
        try:
            if image is not None:
                self._raster_artifacts(number, image, crops, prepared)
            else:
                with render() as raster:
                    self._raster_artifacts(number, raster, crops, prepared)
        except _RenderLimitError:
            self.issue("image_pixel_limit")
        except (PdfiumError, ValueError, OSError, OverflowError):
            self.issue("image_render_failed", error=True)

    def _raster_artifacts(self, number, image, crops, prepared):
        dpi, size = self.options.render_dpi, image.size
        if any(box[2] > size[0] or box[3] > size[1] for box in crops):
            raise InvalidInputError("An image crop box is outside its physical page raster.")
        if size[0] * size[1] > self.options.max_image_pixels:
            self.issue("image_pixel_limit")
            return
        if "rendered" in self.options.kinds:
            geom = _image_geometry(number, 1, size, (0, 0, *size), dpi)
            self._png(number, "r00001", "rendered_page", image, geometry=geom)
        if self.options.prepared_regions:
            if prepared is not None:
                self._prepared_crops(number, prepared)
            elif size[0] * size[1] > self.preprocessing.max_image_pixels:
                self.issue("image_pixel_limit")
            else:
                from .preprocessing import _prepare

                with _prepare(image, self.preprocessing, page_number=number, dpi=dpi) as prepared:
                    self._prepared_crops(number, prepared)
        for index, box in enumerate(crops, 1):
            if not self.ready() or not self._budget():
                break
            with image.crop(box) as crop:
                geom = _image_geometry(number, index, size, box, dpi)
                self._png(number, f"c{index:05d}", "cropped_region", crop, geometry=geom)

    def _prepared_crops(self, number, prepared):
        for region in prepared.regions:
            geometry = region.geometry
            self._png(number, f"c{geometry.logical_index:05d}", "cropped_region", region.image, geometry=geometry)

    def result(self):
        available = {_KINDS[artifact.kind] for artifact in self.artifacts}
        status = "partial_failure" if self.warnings or self.errors else "ok"
        return ImageResult(
            self.source, PDF_MIME_TYPE, status, self.options.kinds,
            tuple(kind for kind in self.options.kinds if kind in available),
            tuple(self.pages), tuple(self.artifacts), tuple(self.warnings.values()), tuple(self.errors.values()),
            self.options.max_inline_bytes,
        )


def image_filename(artifact: ImageArtifact) -> str:
    if not isinstance(artifact.mime_type, str):
        raise ProviderError("Invalid image artifact format.")
    suffix = {"image/jpeg": "jpg", "image/png": "png"}.get(artifact.mime_type)
    if not suffix or not isinstance(artifact.id, str) or not _IMAGE_ID.fullmatch(artifact.id):
        raise ProviderError("Invalid image artifact name.")
    return f"{artifact.id}.{suffix}"


def serialize_images(result: ImageResult, *, inline: bool, files) -> dict:
    if type(inline) is not bool or (inline and files):
        raise ConfigurationError("Choose inline images or exported image references.")
    if inline:
        if not 0 <= result.max_inline_bytes <= MAX_IMAGE_INLINE_BYTES:
            raise ConfigurationError("Invalid inline image byte limit.")
        if sum(artifact.byte_length for artifact in result.artifacts) > result.max_inline_bytes:
            raise ConfigurationError("Image payloads exceed the inline byte limit.")
    artifacts = []
    for artifact in result.artifacts:
        data = artifact.to_dict()
        if inline:
            data["data_base64"] = base64.b64encode(artifact.data).decode("ascii")
        elif files and artifact.id in files:
            if files[artifact.id] != image_filename(artifact):
                raise ConfigurationError("Invalid relative image export reference.")
            data["file"] = files[artifact.id]
        artifacts.append(data)
    return {
        "schema_version": result.schema_version, "source_sha256": result.source_sha256,
        "source_type": result.source_type, "status": result.status, "requested_kinds": list(result.requested_kinds),
        "used_kinds": list(result.used_kinds), "visited_pages": list(result.visited_pages), "artifacts": artifacts,
        "warnings": [asdict(item) for item in result.warnings], "errors": [asdict(item) for item in result.errors],
    }


def validate_images(
    result, options: ImageOptions, source_sha256: str, total: int, *, preprocessing=None, regions=(),
) -> ImageResult:
    if (not isinstance(result, ImageResult) or result.source_sha256 != source_sha256
            or result.source_type != PDF_MIME_TYPE or result.requested_kinds != options.kinds
            or result.max_inline_bytes != options.max_inline_bytes
            or not isinstance(result.artifacts, tuple) or len(result.artifacts) > options.max_artifacts
            or not isinstance(result.visited_pages, tuple) or len(result.visited_pages) > total
            or any(type(p) is not int or not 1 <= p <= total or (options.pages and p not in options.pages)
                   for p in result.visited_pages)
            or tuple(sorted(set(result.visited_pages))) != result.visited_pages):
        raise ProviderError("Invalid PDF image collection evidence.")
    for diagnostics in (result.warnings, result.errors):
        if (not isinstance(diagnostics, tuple) or len(diagnostics) > len(_IMAGE_CODES)
                or any(not isinstance(item, Diagnostic) or not isinstance(item.code, str)
                       or item.code not in _IMAGE_CODES or item.message != _IMAGE_CODES[item.code]
                       for item in diagnostics)):
            raise ProviderError("Invalid image diagnostic evidence.")
    expected_pages = options.pages or tuple(range(1, total + 1))
    expected_status = "partial_failure" if result.warnings or result.errors else "ok"
    if result.status != expected_status or (result.status == "ok" and result.visited_pages != expected_pages):
        raise ProviderError("Invalid image collection completion status.")

    previous = (0, 0, 0)
    groups = {}
    prepared_crops = {}
    ocr_geometry = {(region.geometry.page_number, region.geometry.logical_index): region.geometry
                    for region in regions} if options.prepared_regions else {}
    if options.prepared_regions and preprocessing is None:
        raise ProviderError("Prepared image geometry requires preprocessing settings.")
    visited = set(result.visited_pages)
    encoded_bytes = 0
    used = set()
    for artifact in result.artifacts:
        if not isinstance(artifact, ImageArtifact) or not isinstance(artifact.kind, str):
            raise ProviderError("Invalid image artifact.")
        kind = _KINDS.get(artifact.kind)
        if (kind not in options.kinds or artifact.source_sha256 != source_sha256
                or type(artifact.page_number) is not int or artifact.page_number not in visited
                or type(artifact.width) is not int or type(artifact.height) is not int
                or min(artifact.width, artifact.height) <= 0
                or artifact.width * artifact.height > options.max_image_pixels
                or type(artifact.data) is not bytes or not 0 < artifact.byte_length <= options.max_artifact_bytes):
            raise ProviderError("Invalid image artifact bounds or source.")
        image_filename(artifact)
        prefix = kind[0]
        index = int(artifact.id[7:])
        order = (artifact.page_number, ("e", "r", "c").index(prefix), index)
        if (index < 1 or order <= previous or not artifact.id.startswith(f"p{artifact.page_number:04d}-{prefix}")
                or artifact.payload_sha256 != hashlib.sha256(artifact.data).hexdigest()):
            raise ProviderError("Invalid image occurrence identity.")
        previous = order
        groups.setdefault((artifact.page_number, kind), []).append(index)
        encoded_bytes += artifact.byte_length
        used.add(kind)
        original = artifact.kind == "embedded_original"
        size = _jpeg_size(artifact.data) if original else _png_size(artifact.data)
        if (size != (artifact.width, artifact.height)
                or artifact.mime_type != ("image/jpeg" if original else "image/png")):
            raise ProviderError("Invalid image payload format or dimensions.")
        if kind == "embedded":
            if (artifact.geometry is not None or artifact.limitations != _APPEARANCE
                    or not original and not options.decode_embedded):
                raise ProviderError("Embedded page placement is unavailable.")
        else:
            _validate_raster_geometry(artifact, options, index, size, preprocessing)
            if kind == "cropped" and options.prepared_regions:
                expected = ocr_geometry.get((artifact.page_number, index))
                if expected is not None and expected != artifact.geometry:
                    raise ProviderError("The image crop differs from the prepared OCR region.")
                prepared_crops.setdefault(artifact.page_number, []).append(artifact.geometry)
    if (encoded_bytes > options.max_total_bytes
            or result.used_kinds != tuple(kind for kind in options.kinds if kind in used)):
        raise ProviderError("Invalid image byte budget or capability evidence.")
    if result.status == "ok":
        for page in expected_pages:
            rendered = groups.get((page, "rendered"), [])
            cropped = groups.get((page, "cropped"), [])
            expected_crops = len(cropped) if options.prepared_regions else len(options.crops.get(page, ()))
            if (("rendered" in options.kinds and rendered != [1])
                    or (options.prepared_regions and not 1 <= expected_crops <= preprocessing.max_regions)
                    or cropped != list(range(1, expected_crops + 1))):
                raise ProviderError("Image collection omitted requested renders or crops.")
            if options.prepared_regions:
                _validate_prepared_partition(prepared_crops[page], preprocessing)
    return result


def _validate_prepared_partition(regions, preprocessing):
    source = regions[0].source_size
    boxes = []
    for geom in regions:
        if geom.source_size != source or any(boxes_overlap(geom.bbox, box) for box in boxes):
            raise ProviderError("Invalid prepared crop partition.")
        boxes.append(geom.bbox)
    area = sum((r - l) * (b - t) for l, t, r, b in boxes)
    if (preprocessing.split == "manual" and tuple(boxes) != preprocessing.boxes
            or preprocessing.split == "none" and boxes != [(0, 0, *source)]
            or preprocessing.split == "auto" and area != source[0] * source[1]):
        raise ProviderError("Prepared crops do not match the selected split.")


def _validate_raster_geometry(artifact, options, index, size, preprocessing):
    geom = artifact.geometry
    if (not isinstance(geom, RegionGeometry) or geom.coordinate_space != "pdf_page_raster_pixels"
            or type(geom.page_number) is not int or geom.page_number != artifact.page_number
            or type(geom.render_dpi) is not int or geom.render_dpi != options.render_dpi
            or type(geom.logical_index) is not int or geom.logical_index != index
            or geom.prepared_size != size or artifact.limitations
            or not isinstance(geom.source_size, tuple) or len(geom.source_size) != 2
            or any(type(v) is not int or v < 1 for v in geom.source_size)
            or geom.source_size[0] * geom.source_size[1] > options.max_image_pixels
            or not isinstance(geom.bbox, tuple) or len(geom.bbox) != 4
            or any(type(v) is not int for v in geom.bbox)
            or not isinstance(geom.transform, tuple) or any(type(v) is not int for v in geom.transform)):
        raise ProviderError("Invalid raster image geometry.")
    l, t, r, b = geom.bbox
    width, height = geom.source_size
    confidence = geom.split_confidence
    if (not (0 <= l < r <= width and 0 <= t < b <= height)
            or (confidence is not None and (type(confidence) not in (float, int) or not 0 <= confidence <= 1))):
        raise ProviderError("Invalid raster image bounds or confidence.")
    rotation = 0
    if artifact.kind == "rendered_page":
        if index != 1 or geom.bbox != (0, 0, width, height):
            raise ProviderError("Invalid full-page image bounds.")
    elif options.prepared_regions:
        rotation = preprocessing.rotation_degrees
        if index > preprocessing.max_regions or width * height > preprocessing.max_image_pixels:
            raise ProviderError("The region exceeds the preparation limits.")
    else:
        boxes = options.crops.get(artifact.page_number, ())
        if index > len(boxes) or geom.bbox != boxes[index - 1]:
            raise ProviderError("The image crop does not match the requested box.")
    expected_size = (b - t, r - l) if rotation in (90, 270) else (r - l, b - t)
    if geom.transform != region_transform(geom.bbox, rotation) or size != expected_size:
        raise ProviderError("Invalid raster image transform.")
