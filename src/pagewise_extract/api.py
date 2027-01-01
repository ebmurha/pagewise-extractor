"""Page-wise PDF processing with caller-owned Markdown and progress."""

from __future__ import annotations

import json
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
    COMBINED_FILE_NAME, MAX_MARKDOWN_BYTES, PROGRESS_FILE_NAME, SCHEMA_VERSION, _plain_parents, artifact_record,
    atomic_write_file, atomic_write_json, build_baseline_progress, load_progress, page_progress_record,
    progress_matches, utc_now, verify_artifact,
)
from .providers.marker_ocr import MarkerOCRExtractor, marker_profile, read_marker_profile
from .providers.subprocesses import CommandFailure
from .providers.ollama_vision import OllamaFailure, OllamaModelChanged, OllamaVisionExtractor, valid_ollama_identity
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
    if config.marker_profile_path is not None:
        config._marker_profile_bytes = read_marker_profile(config.marker_profile_path)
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
        if config.text_provider == "pdfium" and config.ocr_provider != "marker" and not config.force_fallback:
            provider = PDFiumProvider()
            options = config.local_options()
            with provider.open_pages(content, options) as (document, total, deadline):
                def outcomes(report, selected, _pages):
                    capability = report.providers.get("rapidocr")
                    unavailable = capability is not None and not capability.available
                    effective = replace(options, ocr="never", preprocessing=None) if unavailable else options
                    provider.validate(effective)
                    for item in provider.iter_pages(document, total, effective, deadline, selected=selected):
                        yield _local_page(item, config, unavailable)

                return _persist(source, root, source_hash, total, config, explicit_run_id, identifier,
                                existing, outcomes, logger)
        total = get_total_pages(content)

        def outcomes(report, selected, pages):
            vision = None
            if config.fallback_enabled or config.force_fallback:
                digest = next((attempt.metadata["model_digest"] for page in pages.values()
                               for attempt in page.attempts if "model_digest" in attempt.metadata), None)
                vision = OllamaVisionExtractor(digest)
            return iter_physical_pages(
                total, lambda number: _legacy_page(content, number, total, config, report, vision), selected=selected,
            )

        return _persist(source, root, source_hash, total, config, explicit_run_id, identifier,
                        existing, outcomes, logger)


def get_total_pages(content: bytes) -> int:
    with _PDFIUM_LOCK, closing(open_pdf(content, ExtractOptions().max_pdf_pages)) as document:
        return len(document)


