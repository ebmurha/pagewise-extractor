"""Page-wise PDF processing with caller-owned Markdown and progress."""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path

from . import __version__ as EXTRACTOR_VERSION
from .config import ExtractOptions, ExtractionConfig
from .document import _read_source, compute_sha256
from .environment import validate_environment
from .exceptions import (
    ConfigurationError, ConcurrencyError, DependencyMissingError, InvalidInputError, PageExtractionError, ProgressError,
    ProviderError,
)
from .layout import normalize_layout
from .markdown import _failure_body, _inert_source_markup, _page_body, page_filename
from .models import ExtractionResult, LayoutArtifact, PageExtractionResult, PageReference, ProviderAttempt, ProviderResult
from .progress import (
    MAX_MARKDOWN_BYTES, PROGRESS_FILE_NAME, SCHEMA_VERSION, _plain_parents, atomic_write_file, atomic_write_json,
    build_baseline_progress, load_progress, page_progress_record, progress_matches, read_output, utc_now,
)
from .providers.marker_ocr import MarkerOCRExtractor
from .providers.ollama_vision import OllamaVisionExtractor
from .providers.pdfium import PDFiumProvider, _PDFIUM_LOCK, check_pdfium, iter_physical_pages, open_pdf
from .providers.pymupdf_text import PyMuPDFTextExtractor

_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_RESERVED = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", re.IGNORECASE)
_LOCK_NAME = ".pagewise-extractor.lock"
_PROVIDERS = ("pdfium", "rapidocr", "pymupdf", "marker", "ollama")
_ACCEPTED = ("ok", "fallback_ok", "low_text_warning")


@dataclass(slots=True)
class _Page:
    number: int
    status: str
    text: str
    characters: int
    duration: float
    attempts: list[ProviderAttempt]
    artifacts: list[LayoutArtifact]
    error: str | None = None


def process_pdf(
    input_pdf: Path,
    output_root: Path,
    *,
    config: ExtractionConfig | None = None,
    run_id: str | None = None,
    logger: logging.Logger | None = None,
) -> ExtractionResult:
    """Process physical pages and checkpoint each completed Markdown file."""
    config = ExtractionConfig() if config is None else config
    if not isinstance(config, ExtractionConfig):
        raise ConfigurationError("config must be an ExtractionConfig.")
    config = replace(config)
    config.validate()
    explicit_run_id = _validated_run_id(run_id) if run_id is not None else None
    try:
        source = Path(input_pdf).expanduser().resolve()
    except (TypeError, ValueError, OSError, RuntimeError):
        raise InvalidInputError("Specify a readable local PDF path.") from None
    if source.suffix.lower() != ".pdf":
        raise InvalidInputError("The processing input must be a PDF file.")
    content = _read_source(source, ExtractOptions().max_input_bytes)
    if not check_pdfium().available:
        raise DependencyMissingError("Install pypdfium2 to process PDFs.")
    source_hash = compute_sha256(content)
    identifier = explicit_run_id or uuid.uuid4().hex
    root = _output_directory(output_root, source_hash, identifier if config.separate_runs else None)
    logger = logger if logger is not None else logging.getLogger(__name__)

    with _run_lock(root):
        existing = load_progress(root / PROGRESS_FILE_NAME)
        if config.text_provider == "pdfium":
            provider = PDFiumProvider()
            options = config.local_options()
            with provider.open_pages(content, options) as (document, total, deadline):
                def outcomes(report):
                    capability = report.providers.get("rapidocr")
                    unavailable = capability is not None and not capability.available
                    effective = replace(options, ocr="never", preprocessing=None) if unavailable else options
                    provider.validate(effective)
                    for item in provider.iter_pages(document, total, effective, deadline):
                        yield _local_page(item, config, unavailable)

                return _persist(source, root, source_hash, total, config, explicit_run_id, identifier,
                                existing, outcomes, logger)
        total = get_total_pages(content)

        def outcomes(report):
            return iter_physical_pages(total, lambda number: _legacy_page(source, number, total, config, report))

        return _persist(source, root, source_hash, total, config, explicit_run_id, identifier,
                        existing, outcomes, logger)


def get_total_pages(content: bytes) -> int:
    with _PDFIUM_LOCK, closing(open_pdf(content, ExtractOptions().max_pdf_pages)) as document:
        return len(document)


