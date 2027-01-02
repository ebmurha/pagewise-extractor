"""Configuration for PDF extraction."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass, field
from itertools import combinations
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from .exceptions import ConfigurationError, DependencyMissingError, UnsupportedCapabilityError

IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}")
MIME_TYPE = re.compile(r"[a-z0-9][a-z0-9.+_-]{0,63}/[a-z0-9][a-z0-9.+_-]{0,63}")
OCR_MODELS = ("pp-ocrv6-small", "pp-ocrv6-medium")
MAX_IMAGE_PIXELS = 16_000_000
IMAGE_KINDS = ("embedded", "rendered", "cropped")
MAX_IMAGE_INLINE_BYTES = 8 * 1024 * 1024


def _require_extra_python(extra: str) -> None:
    if sys.version_info < (3, 11):
        raise DependencyMissingError(f"pagewise-extract[{extra}] requires Python 3.11 or newer.")


@dataclass(frozen=True, slots=True)
class PreprocessOptions:
    split: str = "none"
    boxes: tuple[tuple[int, int, int, int], ...] = ()
    rotation_degrees: int = 0
    max_regions: int = 4
    max_image_pixels: int = MAX_IMAGE_PIXELS

    def __post_init__(self) -> None:
        if self.split not in ("none", "auto", "manual"):
            raise ConfigurationError("split must be none, auto, or manual.")
        if type(self.rotation_degrees) is not int or self.rotation_degrees not in (0, 90, 180, 270):
            raise ConfigurationError("rotation_degrees must be 0, 90, 180, or 270.")
        if type(self.max_regions) is not int or not 1 <= self.max_regions <= 4:
            raise ConfigurationError("max_regions must be an integer from 1 to 4.")
        if type(self.max_image_pixels) is not int or not 1 <= self.max_image_pixels <= MAX_IMAGE_PIXELS:
            raise ConfigurationError("Preprocessing max_image_pixels must be within the 16 million pixel ceiling.")
        if not isinstance(self.boxes, (list, tuple)) or len(self.boxes) > self.max_regions:
            raise ConfigurationError("Provide a bounded list of manual boxes.")
        if bool(self.boxes) != (self.split == "manual"):
            raise ConfigurationError("Manual splitting requires boxes, which are only valid in manual mode.")
        boxes = []
        for box in self.boxes:
            if not isinstance(box, (list, tuple)) or len(box) != 4 or any(type(v) is not int for v in box):
                raise ConfigurationError("Each manual box requires four integer pixel edges.")
            left, top, right, bottom = box
            if not (0 <= left < right <= MAX_IMAGE_PIXELS and 0 <= top < bottom <= MAX_IMAGE_PIXELS):
                raise ConfigurationError("Manual box edges must describe a nonempty raster region.")
            boxes.append(tuple(box))
        if any(boxes_overlap(a, b) for a, b in combinations(boxes, 2)):
            raise ConfigurationError("Manual boxes cannot overlap.")
        object.__setattr__(self, "boxes", tuple(boxes))

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> PreprocessOptions:
        try:
            return cls(**values)
        except TypeError:
            raise ConfigurationError("The preprocessing profile contains an unknown option.") from None


def boxes_overlap(a, b) -> bool:
    return max(a[0], b[0]) < min(a[2], b[2]) and max(a[1], b[1]) < min(a[3], b[3])


@dataclass(frozen=True, slots=True)
class ImageOptions:
    kinds: tuple[str, ...] = ("embedded",)
    pages: tuple[int, ...] = ()
    render_dpi: int = 200
    max_image_pixels: int = MAX_IMAGE_PIXELS
    crops: Mapping[int, tuple[tuple[int, int, int, int], ...]] = field(default_factory=dict)
    prepared_regions: bool = False
    decode_embedded: bool = False
    max_artifacts: int = 128
    max_artifact_bytes: int = 16 * 1024 * 1024
    max_total_bytes: int = 32 * 1024 * 1024
    max_inline_bytes: int = MAX_IMAGE_INLINE_BYTES
    max_objects: int = 50_000
    max_depth: int = 8
    timeout: float = 120

    def __post_init__(self) -> None:
        if (not isinstance(self.kinds, (tuple, list)) or not 1 <= len(self.kinds) <= len(IMAGE_KINDS)
                or any(kind not in IMAGE_KINDS for kind in self.kinds) or len(set(self.kinds)) != len(self.kinds)):
            raise ConfigurationError("Select distinct image kinds: embedded, rendered, cropped.")
        if (not isinstance(self.pages, (tuple, list)) or len(self.pages) > 1000
                or any(type(page) is not int or not 1 <= page <= 1000 for page in self.pages)
                or len(set(self.pages)) != len(self.pages)):
            raise ConfigurationError("Select distinct physical pages from 1 to 1000.")
        for name, minimum, ceiling in (
            ("render_dpi", 72, 600), ("max_image_pixels", 1, MAX_IMAGE_PIXELS),
            ("max_artifacts", 1, 128), ("max_artifact_bytes", 1, 16 * 1024 * 1024),
            ("max_total_bytes", 1, 32 * 1024 * 1024), ("max_inline_bytes", 0, MAX_IMAGE_INLINE_BYTES),
            ("max_objects", 1, 50_000), ("max_depth", 1, 8),
        ):
            value = getattr(self, name)
            if type(value) is not int or not minimum <= value <= ceiling:
                raise ConfigurationError(f"Invalid image limit: {name}.")
        if type(self.timeout) not in (int, float) or not 0 < self.timeout <= 120:
            raise ConfigurationError("The image timeout must be positive and at most 120 seconds.")
        if type(self.decode_embedded) is not bool or type(self.prepared_regions) is not bool:
            raise ConfigurationError("Image decode and prepared region switches must be boolean.")
        if self.decode_embedded and "embedded" not in self.kinds:
            raise ConfigurationError("Decoding requires the embedded image kind.")
        if (not isinstance(self.crops, Mapping) or len(self.crops) > 128
                or ("cropped" in self.kinds) != bool(self.crops or self.prepared_regions)
                or self.crops and self.prepared_regions):
            raise ConfigurationError("Select cropped images with either page crop boxes or prepared regions.")
        crops = {}
        for page, boxes in self.crops.items():
            if isinstance(page, str) and re.fullmatch(r"[1-9][0-9]{0,3}", page):
                page = int(page)
            if (type(page) is not int or not 1 <= page <= 1000 or page in crops
                    or (self.pages and page not in self.pages)):
                raise ConfigurationError("Each crop requires a distinct selected physical page.")
            settings = PreprocessOptions(split="manual", boxes=boxes, max_image_pixels=self.max_image_pixels)
            crops[page] = settings.boxes
        if sum(map(len, crops.values())) > self.max_artifacts:
            raise ConfigurationError("The crop count exceeds the image artifact limit.")
        object.__setattr__(self, "crops", MappingProxyType(crops))
        object.__setattr__(self, "kinds", tuple(self.kinds))
        object.__setattr__(self, "pages", tuple(sorted(self.pages)))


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
    preprocessing: PreprocessOptions | None = None
    image_options: ImageOptions | None = None

    @classmethod
    def from_profile(cls, profile: Mapping[str, Any], **overrides: Any) -> ExtractOptions:
        """Apply explicit overrides to a caller-selected profile."""
        if not isinstance(profile, Mapping):
            raise ConfigurationError("An extraction profile must be an object.")
        try:
            settings = dict(profile) | overrides
            if isinstance(settings.get("preprocessing"), Mapping):
                settings["preprocessing"] = PreprocessOptions.from_mapping(settings["preprocessing"])
            if isinstance(settings.get("image_options"), Mapping):
                settings["image_options"] = ImageOptions(**settings["image_options"])
            options = cls(**settings)
        except TypeError:
            raise ConfigurationError("The extraction profile contains an unknown option.") from None
        options.validate()
        return options

    def validate(self) -> None:
        if not isinstance(self.provider, str) or not IDENTIFIER.fullmatch(self.provider):
            raise ConfigurationError("Specify a valid provider ID.")
        if self.ocr not in ("never", "auto", "always"):
            raise ConfigurationError("OCR policy must be never, auto, or always.")
        if self.provider == "docling" and self.ocr != "never":
            raise UnsupportedCapabilityError("The built-in Docling route requires OCR to be disabled.")
        if self.preprocessing is not None:
            if not isinstance(self.preprocessing, PreprocessOptions):
                raise ConfigurationError("preprocessing must be PreprocessOptions.")
            if self.ocr == "never" or self.provider not in ("pdfium", "rapidocr"):
                raise UnsupportedCapabilityError("Preprocessing requires an enabled built-in OCR route.")
        if self.image_options is not None:
            if not isinstance(self.image_options, ImageOptions):
                raise ConfigurationError("image_options must be ImageOptions.")
            if self.provider != "pdfium":
                raise UnsupportedCapabilityError("Image collection requires the PDFium provider.")
            if self.image_options.prepared_regions and (
                self.preprocessing is None or self.render_dpi != self.image_options.render_dpi
            ):
                raise ConfigurationError("Prepared crops require preprocessing and matching render DPI.")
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
    ocr_provider: str | None = "marker"
    fallback_provider: str | None = "ollama"
    fallback_enabled: bool = False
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
    language: str | None = None
    ocr_model: str | None = None
    model_cache: str | Path | None = None
    min_ocr_confidence: float | None = None
    combined_markdown: bool = False
    marker_timeout_seconds: int = 300
    marker_accept_terms: bool = False
    marker_executable: Path | None = None
    marker_profile_path: Path | None = None
    ollama_timeout_seconds: int = 300
    ollama_allow_remote: bool = False
    ollama_allow_insecure_lan: bool = False
    _marker_profile_bytes: bytes | None = field(default=None, init=False, repr=False, compare=False)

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
        profile = data.pop("_marker_profile_bytes")
        if profile is not None:
            data["marker_profile_sha256"] = hashlib.sha256(profile).hexdigest()
        for name in ("language", "ocr_model", "model_cache", "min_ocr_confidence", "marker_executable",
                     "marker_profile_path"):
            if data[name] is None:
                del data[name]
        if self.marker_timeout_seconds == 300:
            del data["marker_timeout_seconds"]
        if not self.marker_accept_terms:
            del data["marker_accept_terms"]
        if self.ollama_timeout_seconds == 300:
            del data["ollama_timeout_seconds"]
        for name in ("ollama_allow_remote", "ollama_allow_insecure_lan"):
            if not data[name]:
                del data[name]
        if not self.combined_markdown:
            del data["combined_markdown"]
        for key, value in list(data.items()):
            if isinstance(value, Path):
                data[key] = str(value)
        return data

    def model_dump(self) -> dict[str, Any]:
        return self.to_dict()

    def hash(self) -> str:
        payload = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def local_options(self) -> ExtractOptions:
        """Map the compatible PDFium configuration to the document route."""
        selected = self.ocr_provider == "rapidocr"
        settings = {name: getattr(self, name) for name in (
            "language", "ocr_model", "model_cache", "min_ocr_confidence",
        ) if getattr(self, name) is not None}
        return ExtractOptions(
            ocr=("always" if self.force_ocr else "auto") if selected else "never",
            min_text_chars=self.min_text_chars, render_dpi=self.render_dpi,
            preprocessing=PreprocessOptions(split="auto") if selected and self.detect_two_up else None,
            **settings,
        )

    def validate(self) -> None:
        if any(type(getattr(self, name)) is not bool for name in (
            "fallback_enabled", "force_ocr", "force_fallback", "validate_text_quality", "prefer_visual_tables",
            "detect_two_up", "fail_fast", "resume", "separate_runs", "combined_markdown",
            "ollama_allow_remote", "ollama_allow_insecure_lan",
        )):
            raise ConfigurationError("Processing switches must be boolean.")
        if self.output_format != "markdown":
            raise ConfigurationError("Only Markdown processing output is supported.")
        if self.force_ocr and self.force_fallback:
            raise ConfigurationError("Choose either forced OCR or forced fallback.")
        for name in ("min_text_chars", "min_ocr_chars"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ConfigurationError(f"{name} must be a nonnegative integer.")
        if self.fallback_provider not in (None, "ollama"):
            raise ConfigurationError("Choose ollama or none for the fallback provider.")
        if (self.fallback_enabled or self.force_fallback) and self.fallback_provider != "ollama":
            raise ConfigurationError("Enabled fallback requires fallback_provider='ollama'.")
        if self.force_ocr and self.ocr_provider is None:
            raise ConfigurationError("Forced OCR requires an enabled OCR provider.")
        if type(self.marker_timeout_seconds) is not int or not 1 <= self.marker_timeout_seconds <= 1800:
            raise ConfigurationError("marker_timeout_seconds must be an integer from 1 to 1800.")
        if type(self.marker_accept_terms) is not bool:
            raise ConfigurationError("marker_accept_terms must be a boolean.")
        if self.marker_executable is not None and (
            not isinstance(self.marker_executable, (str, Path)) or not Path(self.marker_executable).is_absolute()
        ):
            raise ConfigurationError("marker_executable must be an absolute path.")
        if self.marker_profile_path is not None and (
            not isinstance(self.marker_profile_path, (str, Path)) or not Path(self.marker_profile_path).is_absolute()
            or self.ocr_provider != "marker" or self.force_fallback
        ):
            raise ConfigurationError("An absolute marker_profile_path requires the Marker OCR route.")
        if self.text_provider == "pdfium" and self.force_fallback:
            if self.ocr_provider is not None or self.prefer_visual_tables:
                raise ConfigurationError("Forced PDFium vision requires OCR none and visual tables off.")
        elif self.text_provider == "pdfium" and self.ocr_provider == "marker":
            if (not self.force_ocr or self.fallback_enabled or self.force_fallback or self.prefer_visual_tables
                    or self.fallback_provider is not None):
                raise ConfigurationError("PDFium with Marker requires forced OCR, visual tables off and no fallback.")
        elif self.text_provider == "pdfium":
            if (self.ocr_provider not in (None, "rapidocr") or self.fallback_enabled or self.force_fallback
                    or self.prefer_visual_tables or not self.validate_text_quality):
                raise ConfigurationError("PDFium processing requires native quality checks, visual tables off, "
                                         "no fallback, and either RapidOCR or no OCR.")
            self.local_options().validate()
        elif self.text_provider != "pymupdf" or self.ocr_provider not in (None, "marker"):
            raise ConfigurationError("Choose PDFium with optional RapidOCR or PyMuPDF with optional Marker.")
        if self.ocr_provider != "rapidocr" and any(getattr(self, name) is not None for name in (
            "language", "ocr_model", "model_cache", "min_ocr_confidence",
        )):
            raise ConfigurationError("The local OCR options require RapidOCR.")
        if type(self.marker_render_dpi) is not int or not 72 <= self.marker_render_dpi <= 600:
            raise ConfigurationError("marker_render_dpi must be within 72 to 600.")
        if type(self.render_dpi) is not int or not 72 <= self.render_dpi <= 600:
            raise ConfigurationError("render_dpi must be within 72 to 600.")
        if type(self.ollama_timeout_seconds) is not int or not 1 <= self.ollama_timeout_seconds <= 1800:
            raise ConfigurationError("ollama_timeout_seconds must be an integer from 1 to 1800.")
        if self.ollama_endpoint is not None or self.fallback_enabled or self.force_fallback:
            self.ollama_origin()
        if self.fallback_enabled or self.force_fallback:
            self.local_ollama_model()
            if not isinstance(self.ollama_prompt, str) or not self.ollama_prompt.strip() or len(self.ollama_prompt) > 8192:
                raise ConfigurationError("The Ollama prompt must contain 1 to 8192 characters.")

    def ollama_origin(self):
        from ipaddress import ip_address, ip_network
        from urllib.parse import urlsplit

        try:
            value = self.ollama_endpoint if self.ollama_endpoint is not None else "http://127.0.0.1:11434"
            if not isinstance(value, str) or not value or any(
                c.isspace() or ord(c) < 32 or ord(c) > 126 or c in "\\?#%" for c in value
            ):
                raise ValueError
            origin = urlsplit(value if "://" in value else "http://" + value)
            host = origin.hostname
            if (origin.scheme not in ("http", "https") or not host or origin.username is not None
                    or origin.password is not None or origin.path not in ("", "/")
                    or origin.netloc.endswith(":") or origin.port == 0):
                raise ValueError
            literal = f"[{host}]" if ":" in host else host
            if not re.fullmatch(re.escape(literal) + r"(?::[0-9]{1,5})?", origin.netloc, re.IGNORECASE):
                raise ValueError
            try:
                address = ip_address(host)
            except ValueError:
                address = None
                if len(host) > 253 or origin.netloc.startswith("[") or not all(
                    re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in host.split(".")
                ):
                    raise ValueError from None
        except (TypeError, ValueError):
            raise ConfigurationError(
                "Use an Ollama HTTP or HTTPS origin without credentials, paths, query parameters, or fragments."
            ) from None
        loopback = host == "localhost" or (address is not None and address.is_loopback)
        if not loopback:
            if self.ollama_allow_remote is not True:
                raise ConfigurationError("Remote Ollama requires explicit authorization.")
            if origin.scheme == "http" and (
                self.ollama_allow_insecure_lan is not True or address is None or address.version != 4
                or not any(address in ip_network(block) for block in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
            ):
                raise ConfigurationError("Remote Ollama requires TLS except for explicitly authorized private LAN testing.")
        if host == "localhost" and origin.scheme == "http":
            host = "127.0.0.1"
        return origin.scheme, host, origin.port or (443 if origin.scheme == "https" else 11434)

    def local_ollama_model(self):
        model = self.ollama_model
        if (not isinstance(model, str) or len(model) > 160
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*(?:/[A-Za-z0-9][A-Za-z0-9_.-]*){0,2}"
                                    r"(?::[A-Za-z0-9][A-Za-z0-9_.-]*)?", model)
                or any(part.lower() == "cloud" or part.lower().endswith("-cloud")
                       for part in re.split(r"[:/]", model))):
            raise ConfigurationError("Select a local Ollama model name without a cloud alias.")
        return model if ":" in model else model + ":latest"
