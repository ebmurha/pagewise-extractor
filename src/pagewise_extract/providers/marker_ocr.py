"""Run the existing Marker CLI in its own environment."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from functools import lru_cache
from importlib.metadata import distributions
from importlib.resources import files
from pathlib import Path

from ..config import ExtractionConfig, _require_extra_python
from ..exceptions import ConfigurationError, DependencyMissingError, ProgressError, ProviderError
from ..models import ProviderCapability, ProviderResult
from ..preprocessing import prepare_page_for_ocr
from ..progress import read_output
from .base import PageExtractor, markdown_layout_artifacts, text_quality_status
from .subprocesses import CommandFailure, run_bounded

PAGE_BREAK = "PAGEWISE_LOGICAL_PAGE_BREAK"
_PIPE_LIMIT = 256 * 1024
_MARKDOWN_LIMIT = 8 * 1024 * 1024
_PROFILE_LIMIT = 32 * 1024
_MARKER_ENVIRONMENT = frozenset((
    "MODEL_CACHE_DIR", "INDRA_OCR_MODEL_DIR", "FONT_PATH", "FONT_DIR",
    "S3_BASE_URL", "ARTIFACT_URL", "RECOGNITION_FONT_DL_BASE", "HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE",
    "TORCHINDUCTOR_CACHE_DIR", "TORCH_DEVICE", "DETECTOR_BATCH_SIZE", "LAYOUT_BATCH_SIZE",
    "RECOGNITION_BATCH_SIZE", "TABLE_REC_BATCH_SIZE", "OCR_ERROR_BATCH_SIZE",
))


@dataclass(frozen=True)
class MarkerProfile:
    packages: dict[str, str]
    arguments: tuple[str, ...]
    environment: dict[str, str]
    cache_revisions: tuple[str, ...]
    installation_font: str
    cache_font: str
    cache_files: dict[str, int]

    @property
    def version(self) -> str:
        return self.packages["marker-pdf"]


def read_marker_profile(path) -> bytes:
    try:
        return read_output(Path(path), _PROFILE_LIMIT)
    except ProgressError:
        raise ConfigurationError("The Marker profile must be a readable local JSON file.") from None


def _relative_asset(value):
    return (isinstance(value, str) and bool(value) and
            all(re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", part) for part in value.split("/")))


@lru_cache(maxsize=4)
def _parse_profile(payload: bytes) -> MarkerProfile:
    try:
        data = json.loads(payload)
        for key in ("arguments", "cache_revisions"):
            if not isinstance(data[key], list):
                raise ValueError
            data[key] = tuple(data[key])
        data.setdefault("cache_files", {})
        profile = MarkerProfile(**data)
        if (not isinstance(profile.packages, dict) or "marker-pdf" not in profile.packages
                or not all(re.fullmatch(r"[a-z0-9-]+", key) and re.fullmatch(r"[A-Za-z0-9_.+!-]{1,80}", value)
                           for key, value in profile.packages.items())
                or not profile.cache_revisions and not profile.cache_files
                or not all(_relative_asset(path) for path in (
                    *profile.cache_revisions, *profile.cache_files, profile.cache_font, profile.installation_font,
                ))
                or not isinstance(profile.cache_files, dict)
                or not all(type(size) is int and size > 0 for size in profile.cache_files.values())
                or not isinstance(profile.environment, dict)
                or not profile.environment.keys() <= _MARKER_ENVIRONMENT
                or not {"{prepared_pdf}", "{output_dir}", "{page_separator}"} <= set(profile.arguments)
                or any(arg.split("=", 1)[0] in ("--use_llm", "--config_json", "--llm_service")
                       for arg in profile.arguments)):
            raise ValueError
        for arg in profile.arguments:
            arg.format(prepared_pdf="", output_dir="", page_separator="")
        for value in profile.environment.values():
            value.format(cache="", font="", font_dir="", temporary="")
        return profile
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        raise ProviderError("The selected Marker compatibility profile is invalid.") from None


@lru_cache(maxsize=1)
def _bundled_profile() -> MarkerProfile:
    return _parse_profile(files(__package__).joinpath("marker_profile.json").read_bytes())


def marker_profile(config: ExtractionConfig | None = None) -> MarkerProfile:
    if config is None or config.marker_profile_path is None:
        return _bundled_profile()
    return _parse_profile(config._marker_profile_bytes or read_marker_profile(config.marker_profile_path))


@dataclass(frozen=True)
class MarkerRuntime:
    executable: Path
    cache: Path
    font: Path
    python: Path | None = None

    def command(self) -> tuple[str, ...]:
        if self.python is None:
            return (str(self.executable),)
        # The Windows console script launches a second process. Start the
        # same entry point directly so the bounded runner owns the OCR worker.
        return (str(self.python), "-I", "-c",
                "from marker.scripts.convert_single import convert_single_cli; convert_single_cli()")


def _runtime(config: ExtractionConfig) -> MarkerRuntime:
    if config.marker_executable is None:
        raise ProviderError("Select an existing Marker installation with --marker-executable.")
    if not config.marker_accept_terms:
        raise ProviderError("Marker model terms require explicit acknowledgment.")
    if config.marker_model_cache_dir is None:
        raise ProviderError("Specify the prepared Marker model cache directory.")
    profile = marker_profile(config)
    try:
        executable = Path(config.marker_executable).absolute()
        installation = executable.parent.parent
        python = None
        if os.name == "nt":
            packages = [installation / "Lib" / "site-packages"]
            expected = "marker_single.exe"
            python = executable.with_name("python.exe")
            if not python.is_file():
                python = installation / "python.exe"
            if not python.is_file():
                raise OSError
        else:
            packages = list((installation / "lib").glob("python3.*/site-packages"))
            expected = "marker_single"
        if executable.name != expected or not executable.is_file() or not os.access(executable, os.X_OK):
            raise OSError
        if len(packages) != 1:
            raise OSError
        installed = {
            dist.metadata["Name"].lower().replace("_", "-"): dist.version
            for dist in distributions(path=packages) if dist.metadata["Name"]
        }
        if any(installed.get(name) != version for name, version in profile.packages.items()):
            raise OSError
    except (OSError, RuntimeError, ValueError, TypeError):
        compatible = ", ".join(f"{name}=={version}" for name, version in profile.packages.items())
        raise ProviderError(f"Select marker_single from an installation with {compatible}.") from None

    try:
        cache = Path(config.marker_model_cache_dir).expanduser().resolve(strict=True)
        for revision in profile.cache_revisions:
            directory = cache / revision
            files = json.loads(read_output(directory / "manifest.json", 1024 * 1024))["files"]
            if not isinstance(files, list) or not files:
                raise ValueError
            for filename in files:
                file = directory / filename
                if (not file.resolve(strict=True).is_relative_to(directory)
                        or not file.is_file() or not file.stat().st_size):
                    raise OSError
        for name, size in profile.cache_files.items():
            file = cache / name
            if not file.resolve(strict=True).is_relative_to(cache) or not file.is_file() or file.stat().st_size != size:
                raise OSError
        font = packages[0] / profile.installation_font
        cached_font = cache / profile.cache_font
        if cached_font.is_file():
            font = cached_font
        if not font.is_file() or not font.stat().st_size:
            raise OSError
    except (OSError, ProgressError, RuntimeError, TypeError, ValueError, KeyError):
        raise ProviderError("The selected Marker installation needs its existing model files and render font.") from None
    return MarkerRuntime(executable, cache, font, python)


def _child_env(runtime: MarkerRuntime, temporary: Path, profile: MarkerProfile) -> dict[str, str]:
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    system_path = (str(Path(env["SYSTEMROOT"]) / "System32") if "SYSTEMROOT" in env else os.defpath)
    env["PATH"] = os.pathsep.join((str(runtime.executable.parent), system_path))
    env.update({key: str(temporary) for key in (
        "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CACHE_HOME",
    )})
    env["PYTHONNOUSERSITE"] = "1"
    env.update({
        key: value.format(cache=runtime.cache, font=runtime.font, font_dir=runtime.font.parent, temporary=temporary)
        for key, value in profile.environment.items()
    })
    # Backstop the runtime's cache-only settings for HTTP clients that use
    # the process proxy. Inference should only address local prepared assets.
    env.update(HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9", NO_PROXY="")
    return env


class MarkerOCRExtractor(PageExtractor):
    name = "marker"

    def validate(self, config: ExtractionConfig) -> ProviderCapability:
        try:
            _require_extra_python("preprocessing")
            _runtime(config)
        except (ConfigurationError, DependencyMissingError, ProviderError) as exc:
            return ProviderCapability(
                self.name, False, fatal=[str(exc)] if config.force_ocr else [],
                degraded=[] if config.force_ocr else [str(exc)],
            )
        return ProviderCapability(self.name, True)

    def extract_page(
        self, pdf_path: Path | bytes, page_number: int, total_pages: int, config: ExtractionConfig,
    ) -> ProviderResult:
        runtime = _runtime(config)
        profile = marker_profile(config)
        with tempfile.TemporaryDirectory(prefix="pagewise_marker_") as directory:
            temporary = Path(directory).resolve()
            prepared = prepare_page_for_ocr(
                pdf_path, page_number, temporary / "prepared-page.pdf",
                dpi=config.marker_render_dpi, detect_two_up=config.detect_two_up,
            )
            output = temporary / "output"
            arguments = tuple(argument.format(
                prepared_pdf=prepared.pdf_path, output_dir=output, page_separator=PAGE_BREAK,
            ) for argument in profile.arguments)
            run_bounded(
                (*runtime.command(), *arguments), b"",
                timeout=config.marker_timeout_seconds, stdout_limit=_PIPE_LIMIT, stderr_limit=_PIPE_LIMIT,
                cwd=temporary, env=_child_env(runtime, temporary, profile), isolate=True,
            )
            name = prepared.pdf_path.stem
            try:
                markdown = read_output(output / name / (name + ".md"), _MARKDOWN_LIMIT).decode("utf-8")
            except (ProgressError, UnicodeError):
                raise CommandFailure("invalid_output", "Marker did not produce bounded UTF-8 Markdown.") from None
            markdown = markdown.replace("\r\n", "\n")
            text = _logical_page_headings(markdown, prepared.logical_pages)

        status = text_quality_status(
            _PAGE_MARKER.sub("", markdown).strip(), config.min_ocr_chars, ok_status="marker_ok", empty_status="marker_empty",
            low_status="marker_low_quality",
        )
        return ProviderResult(
            text=text, status=status, characters=len(text),
            metadata={
                "provider_version": profile.version,
                "render_dpi": config.marker_render_dpi,
                "logical_pages": prepared.logical_pages,
                "two_up_detected": prepared.logical_pages == 2,
                "split_ratio": prepared.split_ratio,
                "split_confidence": prepared.split_confidence,
            },
            layout_artifacts=prepared.artifacts + markdown_layout_artifacts(text, page_number),
        )


_PAGE_MARKER = re.compile(r"^\{(\d+)\}" + re.escape(PAGE_BREAK) + r"[ \t]*$", re.MULTILINE)


def _logical_page_headings(text: str, logical_pages: int) -> str:
    text = text.replace("\r\n", "\n")
    markers = list(_PAGE_MARKER.finditer(text))
    if text.count(PAGE_BREAK) != len(markers):
        raise CommandFailure("invalid_output", "Marker returned a malformed logical-page marker.")
    if logical_pages == 1:
        if not markers or (len(markers) == 1 and markers[0][1] == "0"):
            return _PAGE_MARKER.sub("", text).strip()
    elif [match[1] for match in markers] == [str(index) for index in range(logical_pages)]:
        if not text[:markers[0].start()].strip():
            parts = [text[match.end():markers[index + 1].start() if index + 1 < len(markers) else len(text)].strip()
                     for index, match in enumerate(markers)]
            if not any(parts):
                return ""
            return "\n\n".join(f"## Logical Page {index}\n\n{part}".rstrip() for index, part in enumerate(parts, 1))
    raise CommandFailure("invalid_output", "Marker returned inconsistent logical-page markers.")