def _persist(source, root, source_hash, total, config, explicit_id, identifier, existing, outcomes, logger):
    config_hash = config.hash()
    progress_path = root / PROGRESS_FILE_NAME
    pages = {}
    if existing is not None:
        if not config.resume or not progress_matches(
            existing, input_pdf=source, input_sha256=source_hash, total_pages=total,
            config_hash=config_hash, extractor_version=EXTRACTOR_VERSION,
        ):
            raise ProgressError("Existing processing output does not match this run. Use a separate run.")
        started, completed, pages = _verify_checkpoint(existing, root, total, explicit_id, config)
        identifier = existing["run_id"]
        if existing["status"] == "ok":
            return ExtractionResult(
                source, root, progress_path, EXTRACTOR_VERSION, source_hash, total, list(pages.values()), [], "ok",
                identifier, SCHEMA_VERSION, started, completed, config_hash, config,
            )
    elif _directory_names(root) != {_LOCK_NAME}:
        raise ProgressError("The processing directory contains uncommitted or unrelated files.")

    selected = [number for number in range(1, total + 1) if number not in pages or pages[number].status == "failed"]
    committed = existing
    running = None
    failures = {number for number, page in pages.items() if page.status == "failed"}
    try:
        if selected:
            report = validate_environment(config)
            if report.has_fatal_errors:
                raise DependencyMissingError(report.summary)

        if existing is None:
            started = utc_now()
            running = build_baseline_progress(
                input_pdf=source, input_sha256=source_hash, total_pages=total, extractor_version=EXTRACTOR_VERSION,
                config=config, config_hash=config_hash, run_id=identifier, started_at=started,
            )
        else:
            running = {**existing, "status": "running", "completed_at": None}
        atomic_write_json(progress_path, running, identifier)
        committed = running

        results = outcomes(report, selected, pages) if selected else ()
        for page in results:
            previous = committed["pages"].get(str(page.number))
            result, payload = _commit_page(root, config, page, previous)
            pages[page.number] = result
            if result.status == "failed":
                failures.add(page.number)
            else:
                failures.discard(page.number)
            records = {**committed["pages"], str(result.page_number): page_progress_record(result, payload)}
            checkpoint = {
                **committed, "last_completed_page": max(committed["last_completed_page"], result.page_number),
                "failed_pages": sorted(failures), "pages": {key: records[key] for key in sorted(records, key=int)},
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

        status = _recorded_status(total, len(pages), len(failures))
        final = {**committed, "status": status}
        if config.combined_markdown:
            final["combined_markdown"] = _publish_combined(root, total, committed)
        completed = utc_now()
        final["completed_at"] = completed.isoformat()
        atomic_write_json(progress_path, final, identifier)
    except OllamaModelChanged:
        if existing is not None and committed is running:
            atomic_write_json(progress_path, existing, identifier, refresh_timestamp=False)
        raise
    except KeyboardInterrupt:
        try:
            # A write can publish successfully before control returns here.
            published = load_progress(progress_path)
            if published is not None and published.get("run_id") == identifier and published.get("status") == "running":
                atomic_write_json(progress_path, {**published, "status": "interrupted"}, identifier)
        except (Exception, KeyboardInterrupt):
            pass
        raise

    return ExtractionResult(
        source, root, progress_path, EXTRACTOR_VERSION, source_hash, total, [pages[n] for n in sorted(pages)],
        sorted(failures), status, identifier, SCHEMA_VERSION, started, completed, config_hash, config,
    )


def _recorded_status(total, recorded, failed):
    if recorded == total and not failed:
        return "ok"
    return "partial_failure" if recorded > failed else "failed"


def _commit_page(root, config, page, previous):
    path = root / page_filename(page.number)
    body = (_failure_body(page.number, page.error) if page.error else
            _page_body(page.number, page.text, page.artifacts))
    if config.text_provider == "pdfium" or (page.attempts and page.attempts[-1].provider in ("marker", "ollama")):
        body = _inert_source_markup(body)
    try:
        payload = body.encode("utf-8")
    except UnicodeError:
        raise ProgressError("Page Markdown contains invalid Unicode.") from None
    if previous is not None:
        if previous["status"] != "failed":
            raise ProgressError("Refusing to replace a successful page artifact.")
    atomic_write_file(path, payload, MAX_MARKDOWN_BYTES, replace=previous is not None, expected=previous)
    result = PageExtractionResult(
        page.number, page.status, path, page.characters, page.duration,
        page.attempts[-1].provider if page.status != "failed" and page.attempts else None,
        any(attempt.provider == "ollama" and attempt.status != "skipped" for attempt in page.attempts),
        page.attempts, page.artifacts, page.error,
    )
    return result, payload


def _publish_combined(root, total, committed):
    path = root / COMBINED_FILE_NAME
    payload = bytearray()
    for number in range(1, total + 1):
        record = committed["pages"].get(str(number))
        body = (verify_artifact(root / page_filename(number), record) if record is not None else
                _page_body(number, "_Page not attempted._", ()).encode("utf-8"))
        body = body.rstrip(b"\r\n")
        if len(payload) + len(body) + 1 + bool(payload) > MAX_MARKDOWN_BYTES:
            raise ProgressError("Combined Markdown exceeds its file size limit.")
        if payload:
            payload.extend(b"\n")
        payload.extend(body)
        payload.extend(b"\n")
    previous = committed.get("combined_markdown")
    atomic_write_file(path, payload, MAX_MARKDOWN_BYTES, replace=previous is not None, expected=previous)
    return artifact_record(path, payload)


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


def _legacy_page(source, number, total, config, report, vision):
    start = time.perf_counter()
    attempts = []
    try:
        final = _extract_page_with_providers(source, number, total, config, attempts, report.providers, vision)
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


def _legacy_steps(config):
    if config.force_fallback:
        return [(OllamaVisionExtractor, "ollama_ok")]
    steps = []
    if not config.force_ocr:
        steps.append((PyMuPDFTextExtractor, "text_ok"))
    if config.ocr_provider == "marker":
        steps.append((MarkerOCRExtractor, "marker_ok"))
    if config.fallback_enabled:
        steps.append((OllamaVisionExtractor, "ollama_ok"))
    return steps


def _extract_page_with_providers(source, number, total, config, attempts, available, vision):
    if config.force_fallback:
        for name in (config.text_provider, config.ocr_provider):
            if name is not None:
                attempts.append(ProviderAttempt(name, "skipped", error="force_fallback"))
    for factory, accepted in _legacy_steps(config):
        provider = vision if factory is OllamaVisionExtractor else factory()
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
    except OllamaModelChanged:
        raise
    except Exception as exc:
        command_failure = provider.name == "marker" and isinstance(exc, CommandFailure)
        vision_failure = provider.name == "ollama" and isinstance(exc, OllamaFailure)
        version, metadata = _vision_attempt_identity(provider.provenance) if vision_failure else (None, {})
        attempts.append(ProviderAttempt(
            provider.name, "failed", duration_seconds=round(time.perf_counter() - start, 3),
            error=f"{provider.name} failed for page {number}.",
            version=marker_profile(config).version if command_failure else version, metadata=metadata,
            reasons=[exc.reason if command_failure or vision_failure else "provider_execution_failed"],
        ))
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
    version = None
    metadata = {}
    if provider.name == "marker" and isinstance(result.metadata, dict):
        actual_version = result.metadata.get("provider_version")
        if actual_version == marker_profile(config).version:
            version = actual_version
    elif provider.name == "pymupdf" and isinstance(result.metadata, dict):
        actual_version = result.metadata.get("provider_version")
        if isinstance(actual_version, str) and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2,3}", actual_version):
            version = actual_version
    elif provider.name == "ollama" and isinstance(result.metadata, dict):
        version, metadata = _vision_attempt_identity(result.metadata)
    attempts.append(ProviderAttempt(
        provider.name, "ok" if ok else "low_quality", version=version,
        characters=result.characters if type(result.characters) is int and result.characters >= 0 else 0,
        duration_seconds=round(time.perf_counter() - start, 3), metadata={**metadata, "provider_status": status},
        reasons=reasons,
    ))
    return result if ok else None


