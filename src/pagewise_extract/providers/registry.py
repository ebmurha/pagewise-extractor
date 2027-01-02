"""Resolve explicitly selected providers without importing other adapters."""

from importlib.metadata import PackageNotFoundError, entry_points, version

from ..config import IDENTIFIER, MIME_TYPE, ExtractOptions
from ..exceptions import ConfigurationError, DependencyMissingError, ProviderError, UnsupportedCapabilityError
from ..models import ProviderCapability
from .base import CONTRACT_VERSION, Provider

ENTRY_POINT_GROUP = "pagewise_extract.providers"
BUILTIN_PROVIDERS = ("pdfium", "rapidocr", "docling")


def _load_pdfium():
    from .pdfium import PDFiumProvider

    return PDFiumProvider()


def _load_rapidocr():
    from .rapidocr import RapidOCRProvider

    return RapidOCRProvider()


def _installed_entries():
    sources = {}
    for entry in entry_points(group=ENTRY_POINT_GROUP):
        if entry.name in BUILTIN_PROVIDERS or entry.name in sources:
            raise ConfigurationError("Duplicate provider ID in installed entry points.")
        sources[entry.name] = entry
    return sources


def resolve_provider(options: ExtractOptions, local) -> Provider:
    installed = _installed_entries()
    local = {} if local is None else local
    for name in local:
        if not isinstance(name, str) or not IDENTIFIER.fullmatch(name):
            raise ConfigurationError("Invalid registered provider ID.")
        if name in BUILTIN_PROVIDERS or name in installed:
            raise ConfigurationError(f"Duplicate provider ID: {name}.")
    name = options.provider
    if name not in BUILTIN_PROVIDERS and name not in local and name not in installed:
        raise DependencyMissingError(
            f"Provider {name!r} is unavailable. Install its adapter or register it."
        )
    try:
        if name == "pdfium":
            provider = _load_pdfium()
        elif name == "rapidocr":
            provider = _load_rapidocr()
        elif name == "docling":
            from .docling import DoclingProvider

            provider = DoclingProvider()
        elif name in local:
            provider = local[name]
        else:
            provider = installed[name].load()()
    except ImportError:
        raise DependencyMissingError("Install the selected provider and its dependencies.") from None
    except Exception:
        raise ProviderError("The selected provider could not be initialized.") from None
    _validate_provider(provider, name)
    if not set(options.capabilities).issubset(provider.capabilities):
        raise UnsupportedCapabilityError("Select a provider that supports the requested capabilities.")
    try:
        availability = provider.validate(options)
    except (ConfigurationError, DependencyMissingError, UnsupportedCapabilityError) as exc:
        if name in BUILTIN_PROVIDERS:
            raise
        if isinstance(exc, ConfigurationError):
            raise ConfigurationError("The selected provider rejected its configuration.") from None
        if isinstance(exc, UnsupportedCapabilityError):
            raise UnsupportedCapabilityError("The selected provider cannot fulfill the requested configuration.") from None
        raise DependencyMissingError("Install the selected provider and its dependencies.") from None
    except ImportError:
        raise DependencyMissingError("Install the selected provider and its dependencies.") from None
    except Exception:
        raise ProviderError("The selected provider failed its availability check.") from None
    if (not isinstance(availability, ProviderCapability) or availability.provider != name
            or type(availability.available) is not bool):
        raise ProviderError("The selected provider returned invalid availability metadata.")
    if not availability.available or availability.fatal:
        raise DependencyMissingError(
            f"Provider {name!r} is unavailable. Check its dependencies and configuration."
        )
    return provider


def _validate_provider(provider: Provider, name: str) -> None:
    if getattr(provider, "id", None) != name:
        raise ProviderError("The provider ID does not match its registration.")
    if getattr(provider, "contract_version", None) != CONTRACT_VERSION:
        raise ProviderError("The provider must support contract version 1.")
    implementation = getattr(provider, "version", None)
    if not isinstance(implementation, str) or not IDENTIFIER.fullmatch(implementation):
        raise ProviderError("The provider must declare a valid implementation version.")
    for field, pattern in (("input_types", MIME_TYPE), ("capabilities", IDENTIFIER)):
        values = getattr(provider, field, None)
        if not isinstance(values, (tuple, list, frozenset)) or not values or any(
            not isinstance(value, str) or not pattern.fullmatch(value) for value in values
        ):
            raise ProviderError(f"The provider must declare valid {field}.")
    if not all(callable(getattr(provider, method, None)) for method in ("validate", "extract")):
        raise ProviderError("The provider must implement validate() and extract().")


def provider_inventory() -> dict[str, str]:
    """Inspect installed metadata without loading third-party factories."""
    from .pdfium import check_pdfium

    sources = _installed_entries()
    capability = check_pdfium()
    installed = f"available (pypdfium2 {version('pypdfium2')})" if capability.available else "unavailable"
    try:
        docling = f"installed (docling-slim {version('docling-slim')}; select it to check local models)"
    except PackageNotFoundError:
        docling = "unavailable (install pagewise-extract[docling])"
    return {
        name: {"pdfium": installed, "docling": docling}.get(name, "installed entry point (unchecked)")
        for name in sorted({"pdfium", "docling", *sources})
    }