def _persist(source, root, source_hash, total, config, explicit_id, identifier, existing, outcomes, logger):
    config_hash = config.hash()
    progress_path = root / PROGRESS_FILE_NAME
    if existing is not None:
        if not config.resume or not progress_matches(
            existing, input_pdf=source, input_sha256=source_hash, total_pages=total,
            config_hash=config_hash, extractor_version=EXTRACTOR_VERSION,
        ) or existing.get("config_used") != config.to_dict():
            raise ProgressError("Existing processing output does not match this run.")
        started, completed, pages = _verify_complete(existing, root, total, explicit_id)
        return ExtractionResult(
            source, root, progress_path, EXTRACTOR_VERSION, source_hash, total, pages, [], "ok",
            existing["run_id"], SCHEMA_VERSION, started, completed, config_hash, config,
        )
    if _directory_names(root) != {_LOCK_NAME}:
        raise ProgressError("The processing directory contains uncommitted or unrelated files.")
    report = validate_environment(config)
    if report.has_fatal_errors:
        raise DependencyMissingError(report.summary)

    started = utc_now()
    progress = build_baseline_progress(
        input_pdf=source, input_sha256=source_hash, total_pages=total, extractor_version=EXTRACTOR_VERSION,
        config=config, config_hash=config_hash, run_id=identifier, started_at=started,
    )
    committed = None
    pages = []
    failures = []
    try:
        atomic_write_json(progress_path, progress, identifier)
        committed = progress
        for page in outcomes(report):
            path = root / page_filename(page.number)
            body = (_failure_body(page.number, page.error) if page.error else
                    _page_body(page.number, page.text, page.artifacts))
            if config.text_provider == "pdfium":
                body = _inert_source_markup(body)
            try:
                payload = body.encode("utf-8")
            except UnicodeError:
                raise ProgressError("Page Markdown contains invalid Unicode.") from None
            atomic_write_file(path, payload, MAX_MARKDOWN_BYTES)
            result = PageExtractionResult(
                page.number, page.status, path, page.characters, page.duration,
                page.attempts[-1].provider if page.status != "failed" and page.attempts else None,
                any(attempt.provider == "ollama" and attempt.status != "skipped" for attempt in page.attempts),
                page.attempts, page.artifacts, page.error,
            )
            pages.append(result)
            if result.status == "failed":
                failures.append(result.page_number)
            checkpoint = {
                **committed, "last_completed_page": result.page_number, "failed_pages": failures.copy(),
                "pages": {**committed["pages"], str(result.page_number): page_progress_record(result, payload)},
            }
            atomic_write_json(progress_path, checkpoint, identifier)
            committed = checkpoint
            logger.log(
                logging.ERROR if result.status == "failed" else logging.INFO,
                "page %d/%d processing %s", result.page_number, total, result.status,
                extra={"page": result.page_number, "provider": result.final_provider, "status": result.status,
                       "duration_seconds": result.duration_seconds, "characters": result.characters},
            )
            if config.fail_fast and result.status == "failed":
                break
        completed = utc_now()
        status = "ok" if not failures and len(pages) == total else (
            "partial_failure" if len(pages) > len(failures) else "failed"
        )
        atomic_write_json(progress_path, {**committed, "completed_at": completed.isoformat(), "status": status},
                          identifier)
    except KeyboardInterrupt:
        if committed is not None:
            try:
                atomic_write_json(progress_path, {**committed, "status": "interrupted"}, identifier)
            except (Exception, KeyboardInterrupt):
                pass
        raise

    return ExtractionResult(
        source, root, progress_path, EXTRACTOR_VERSION, source_hash, total, pages, failures, status,
        identifier, SCHEMA_VERSION, started, completed, config_hash, config,
    )


def _local_page(item, config, unavailable):
    attempts = item.attempts
    if not attempts:
        attempts = [ProviderAttempt("pdfium", item.status, characters=len(item.text), page_number=item.number,
                                    reasons=item.reasons, duration_seconds=item.duration,
                                    version=PDFiumProvider().version)]
    else:
        attempts[-1].characters = len(item.text)
    if unavailable and item.status not in ("ok", "blank"):
        attempts.append(ProviderAttempt("rapidocr", "failed", page_number=item.number,
                                        reasons=["provider_unavailable"], error="RapidOCR is unavailable."))
    final = attempts[-1]
    ocr_short = final.provider == "rapidocr" and item.status == "ok" and len(item.text) < config.min_ocr_chars
    if ocr_short:
        final.status = "quality_unresolved"
        final.reasons = [*final.reasons, "below_minimum_ocr_characters"]
    if ocr_short or item.status not in ("ok", "blank"):
        return _Page(item.number, "failed", "", 0, item.duration, attempts, [],
                     "No provider produced usable output for this page.")
    if item.status == "blank":
        return _Page(item.number, "ok", "_Blank page._", 0, item.duration, attempts,
                     [LayoutArtifact("blank_page", item.number)])
    artifacts = [
        LayoutArtifact("logical_page", item.number, region.geometry.bbox, metadata={
            **asdict(region.geometry), "status": region.status, "reasons": region.reasons,
            "start": region.start, "end": region.end,
        })
        for region in item.regions
    ]
    artifacts = normalize_layout(artifacts, [PageReference(item.number, 0, 0, "ok")],
                                 item.text, structured=False)
    status = "low_text_warning" if any(attempt.status == "quality_unresolved" for attempt in attempts[:-1]) else "ok"
    return _Page(item.number, status, item.text, len(item.text), item.duration, attempts, artifacts)