def _vision_attempt_identity(metadata):
    version = metadata.get("server_version")
    if not valid_ollama_identity(version, metadata.get("model_digest")) or not isinstance(metadata.get("model"), str):
        return None, {}
    return version, {key: metadata[key] for key in ("model", "model_digest")}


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


def _verify_checkpoint(progress, root, total, explicit_id, config):
    try:
        run_id = _validated_run_id(progress["run_id"])
        if explicit_id is not None and run_id != explicit_id:
            raise ValueError
        if json.dumps(progress["config_used"], sort_keys=True) != json.dumps(config.to_dict(), sort_keys=True):
            raise ValueError
        pipeline = {name: getattr(config, name) for name in ("text_provider", "ocr_provider", "fallback_provider")}
        if progress["pipeline"] != pipeline or progress["input_file_name"] != Path(progress["input_file"]).name:
            raise ValueError
        status = progress["status"]
        if type(progress["total_pages"]) is not int or status not in (
            "ok", "partial_failure", "failed", "running", "interrupted",
        ):
            raise ValueError
        finalized = status in ("ok", "partial_failure", "failed")
        started, updated = _datetime(progress["started_at"]), _datetime(progress["updated_at"])
        completed = _datetime(progress["completed_at"]) if finalized else None
        if started > updated or (finalized and not started <= completed <= updated):
            raise ValueError
        if not finalized and progress["completed_at"] is not None:
            raise ValueError
        records = progress["pages"]
        valid_keys = {str(n) for n in range(1, total + 1)}
        if not isinstance(records, dict) or len(records) > total or not records.keys() <= valid_keys:
            raise ValueError
        selected = sorted(map(int, records))
        high_water = progress["last_completed_page"]
        if (type(high_water) is not int or not 0 <= high_water <= total
                or selected != list(range(1, high_water + 1))):
            raise ValueError
        expected_files = {_LOCK_NAME, PROGRESS_FILE_NAME, *(page_filename(n) for n in selected)}
        if "combined_markdown" in progress:
            if not config.combined_markdown or not isinstance(progress["combined_markdown"], dict):
                raise ValueError
            verify_artifact(root / COMBINED_FILE_NAME, progress["combined_markdown"])
            expected_files.add(COMBINED_FILE_NAME)
        elif config.combined_markdown and finalized:
            raise ValueError
        if _directory_names(root) != expected_files:
            raise ValueError
        pages = {number: _restore_page(number, records[str(number)], root, started, completed or updated, config)
                 for number in selected}
        digests = {attempt.metadata["model_digest"] for page in pages.values()
                   for attempt in page.attempts if "model_digest" in attempt.metadata}
        if len(digests) > 1:
            raise ValueError
        failures = [number for number, page in pages.items() if page.status == "failed"]
        failed_pages = progress["failed_pages"]
        if (not isinstance(failed_pages, list) or any(type(n) is not int for n in failed_pages)
                or failed_pages != failures or (finalized and (
                    not pages or _recorded_status(total, len(pages), len(failures)) != status
                ))):
            raise ValueError
        return started, completed, pages
    except (KeyError, TypeError, ValueError, OverflowError, OSError, ConfigurationError, ProviderError):
        raise ProgressError("Existing processing output is incomplete or invalid. Use a separate run.") from None


