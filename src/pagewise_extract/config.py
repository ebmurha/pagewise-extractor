"""Configuration for PDF extraction."""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping

from .exceptions import ConfigurationError, UnsupportedCapabilityError

IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}")
MIME_TYPE = re.compile(r"[a-z0-9][a-z0-9.+_-]{0,63}/[a-z0-9][a-z0-9.+_-]{0,63}")
OCR_MODELS = ("pp-ocrv6-small", "pp-ocrv6-medium")


@dataclass(frozen=True, slots=True)
class ExtractOptions:
    provider: str = "pdfium"
    ocr: str = "never"
    pagewise: bool = False
    source_type: str | None = None
    capabilities: tuple[str, ...] = ("text",)
    min_text_chars: int = 50
    max_input_bytes: int = 64 * 1024 * 1024
    max_pdf_pages: int = 1000
    native_timeout: float = 120
    provider_config: Mapping[str, Any] = field(default_factory=dict)
    ocr_provider: str = "rapidocr"
    language: str = "en"
    ocr_model: str = "pp-ocrv6-small"
    model_cache: str | Path | None = None
    render_dpi: int = 200
    max_image_pixels: int = 16_000_000
    ocr_timeout: float = 120
    min_ocr_confidence: float = 0.5

    @classmethod
    def from_profile(cls, profile: Mapping[str, Any], **overrides: Any) -> ExtractOptions:
        """Apply explicit overrides to a caller-selected profile."""
        if not isinstance(profile, Mapping):
            raise ConfigurationError("An extraction profile must be an object.")
        try:
            options = cls(**(dict(profile) | overrides))
        except TypeError:
            raise ConfigurationError("The extraction profile contains an unknown option.") from None
        options.validate()
        return options

    def validate(self) -> None:
        if not isinstance(self.provider, str) or not IDENTIFIER.fullmatch(self.provider):
            raise ConfigurationError("Specify a valid provider ID.")
        if self.ocr not in ("never", "auto", "always"):
            raise ConfigurationError("OCR policy must be never, auto, or always.")
        if self.ocr_provider != "rapidocr":
            raise UnsupportedCapabilityError("The available local OCR provider is rapidocr.")
        if self.ocr_model not in OCR_MODELS:
            raise ConfigurationError("OCR model must be pp-ocrv6-small or pp-ocrv6-medium.")
        if not isinstance(self.language, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{1,24}", self.language):
            raise ConfigurationError("Specify an upstream OCR language code, such as en or fr.")
        if self.model_cache is not None and (
            not isinstance(self.model_cache, (str, Path)) or not str(self.model_cache).strip()
            or "\0" in str(self.model_cache)
        ):
            raise ConfigurationError("model_cache must be a local directory path.")
        for name, minimum, maximum in (
            ("render_dpi", 72, 600), ("max_image_pixels", 1, 16_000_000),
        ):
            value = getattr(self, name)
            if type(value) is not int or not minimum <= value <= maximum:
                raise ConfigurationError(f"Invalid OCR limit: {name}.")
        if type(self.ocr_timeout) not in (int, float) or not 0 < self.ocr_timeout <= 3600:
            raise ConfigurationError("ocr_timeout must be positive and at most 3600 seconds.")
        if type(self.min_ocr_confidence) not in (int, float) or not 0 <= self.min_ocr_confidence <= 1:
            raise ConfigurationError("min_ocr_confidence must be between 0 and 1.")
        if type(self.pagewise) is not bool:
            raise ConfigurationError("pagewise must be a boolean.")
        if self.source_type is not None and (
            not isinstance(self.source_type, str) or not MIME_TYPE.fullmatch(self.source_type)
        ):
            raise ConfigurationError("source_type must be a MIME type.")
        if not isinstance(self.capabilities, (tuple, list)) or not self.capabilities or any(
            not isinstance(item, str) or not IDENTIFIER.fullmatch(item) for item in self.capabilities
        ) or len(set(self.capabilities)) != len(self.capabilities):
            raise ConfigurationError("Provide distinct capability identifiers.")
        for name in ("min_text_chars", "max_input_bytes", "max_pdf_pages"):
            value = getattr(self, name)
            if type(value) is not int or value < (0 if name == "min_text_chars" else 1):
                raise ConfigurationError(f"Invalid extraction limit: {name}.")
        if type(self.native_timeout) not in (int, float) or not 0 < self.native_timeout <= 1e9:
            raise ConfigurationError("native_timeout must be a finite positive number of seconds.")
        if not isinstance(self.provider_config, Mapping):
            raise ConfigurationError("provider_config must be a mapping.")


@dataclass(slots=True)
class ExtractionConfig:
    text_provider: str = "pymupdf"
    ocr_provider: str = "marker"
    fallback_provider: str | None = "ollama"
    fallback_enabled: bool = True
    force_ocr: bool = False
    force_fallback: bool = False
    min_text_chars: int = 50
    min_ocr_chars: int = 20
    validate_text_quality: bool = True
    prefer_visual_tables: bool = True
    detect_two_up: bool = True
    marker_render_dpi: int = 350
    output_format: str = "markdown"
    marker_model_cache_dir: Path | None = None
    ollama_model: str = "deepseek-ocr"
    ollama_endpoint: str | None = None
    ollama_prompt: str = "<|grounding|>Convert the document to markdown."
    render_dpi: int = 200
    fail_fast: bool = False
    resume: bool = True
    separate_runs: bool = False

    @classmethod
    def from_env(cls) -> "ExtractionConfig":
        cache_dir = os.environ.get("MODEL_CACHE_DIR")
        endpoint = os.environ.get("OLLAMA_ENDPOINT")
        return cls(
            marker_model_cache_dir=Path(cache_dir).expanduser() if cache_dir else None,
            ollama_endpoint=endpoint or None,
            ollama_model=os.environ.get("OLLAMA_MODEL", "deepseek-ocr"),
        )

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key, value in list(data.items()):
            if isinstance(value, Path):
                data[key] = str(value)
        return data

    def model_dump(self) -> dict[str, Any]:
        return self.to_dict()

    def hash(self) -> str:
        payload = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