def _legacy_page(source, number, total, config, report):
    start = time.perf_counter()
    attempts = []
    try:
        final = _extract_page_with_providers(source, number, total, config, attempts, report.providers)
        if attempts[-1].provider == "ollama":
            status = "fallback_ok"
        elif any(item.status == "low_quality" for item in attempts[:-1]):
            status = "low_text_warning"
        else:
            status = "ok"
        artifacts = normalize_layout(final.layout_artifacts, [PageReference(number, 0, 0, "ok")],
                                     final.text, structured=False)
        return _Page(number, status, final.text, final.characters, round(time.perf_counter() - start, 3),
                     attempts, artifacts)
    except PageExtractionError as exc:
        return _Page(number, "failed", "", 0, round(time.perf_counter() - start, 3), attempts, [], str(exc))


def _extract_page_with_providers(source, number, total, config, attempts, available):
    if config.force_fallback:
        for name in (config.text_provider, config.ocr_provider):
            if name is not None:
                attempts.append(ProviderAttempt(name, "skipped", error="force_fallback"))
        routes = [(OllamaVisionExtractor, "ollama_ok")]
    else:
        routes = []
        if not config.force_ocr:
            routes.append((PyMuPDFTextExtractor, "text_ok"))
        if config.ocr_provider == "marker":
            routes.append((MarkerOCRExtractor, "marker_ok"))
        if config.fallback_enabled:
            routes.append((OllamaVisionExtractor, "ollama_ok"))
    for factory, accepted in routes:
        provider = factory()
        capability = available.get(provider.name)
        if capability is not None and not capability.available:
            attempts.append(ProviderAttempt(provider.name, "failed", error=f"{provider.name} is unavailable.",
                                            reasons=["provider_unavailable"]))
            continue
        result = _run_provider(provider, source, number, total, config, attempts, accepted)
        if result is not None:
            return result
    if attempts and attempts[-1].error and attempts[-1].status == "failed":
        message = attempts[-1].error
    else:
        message = f"No provider produced usable output for page {number}."
    raise PageExtractionError(message, attempts)


