"""Document extraction and provider interfaces."""

from .config import ExtractOptions, PreprocessOptions
from .document import extract, normalize_result
from .exceptions import (
    ConfigurationError,
    DependencyMissingError,
    ExtractionError,
    InvalidInputError,
    ProviderError,
    UnsupportedCapabilityError,
)
from .models import Diagnostic, DocumentResult, PageReference, ProviderResult, RegionGeometry
from .preprocessing import PreparedImage, PreparedRegion, preprocess_image, preprocess_pdf_page
from .providers.base import Provider, ProviderRequest
from .providers.command import CommandProvider
from .quality import assess_embedded_text

__version__ = "1.0.0.dev3"

__all__ = [
    "extract", "normalize_result", "assess_embedded_text", "ExtractOptions", "DocumentResult",
    "PageReference", "Diagnostic", "Provider", "ProviderRequest", "ProviderResult", "CommandProvider",
    "ExtractionError", "InvalidInputError", "ConfigurationError", "DependencyMissingError",
    "UnsupportedCapabilityError", "ProviderError",
    "PreprocessOptions", "PreparedImage", "PreparedRegion", "RegionGeometry",
    "preprocess_image", "preprocess_pdf_page",
]
