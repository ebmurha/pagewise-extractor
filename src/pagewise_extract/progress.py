"""Atomic progress.json management."""

from __future__ import annotations

import json
import hashlib
import os
import stat
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .config import ExtractionConfig
from .exceptions import ProgressError
from .models import PageExtractionResult

SCHEMA_VERSION = "1.0"
PROGRESS_FILE_NAME = "progress.json"
COMBINED_FILE_NAME = "document.md"
MAX_PROGRESS_BYTES = 32 * 1024 * 1024
MAX_MARKDOWN_BYTES = 16 * 1024 * 1024


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def atomic_write_json(path: Path, data: dict[str, Any], run_id: str, *, refresh_timestamp: bool = True) -> None:
    try:
        if refresh_timestamp:
            data["updated_at"] = utc_now().isoformat()
        payload = json.dumps(data, indent=2, allow_nan=False).encode("utf-8")
    except (ValueError, TypeError, RecursionError):
        raise ProgressError("Unable to serialize processing progress.") from None
    atomic_write_file(path, payload, MAX_PROGRESS_BYTES, replace=True)


def atomic_write_file(path: Path, payload: bytes, limit: int, *, replace: bool = False, expected=None) -> None:
    if len(payload) > limit:
        raise ProgressError("Processing output exceeds its file size limit.")
    temporary = None
    try:
        _plain_parents(path.parent)
        with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, prefix=".pagewise-write-",
                                         suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        _plain_parents(path.parent)
        if replace:
            if expected is not None:
                verify_artifact(path, expected, limit)
            elif os.path.lexists(path):
                _plain_file(path)
            os.replace(temporary, path)
        elif os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path, follow_symlinks=False)
    except OSError:
        raise ProgressError("Unable to commit the processing output file.") from None
    finally:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                # An orphan is rejected on the next run.
                pass


def _plain_parents(directory: Path) -> None:
    for path in (*reversed(directory.parents), directory):
        info = path.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            raise OSError("Processing path is not a plain directory.")


def _plain_file(path: Path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError("Processing output is not a plain file.")
    return info


def read_output(path: Path, limit: int) -> bytes:
    try:
        _plain_parents(path.parent)
        before = _plain_file(path)
        if before.st_size > limit:
            raise OSError("Output exceeds its file size limit.")
        with open(path, "rb", opener=lambda name, flags: os.open(name, flags | getattr(os, "O_NOFOLLOW", 0))) as stream:
            if not os.path.samestat(before, os.fstat(stream.fileno())):
                raise OSError("Output identity changed.")
            payload = stream.read(limit + 1)
        after = _plain_file(path)
        if (not os.path.samestat(before, after) or len(payload) != before.st_size
                or before.st_mtime_ns != after.st_mtime_ns or len(payload) > limit):
            raise OSError("Output changed while it was read.")
        return payload
    except OSError:
        raise ProgressError("Unable to verify the processing output file.") from None


def load_progress(path: Path) -> dict[str, Any] | None:
    if not os.path.lexists(path):
        return None
    try:
        data = json.loads(read_output(path, MAX_PROGRESS_BYTES), object_pairs_hook=_unique_json_keys,
                          parse_constant=_invalid_json_constant)
        if not isinstance(data, dict):
            raise ValueError
        return data
    except (ValueError, RecursionError):
        raise ProgressError("Invalid processing progress file.") from None


def _unique_json_keys(pairs):
    data = dict(pairs)
    if len(pairs) != len(data):
        raise ValueError("Duplicate progress field.")
    return data


def _invalid_json_constant(_constant):
    raise ValueError("Non-finite progress value.")


def build_baseline_progress(
    *,
    input_pdf: Path,
    input_sha256: str,
    total_pages: int,
    extractor_version: str,
    config: ExtractionConfig,
    config_hash: str,
    run_id: str,
    started_at: datetime,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "extractor_version": extractor_version,
        "input_file": str(input_pdf.resolve()),
        "input_file_name": input_pdf.name,
        "input_sha256": input_sha256,
        "total_pages": total_pages,
        "pipeline": {
            "text_provider": config.text_provider,
            "ocr_provider": config.ocr_provider,
            "fallback_provider": config.fallback_provider,
        },
        "config_hash": config_hash,
        "config_used": config.to_dict(),
        "run_id": run_id,
        "started_at": started_at.isoformat(),
        "updated_at": started_at.isoformat(),
        "completed_at": None,
        "status": "running",
        "last_completed_page": 0,
        "failed_pages": [],
        "pages": {},
    }


def progress_matches(
    progress: dict[str, Any],
    *,
    input_pdf: Path,
    input_sha256: str,
    total_pages: int,
    config_hash: str,
    extractor_version: str,
) -> bool:
    return (
        progress.get("input_file") == str(input_pdf.resolve())
        and progress.get("input_sha256") == input_sha256
        and progress.get("total_pages") == total_pages
        and progress.get("config_hash") == config_hash
        and progress.get("extractor_version") == extractor_version
        and progress.get("schema_version") == SCHEMA_VERSION
    )


def page_progress_record(page: PageExtractionResult, payload: bytes) -> dict[str, Any]:
    return {
        "status": page.status,
        "characters": page.characters,
        "duration_seconds": page.duration_seconds,
        **artifact_record(page.output_file, payload),
        "processed_at": utc_now().isoformat(),
        "final_provider": page.final_provider,
        "fallback_used": page.fallback_used,
        "attempts": [attempt.to_dict() for attempt in page.attempts],
        "layout_artifacts": [artifact.to_dict() for artifact in page.layout_artifacts],
        **({"error": page.error} if page.error else {}),
    }


def artifact_record(path: Path, payload: bytes) -> dict[str, Any]:
    return {"output_file": str(path), "output_bytes": len(payload),
            "output_sha256": hashlib.sha256(payload).hexdigest()}


def verify_artifact(path: Path, record: dict[str, Any], limit: int = MAX_MARKDOWN_BYTES) -> bytes:
    size, digest = record.get("output_bytes"), record.get("output_sha256")
    if record.get("output_file") != str(path) or type(size) is not int or not 0 < size <= limit:
        raise ProgressError("Invalid processing artifact path or size. Use a separate run.")
    payload = read_output(path, limit)
    if len(payload) != size or hashlib.sha256(payload).hexdigest() != digest:
        raise ProgressError("Processing artifact bytes do not match the checkpoint. Use a separate run.")
    return payload
