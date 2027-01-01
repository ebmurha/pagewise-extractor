"""Document extraction and provider interfaces."""

__version__ = "1.0.0.dev18"
EXTRACTOR_VERSION = __version__

from .config import ExtractOptions, ExtractionConfig, ImageOptions, PreprocessOptions
from .document import extract, normalize_result
from .exceptions import (
    ConcurrencyError,
    ConfigurationError,
    DependencyMissingError,
    ExtractionError,
    ExportError,
    InvalidInputError,
    PageExtractionError,
    ProgressError,
    ProviderError,
    UnsupportedCapabilityError,
)
from .export import export_result
from .images import extract_images
from .markdown import to_markdown, to_page_markdown
from .models import (
    Diagnostic, DocumentResult, EnvironmentReport, ExtractionResult, ImageArtifact, ImageResult, LayoutArtifact,
    PageExtractionResult, PageReference, ProviderAttempt, ProviderResult, RegionGeometry,
)
from .preprocessing import PreparedImage, PreparedRegion, preprocess_image, preprocess_pdf_page
from .providers.base import Provider, ProviderRequest
from .providers.command import CommandProvider
from .quality import assess_embedded_text


def __getattr__(name):
    if name == "process_pdf":
        from .api import process_pdf

        return process_pdf
    if name == "validate_environment":
        from .environment import validate_environment

        return validate_environment
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

__all__ = [
    "extract", "normalize_result", "assess_embedded_text", "ExtractOptions", "DocumentResult",
    "PageReference", "Diagnostic", "Provider", "ProviderRequest", "ProviderResult", "CommandProvider",
    "ExtractionError", "InvalidInputError", "ConfigurationError", "DependencyMissingError",
    "UnsupportedCapabilityError", "ProviderError",
    "PreprocessOptions", "PreparedImage", "PreparedRegion", "RegionGeometry",
    "preprocess_image", "preprocess_pdf_page",
    "extract_images", "ImageOptions", "ImageArtifact", "ImageResult",
    "to_markdown", "to_page_markdown", "export_result", "ExportError",
    "process_pdf", "validate_environment", "ExtractionConfig", "ExtractionResult", "PageExtractionResult",
    "ProviderAttempt", "LayoutArtifact", "EnvironmentReport", "PageExtractionError", "ProgressError",
    "ConcurrencyError", "EXTRACTOR_VERSION",
]
