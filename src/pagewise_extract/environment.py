"""Environment validation for configured providers."""

from __future__ import annotations

from .config import ExtractionConfig
from .exceptions import ConfigurationError, DependencyMissingError
from .models import EnvironmentReport, ProviderCapability
from .providers.marker_ocr import MarkerOCRExtractor
from .providers.ollama_vision import OllamaVisionExtractor
from .providers.pymupdf_text import PyMuPDFTextExtractor


def validate_environment(config: ExtractionConfig | None = None) -> EnvironmentReport:
    config = ExtractionConfig() if config is None else config
    if not isinstance(config, ExtractionConfig):
        raise ConfigurationError("config must be an ExtractionConfig.")
    config.validate()
    providers: dict[str, ProviderCapability] = {}

    if config.text_provider == "pdfium":
        from .providers.pdfium import check_pdfium

        capability = check_pdfium()
        if not capability.available:
            capability.fatal.append("Install pypdfium2 to process PDFs.")
        providers["pdfium"] = capability
        if capability.available and config.ocr_provider == "rapidocr":
            from .providers.rapidocr import RapidOCRProvider

            try:
                providers["rapidocr"] = RapidOCRProvider().validate(config.local_options())
                if config.detect_two_up:
                    from .preprocessing import require_preprocessing

                    require_preprocessing()
            except DependencyMissingError as exc:
                providers["rapidocr"] = ProviderCapability(
                    "rapidocr", False, fatal=[str(exc)] if config.force_ocr else [],
                    degraded=[] if config.force_ocr else [str(exc)],
                )
    elif not config.force_ocr and not config.force_fallback:
        providers["pymupdf"] = PyMuPDFTextExtractor().validate(config)

    if config.ocr_provider == "marker" and not config.force_fallback:
        capability = MarkerOCRExtractor().validate(config)
        capability.degraded = []
        _inactive_legacy_route(capability, required=config.force_ocr, label="Marker")
        providers["marker"] = capability

    if config.fallback_provider == "ollama" and (config.fallback_enabled or config.force_fallback):
        capability = OllamaVisionExtractor().validate(config)
        _inactive_legacy_route(capability, required=config.force_fallback, label="Ollama")
        providers["ollama"] = capability

    missing_python_packages: list[str] = []
    missing_binaries: list[str] = []
    degraded: list[str] = []
    fatal: list[str] = []

    for capability in providers.values():
        missing_python_packages.extend(capability.missing_python_packages)
        missing_binaries.extend(capability.missing_binaries)
        degraded.extend(capability.degraded)
        fatal.extend(capability.fatal)

    return EnvironmentReport(
        providers=providers,
        missing_python_packages=sorted(set(missing_python_packages)),
        missing_binaries=sorted(set(missing_binaries)),
        degraded_capabilities=degraded,
        fatal_blockers=fatal,
    )


def _inactive_legacy_route(capability, *, required, label):
    if capability.available:
        message = f"{label} execution is unavailable in this build."
    else:
        message = f"{label} dependencies are unavailable."
    capability.available = False
    if required and not capability.fatal:
        capability.fatal.append(message)
    elif not required:
        capability.degraded = [message]