def _run_provider(provider, source, number, total, config, attempts, accepted):
    start = time.perf_counter()
    try:
        result = provider.extract_page(source, number, total, config)
    except Exception:
        attempts.append(ProviderAttempt(provider.name, "failed", duration_seconds=round(time.perf_counter() - start, 3),
                                        error=f"{provider.name} failed for page {number}.",
                                        reasons=["provider_execution_failed"]))
        return None
    ok = (isinstance(result, ProviderResult) and isinstance(result.text, str)
          and type(result.characters) is int and result.characters >= 0 and result.status == accepted
          and bool(result.text.strip()))
    if not isinstance(result, ProviderResult):
        attempts.append(ProviderAttempt(provider.name, "failed", error=f"{provider.name} returned an invalid result.",
                                        reasons=["invalid_provider_result"]))
        return None
    status = result.status if isinstance(result.status, str) and re.fullmatch(r"[a-z_]{1,40}", result.status) else None
    reasons = result.metadata.get("quality_reasons", []) if isinstance(result.metadata, dict) else []
    if not isinstance(reasons, list):
        reasons = []
    reasons = [reason for reason in reasons[:32] if isinstance(reason, str)
               and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", reason)]
    attempts.append(ProviderAttempt(
        provider.name, "ok" if ok else "low_quality",
        characters=result.characters if type(result.characters) is int and result.characters >= 0 else 0,
        duration_seconds=round(time.perf_counter() - start, 3), metadata={"provider_status": status}, reasons=reasons,
    ))
    return result if ok else None


def _validated_run_id(run_id):
    if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or _RESERVED.fullmatch(run_id):
        raise ConfigurationError("run_id must be a portable ASCII filename segment.")
    return run_id


def _output_directory(output_root, source_hash, run_id):
    try:
        root = Path(output_root).expanduser()
        if ".." in root.parts or "\0" in str(root):
            raise ValueError
        root = root.absolute() / source_hash
        target = root / run_id if run_id is not None else root
        for path in (*reversed(target.parents), target):
            if not os.path.lexists(path):
                path.mkdir(exist_ok=True)
            _plain_parents(path)
        return target.resolve(strict=True)
    except (TypeError, ValueError, OSError, RuntimeError):
        raise ProgressError("Choose a processing directory with plain, writable parent directories.") from None


@contextmanager
def _run_lock(root):
    path = root / _LOCK_NAME
    try:
        _plain_parents(root)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        raise ConcurrencyError("Extraction output is already locked.") from None
    except OSError:
        raise ProgressError("Unable to lock the processing directory.") from None
    try:
        identity = os.fstat(fd)
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        yield
    finally:
        try:
            if os.path.samestat(identity, path.lstat()):
                path.unlink()
        except OSError:
            pass


def _datetime(value):
    date = datetime.fromisoformat(value)
    if date.tzinfo is None:
        raise ValueError
    return date


def _directory_names(root):
    try:
        _plain_parents(root)
        return {path.name for path in root.iterdir()}
    except OSError:
        raise ProgressError("Unable to inspect the processing directory.") from None


def _verify_complete(progress, root, total, explicit_id):
    try:
        run_id = _validated_run_id(progress.get("run_id"))
        if explicit_id is not None and run_id != explicit_id:
            raise ValueError
        if (type(progress.get("total_pages")) is not int or type(progress.get("last_completed_page")) is not int
                or progress.get("status") != "ok" or progress.get("last_completed_page") != total
                or progress.get("failed_pages") != []):
            raise ValueError
        started, completed = _datetime(progress["started_at"]), _datetime(progress["completed_at"])
        if not started <= completed <= _datetime(progress["updated_at"]):
            raise ValueError
        records = progress["pages"]
        if not isinstance(records, dict) or set(records) != {str(n) for n in range(1, total + 1)}:
            raise ValueError
        expected_files = {_LOCK_NAME, PROGRESS_FILE_NAME, *(page_filename(n) for n in range(1, total + 1))}
        if _directory_names(root) != expected_files:
            raise ValueError
        pages = [_restore_page(n, records[str(n)], root, started) for n in range(1, total + 1)]
        return started, completed, pages
    except (KeyError, TypeError, ValueError, OverflowError, OSError, ConfigurationError, ProviderError):
        raise ProgressError("Existing processing output is incomplete or invalid. Use a separate run.") from None


def _restore_page(number, record, root, started):
    path = root / page_filename(number)
    if (not isinstance(record, dict) or record["output_file"] != str(path) or record["status"] not in _ACCEPTED
            or type(record["characters"]) is not int or record["characters"] < 0
            or type(record["duration_seconds"]) not in (int, float) or not 0 <= record["duration_seconds"] < 1e9
            or type(record["fallback_used"]) is not bool or record["final_provider"] not in _PROVIDERS
            or record.get("error") is not None or _datetime(record["processed_at"]) < started):
        raise ValueError
    size, digest = record["output_bytes"], record["output_sha256"]
    if (type(size) is not int or not 0 < size <= MAX_MARKDOWN_BYTES or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        raise ValueError
    payload = read_output(path, MAX_MARKDOWN_BYTES)
    if len(payload) != size or hashlib.sha256(payload).hexdigest() != digest:
        raise ValueError
    records = record["attempts"]
    if not isinstance(records, list) or not 1 <= len(records) <= 5:
        raise ValueError
    attempts = [ProviderAttempt(**item) for item in records]
    if any(not _valid_attempt(item, number) for item in attempts) or attempts[-1].provider != record["final_provider"]:
        raise ValueError
    layout = record["layout_artifacts"]
    if not isinstance(layout, list) or len(layout) > 10_000:
        raise ValueError
    artifacts = normalize_layout([LayoutArtifact(**item) for item in layout],
                                 [PageReference(number, 0, 0, "ok")], "", structured=False)
    return PageExtractionResult(number, record["status"], path, record["characters"], record["duration_seconds"],
                                record["final_provider"], record["fallback_used"], attempts, artifacts)


def _valid_attempt(item, number):
    return (
        item.provider in _PROVIDERS and item.status in ("ok", "blank", "skipped", "low_quality", "failed",
                                                         "quality_unresolved")
        and type(item.characters) is int and item.characters >= 0
        and (item.duration_seconds is None or type(item.duration_seconds) in (int, float)
             and 0 <= item.duration_seconds < 1e9)
        and (item.error is None or isinstance(item.error, str) and len(item.error) <= 300)
        and isinstance(item.metadata, dict) and len(item.metadata) <= 16
        and (item.page_number is None or type(item.page_number) is int and item.page_number == number)
        and (item.version is None or isinstance(item.version, str) and len(item.version) <= 80)
        and isinstance(item.reasons, list) and len(item.reasons) <= 32
        and all(isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", reason) for reason in item.reasons)
        and (item.confidence is None or type(item.confidence) in (int, float)
             and math.isfinite(item.confidence) and 0 <= item.confidence <= 1)
    )
