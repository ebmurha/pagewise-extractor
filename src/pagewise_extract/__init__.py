"""Document extraction and provider interfaces."""

from .config import ExtractOptions
from .document import extract, normalize_result
from .exceptions import (
    ConfigurationError,
    DependencyMissingError,
    ExtractionError,
    InvalidInputError,
    ProviderError,
    UnsupportedCapabilityError,
)
from .models import Diagnostic, DocumentResult, PageReference, ProviderResult
from .providers.base import Provider, ProviderRequest
from .providers.command import CommandProvider
from .quality import assess_embedded_text

__version__ = "1.0.0.dev0"

__all__ = [
    "extract", "normalize_result", "assess_embedded_text", "ExtractOptions", "DocumentResult",
    "PageReference", "Diagnostic", "Provider", "ProviderRequest", "ProviderResult", "CommandProvider",
    "ExtractionError", "InvalidInputError", "ConfigurationError", "DependencyMissingError",
    "UnsupportedCapabilityError", "ProviderError",
]
