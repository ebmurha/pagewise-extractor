"""Run the existing Marker CLI in its own environment."""

from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from importlib.metadata import distributions
from pathlib import Path

from ..config import ExtractionConfig
from ..exceptions import ProgressError, ProviderError
from ..models import ProviderCapability, ProviderResult
from ..preprocessing import prepare_page_for_ocr
from ..progress import read_output
from .base import PageExtractor, markdown_layout_artifacts, text_quality_status
from .subprocesses import CommandFailure, run_bounded

PAGE_BREAK = "PAGEWISE_LOGICAL_PAGE_BREAK"
MARKER_VERSION = "1.10.2"
_PACKAGES = {"marker-pdf": MARKER_VERSION, "surya-ocr": "0.17.1"}
_MODEL_REVISIONS = (
    "layout/2025_09_23", "ocr_error_detection/2025_02_18", "table_recognition/2025_02_18",
    "text_detection/2025_05_07", "text_recognition/2025_09_23",
)
_PIPE_LIMIT = 256 * 1024
_MARKDOWN_LIMIT = 8 * 1024 * 1024


@dataclass(frozen=True)
class MarkerRuntime:
    executable: Path
    cache: Path
    font: Path


def _runtime(config: ExtractionConfig) -> MarkerRuntime:
    if config.marker_executable is None:
        raise ProviderError("Select an existing Marker installation with --marker-executable.")
    if not config.marker_accept_terms:
        raise ProviderError("Marker model terms require explicit acknowledgment.")
    if config.marker_model_cache_dir is None:
        raise ProviderError("Specify the prepared Marker model cache directory.")
    try:
        executable = Path(config.marker_executable).absolute()
        installation = executable.parent.parent
        if os.name == "nt":
            packages = [installation / "Lib" / "site-packages"]
            expected = "marker_single.exe"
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
        if any(installed.get(name) != version for name, version in _PACKAGES.items()):
            raise OSError
    except (OSError, RuntimeError, ValueError, TypeError):
        raise ProviderError("Select marker_single from an installation of Marker 1.10.2 and Surya 0.17.1.") from None

    try:
        cache = Path(config.marker_model_cache_dir).expanduser().resolve(strict=True)
        for revision in _MODEL_REVISIONS:
            directory = cache / revision
            files = json.loads(read_output(directory / "manifest.json", 1024 * 1024))["files"]
            if not isinstance(files, list) or not files:
                raise ValueError
            for filename in files:
                file = directory / filename
                if (not file.resolve(strict=True).is_relative_to(directory)
                        or not file.is_file() or not file.stat().st_size):
                    raise OSError
        font = packages[0] / "static" / "fonts" / "GoNotoCurrent-Regular.ttf"
        cached_font = cache / "GoNotoCurrent-Regular.ttf"
        if cached_font.is_file():
            font = cached_font
        if not font.is_file() or not font.stat().st_size:
            raise OSError
    except (OSError, ProgressError, RuntimeError, TypeError, ValueError, KeyError):
        raise ProviderError("The selected Marker installation needs its existing model files and render font.") from None
    return MarkerRuntime(executable, cache, font)


def _child_env(runtime: MarkerRuntime, temporary: Path) -> dict[str, str]:
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR") if key in os.environ}
    system_path = (str(Path(env["SYSTEMROOT"]) / "System32") if "SYSTEMROOT" in env else os.defpath)
    env["PATH"] = os.pathsep.join((str(runtime.executable.parent), system_path))
    env.update({key: str(temporary) for key in (
        "TEMP", "TMP", "TMPDIR", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "XDG_CACHE_HOME",
    )})
    env.update(
        MODEL_CACHE_DIR=str(runtime.cache),
        FONT_PATH=str(runtime.font),
        FONT_DIR=str(runtime.font.parent),
        S3_BASE_URL="file:///pagewise-offline",
        ARTIFACT_URL="file:///pagewise-offline",
        RECOGNITION_FONT_DL_BASE="file:///pagewise-offline",
        HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONNOUSERSITE="1", TORCH_DEVICE="cpu",
    )
    return env


class MarkerOCRExtractor(PageExtractor):
    name = "marker"

    def validate(self, config: ExtractionConfig) -> ProviderCapability:
        try:
            _runtime(config)
        except ProviderError as exc:
            return ProviderCapability(
                self.name, False, fatal=[str(exc)] if config.force_ocr else [],
                degraded=[] if config.force_ocr else [str(exc)],
            )
        return ProviderCapability(self.name, True)

    def extract_page(
        self, pdf_path: Path | bytes, page_number: int, total_pages: int, config: ExtractionConfig,
    ) -> ProviderResult:
        runtime = _runtime(config)
        with tempfile.TemporaryDirectory(prefix="pagewise_marker_") as directory:
            temporary = Path(directory).resolve()
            prepared = prepare_page_for_ocr(
                pdf_path, page_number, temporary / "prepared-page.pdf",
                dpi=config.marker_render_dpi, detect_two_up=config.detect_two_up,
            )
            output = temporary / "output"
            run_bounded((
                str(runtime.executable),
                str(prepared.pdf_path), "--output_format", "markdown", "--output_dir", str(output),
                "--force_ocr", "--paginate_output", "--page_separator", PAGE_BREAK,
                "--disable_multiprocessing", "--disable_image_extraction",
            ), b"", timeout=config.marker_timeout_seconds, stdout_limit=_PIPE_LIMIT, stderr_limit=_PIPE_LIMIT,
                cwd=temporary, env=_child_env(runtime, temporary), isolate=True)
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
                "provider_version": MARKER_VERSION,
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