def _restore_page(number, record, root, started, updated, config):
    path = root / page_filename(number)
    if (not isinstance(record, dict) or record["status"] not in (*_ACCEPTED, "failed")
            or type(record["characters"]) is not int or record["characters"] < 0
            or type(record["duration_seconds"]) not in (int, float) or not 0 <= record["duration_seconds"] < 1e9
            or type(record["fallback_used"]) is not bool or not started <= _datetime(record["processed_at"]) <= updated):
        raise ValueError
    verify_artifact(path, record)
    records = record["attempts"]
    if not isinstance(records, list) or not 1 <= len(records) <= 5:
        raise ValueError
    attempts = [ProviderAttempt(**item) for item in records]
    if (any(not _valid_attempt(item, number, config) for item in attempts) or not _ordered_attempts(attempts, config)
            or record["fallback_used"] != any(a.provider == "ollama" and a.status != "skipped" for a in attempts)):
        raise ValueError
    layout = record["layout_artifacts"]
    if not isinstance(layout, list) or len(layout) > 10_000:
        raise ValueError
    error = record.get("error")
    if record["status"] == "failed":
        if (record["final_provider"] is not None or record["characters"] or layout
                or attempts[-1].status not in ("failed", "low_quality", "quality_unresolved")
                or error is None or error not in (
                    attempts[-1].error, "No provider produced usable output for this page.",
                    f"No provider produced usable output for page {number}.",
                )):
            raise ValueError
    elif (record["final_provider"] != attempts[-1].provider or attempts[-1].status not in ("ok", "blank")
            or error is not None):
        raise ValueError
    artifacts = normalize_layout([LayoutArtifact(**item) for item in layout],
                                 [PageReference(number, 0, 0, "ok")], "", structured=False)
    return PageExtractionResult(number, record["status"], path, record["characters"], record["duration_seconds"],
                                record["final_provider"], record["fallback_used"], attempts, artifacts, error)


def _valid_attempt(item, number, config):
    if not isinstance(item.metadata, dict):
        return False
    identity = item.metadata.keys() - {"provider_status"}
    if identity and (item.provider != "ollama" or identity != {"model", "model_digest"}
                     or item.metadata["model"] != config.local_ollama_model()
                     or not valid_ollama_identity(item.version, item.metadata["model_digest"])):
        return False
    return (
        item.provider in _PROVIDERS and item.status in ("ok", "blank", "skipped", "low_quality", "failed",
                                                         "quality_unresolved")
        and type(item.characters) is int and item.characters >= 0
        and (item.duration_seconds is None or type(item.duration_seconds) in (int, float)
             and 0 <= item.duration_seconds < 1e9)
        and item.error in (None, "force_fallback", f"{item.provider} is unavailable.",
                           "RapidOCR is unavailable.", f"{item.provider} failed for page {number}.",
                           f"{item.provider} returned an invalid result.")
        and (item.metadata.get("provider_status") is None or isinstance(item.metadata["provider_status"], str)
             and re.fullmatch(r"[a-z_]{1,40}", item.metadata["provider_status"]))
        and (item.page_number is None or type(item.page_number) is int and item.page_number == number)
        and (item.version is None or isinstance(item.version, str) and len(item.version) <= 80)
        and isinstance(item.reasons, list) and len(item.reasons) <= 32
        and all(isinstance(reason, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", reason) for reason in item.reasons)
        and (item.confidence is None or type(item.confidence) in (int, float)
             and math.isfinite(item.confidence) and 0 <= item.confidence <= 1)
    )


def _ordered_attempts(attempts, config):
    names = tuple(item.provider for item in attempts)
    if any(item.status in ("ok", "blank") for item in attempts[:-1]):
        return False
    if config.force_fallback:
        skipped = tuple(name for name in (config.text_provider, config.ocr_provider) if name is not None)
        return names == (*skipped, "ollama") and all(item.status == "skipped" for item in attempts[:-1])
    if config.text_provider == "pdfium" and config.ocr_provider != "marker":
        if names == ("pdfium",):
            return not config.force_ocr or attempts[-1].status == "failed"
        if config.ocr_provider != "rapidocr":
            return False
        return names == (("rapidocr",) if config.force_ocr else ("pdfium", "rapidocr"))
    steps = tuple(factory.name for factory, _ in _legacy_steps(config))
    return names == steps[:len(names)] and all(item.status != "skipped" for item in attempts)
