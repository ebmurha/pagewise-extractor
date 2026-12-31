"""Document extraction and provider interfaces."""

from .config import ExtractOptions, ImageOptions, PreprocessOptions
from .document import extract, normalize_result
from .exceptions import (
    ConfigurationError,
    DependencyMissingError,
    ExtractionError,
    ExportError,
    InvalidInputError,
    ProviderError,
    UnsupportedCapabilityError,
)
from .export import export_result
from .images import extract_images
from .markdown import to_markdown, to_page_markdown
from .models import Diagnostic, DocumentResult, ImageArtifact, ImageResult, PageReference, ProviderResult, RegionGeometry
from .preprocessing import PreparedImage, PreparedRegion, preprocess_image, preprocess_pdf_page
from .providers.base import Provider, ProviderRequest
from .providers.command import CommandProvider
from .quality import assess_embedded_text

__version__ = "1.0.0.dev6"

__all__ = [
    "extract", "normalize_result", "assess_embedded_text", "ExtractOptions", "DocumentResult",
    "PageReference", "Diagnostic", "Provider", "ProviderRequest", "ProviderResult", "CommandProvider",
    "ExtractionError", "InvalidInputError", "ConfigurationError", "DependencyMissingError",
    "UnsupportedCapabilityError", "ProviderError",
    "PreprocessOptions", "PreparedImage", "PreparedRegion", "RegionGeometry",
    "preprocess_image", "preprocess_pdf_page",
    "extract_images", "ImageOptions", "ImageArtifact", "ImageResult",
    "to_markdown", "to_page_markdown", "export_result", "ExportError",
]
