"""In-memory raster preparation and the legacy Marker PDF adapter."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .config import PreprocessOptions, _require_extra_python
from .exceptions import ConfigurationError, DependencyMissingError, InvalidInputError, ProviderError
from .models import LayoutArtifact, RegionGeometry
from .providers.base import PDF_MIME_TYPE
from .region_detection import detect_regions

if TYPE_CHECKING:
    from PIL.Image import Image


@dataclass(frozen=True, slots=True)
class PreparedRegion:
    image: Image
    geometry: RegionGeometry


@dataclass(frozen=True, slots=True)
class PreparedImage:
    """Own the prepared images. Close them individually or close this result."""

    regions: tuple[PreparedRegion, ...]
    applied: bool

    def __enter__(self) -> PreparedImage:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def close(self) -> None:
        for region in self.regions:
            region.image.close()


def require_preprocessing() -> None:
    _require_extra_python("preprocessing")
    try:
        import numpy  # noqa: F401
        from PIL import Image  # noqa: F401
    except (ImportError, OSError) as exc:
        raise DependencyMissingError("Install pagewise-extract[preprocessing] for raster preparation.") from exc


def _options(options: PreprocessOptions | None) -> PreprocessOptions:
    if options is None:
        return PreprocessOptions()
    if not isinstance(options, PreprocessOptions):
        raise ConfigurationError("Expected PreprocessOptions.")
    return options


def preprocess_image(image: Image, *, options: PreprocessOptions | None = None) -> PreparedImage:
    """Make ordered, caller-owned copies of regions of a Pillow image."""
    return _prepare(image, _options(options))


def preprocess_pdf_page(
    source, page_number: int, *, options: PreprocessOptions | None = None, render_dpi: int = 200
) -> PreparedImage:
    """Render one physical PDF page and prepare its regions in page-raster pixels."""
    return _prepare_pdf_page(source, page_number, _options(options), render_dpi)[0]


def _prepare_pdf_page(source, page_number, settings, render_dpi, *, legacy=False):
    from contextlib import closing

    from .config import ExtractOptions
    from .document import _read_source, _source_type
    from .providers.pdfium import _PDFIUM_LOCK, check_pdfium, open_pdf, render_raster

    if type(page_number) is not int or page_number < 1:
        raise InvalidInputError("page_number must be a 1-based physical page number.")
    if type(render_dpi) is not int or not 72 <= render_dpi <= 600:
        raise ConfigurationError("render_dpi must be an integer from 72 to 600.")
    require_preprocessing()
    if not check_pdfium().available:
        raise DependencyMissingError("Install pypdfium2 to render the selected PDF page.")
    import pypdfium2 as pdfium

    limits = ExtractOptions()
    content = _read_source(source, limits.max_input_bytes)
    if _source_type(source, content, None) != PDF_MIME_TYPE:
        raise InvalidInputError("The page source must be a PDF.")
    try:
        with _PDFIUM_LOCK, closing(open_pdf(content, limits.max_pdf_pages)) as document:
            if page_number > len(document):
                raise InvalidInputError("page_number exceeds the number of physical PDF pages.")
            with closing(document[page_number - 1]) as page:
                with render_raster(page, render_dpi, settings.max_image_pixels) as raster:
                    size = page.get_size()
                    rotation = page.get_rotation()
                    result = _prepare(raster, settings, page_number=page_number, dpi=render_dpi, legacy=legacy)
                    return result, size, rotation
    except (pdfium.PdfiumError, ValueError, OverflowError) as exc:
        raise ProviderError("PDFium could not prepare the selected physical page.") from exc


def _ink_mask(image):
    import numpy as np
    from PIL import Image

    if "A" in image.getbands() or "transparency" in image.info:
        with image.convert("RGBA") as layer, Image.new("RGBA", image.size, "white") as background:
            background.alpha_composite(layer)
            with background.convert("L") as gray:
                return np.asarray(gray) < 200
    with image.convert("L") as gray:
        return np.asarray(gray) < 200


def region_transform(box, rotation: int):
    """Affine coefficients for prepared pixel edges to source pixel edges."""
    l, t, r, b = box
    return {
        0: (1, 0, l, 0, 1, t),
        90: (0, -1, r, 1, 0, t),
        180: (-1, 0, r, 0, -1, b),
        270: (0, 1, l, -1, 0, b),
    }[rotation]


def _prepare(image, options, *, page_number=None, dpi=None, legacy=False) -> PreparedImage:
    require_preprocessing()
    from PIL import Image

    if not isinstance(image, Image.Image):
        raise InvalidInputError("Preprocessing requires a caller-owned Pillow image.")
    width, height = image.size
    if min(width, height) <= 0 or width * height > options.max_image_pixels:
        raise InvalidInputError("The source raster is empty or exceeds the preprocessing pixel limit.")
    full = (0, 0, width, height)
    confidence = None
    if options.split == "auto":
        boxes, confidence = detect_regions(_ink_mask(image), options.max_regions, legacy=legacy)
    elif options.split == "manual":
        boxes = options.boxes
        if any(right > width or bottom > height for _, _, right, bottom in boxes):
            raise InvalidInputError("A manual box is outside the source raster.")
    else:
        boxes = (full,)

    rotations = {90: Image.Transpose.ROTATE_90, 180: Image.Transpose.ROTATE_180, 270: Image.Transpose.ROTATE_270}
    rotation = options.rotation_degrees
    regions = []
    try:
        for index, box in enumerate(boxes, 1):
            crop = image.crop(box)
            if rotation:
                with crop:
                    prepared = crop.transpose(rotations[rotation])
            else:
                prepared = crop
            regions.append(PreparedRegion(prepared, RegionGeometry(
                index, (width, height), box, prepared.size, region_transform(box, rotation),
                "pdf_page_raster_pixels" if page_number is not None else "image_raster_pixels",
                page_number, dpi, confidence,
            )))
    except BaseException:
        for region in regions:
            region.image.close()
        raise
    return PreparedImage(tuple(regions), bool(rotation or tuple(boxes) != (full,)))


@dataclass(slots=True)
class PreparedOCRPage:
    pdf_path: Path
    artifacts: list[LayoutArtifact]
    logical_pages: int
    split_ratio: float | None = None
    split_confidence: float = 0.0


def prepare_page_for_ocr(
    source_pdf: Path | bytes, page_number: int, output_pdf: Path, *, dpi: int, detect_two_up: bool
) -> PreparedOCRPage:
    """Adapt the shared raster preparation to Marker's temporary-PDF interface."""
    from contextlib import closing

    options = PreprocessOptions(split="auto" if detect_two_up else "none", max_regions=2)
    result, (page_width, page_height), rotation = _prepare_pdf_page(
        source_pdf, page_number, options, dpi, legacy=True,
    )
    import pypdfium2 as pdfium

    from .providers.pdfium import _PDFIUM_LOCK

    artifacts = []
    with result, _PDFIUM_LOCK, closing(pdfium.PdfDocument.new()) as output:
        count = len(result.regions)
        for region in result.regions:
            with region.image.convert("RGB") as rgb, closing(pdfium.PdfBitmap.from_pil(rgb)) as bitmap:
                width, height = (edge * 72 / dpi for edge in rgb.size)
                with closing(output.new_page(width, height)) as target:
                    image = pdfium.PdfImage.new(output)
                    try:
                        image.set_bitmap(bitmap)
                        image.set_matrix(pdfium.PdfMatrix().scale(width, height))
                        target.insert_obj(image)
                    except BaseException:
                        image.close()
                        raise
                    target.gen_content()
            geometry = region.geometry
            x0, y0, x1, y1 = geometry.bbox
            raster_width, raster_height = geometry.source_size
            metadata = {
                "source": "two_up_preprocessor" if count == 2 else "ocr_preprocessor",
                "logical_index": geometry.logical_index, "logical_pages": count,
                "render_dpi": dpi, "split_confidence": geometry.split_confidence or 0.0,
            }
            if rotation:
                bbox = geometry.bbox
                metadata.update(coordinate_space=geometry.coordinate_space, source_size=geometry.source_size,
                                transform=geometry.transform)
            else:
                bbox = (page_width * x0 / raster_width, page_height * y0 / raster_height,
                        page_width * x1 / raster_width, page_height * y1 / raster_height)
                metadata["coordinate_space"] = "pdf_points"
            artifacts.append(LayoutArtifact("logical_page", page_number, bbox, metadata=metadata))
        with output_pdf.open("xb") as stream:
            bounded = _PreparedPDFWriter(stream)
            output.save(bounded)
            if bounded.error is not None:
                raise ProviderError("Unable to write the prepared OCR PDF.") from bounded.error
            if bounded.overflow:
                raise ProviderError("The prepared OCR PDF exceeds its file size limit.")
    first = result.regions[0].geometry
    split_ratio = round(first.bbox[2] / first.source_size[0], 4) if count == 2 else None
    return PreparedOCRPage(output_pdf, artifacts, count, split_ratio, first.split_confidence or 0.0)


class _PreparedPDFWriter:
    # PDFium's write callback ignores the returned count. Discard excess chunks
    # and reject the result after the save completes, without raising into C.
    limit = 64 * 1024 * 1024

    def __init__(self, stream):
        self.stream = stream
        self.size = 0
        self.overflow = False
        self.error = None

    def write(self, data):
        self.size += len(data)
        if self.size > self.limit:
            self.overflow = True
        elif self.error is None:
            try:
                self.stream.write(data)
            except OSError as exc:
                self.error = exc



def detect_two_up_split(image) -> tuple[float | None, float]:
    """Compatibility interface for the two-up RGB projection detector."""
    import numpy as np

    if image.ndim != 3 or image.shape[2] < 3 or min(image.shape[:2]) < 400:
        return None, 0.0
    gray = (image[:, :, 0].astype(np.float32) * 0.299
            + image[:, :, 1].astype(np.float32) * 0.587
            + image[:, :, 2].astype(np.float32) * 0.114)
    boxes, confidence = detect_regions(gray < 200, 2, legacy=True)
    return (round(boxes[0][2] / image.shape[1], 4), confidence) if len(boxes) == 2 else (None, 0.0)
