"""Command-line interface for document extraction."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

from .config import ExtractOptions
from .document import extract
from .exceptions import (
    ConfigurationError,
    DependencyMissingError,
    ExtractionError,
    InvalidInputError,
    UnsupportedCapabilityError,
)
from .providers.registry import provider_inventory


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _UsageError(message)


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="pagewise-extract", description="Extract document text.", allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    extraction = commands.add_parser("extract", help="Extract a document", allow_abbrev=False)
    extraction.add_argument("path", type=Path)
    extraction.add_argument("--profile", type=Path, help="Read explicit defaults from a JSON options file")
    extraction.add_argument("--provider", default=argparse.SUPPRESS, help="Provider ID")
    extraction.add_argument("--source-type", default=argparse.SUPPRESS, help="Input MIME type")
    extraction.add_argument("--ocr", choices=("never", "auto", "always"), default=argparse.SUPPRESS)
    _model_arguments(extraction)
    extraction.add_argument("--render-dpi", type=int, default=argparse.SUPPRESS)
    extraction.add_argument("--max-image-pixels", type=int, default=argparse.SUPPRESS)
    extraction.add_argument("--ocr-timeout", type=float, default=argparse.SUPPRESS)
    extraction.add_argument("--min-ocr-confidence", type=float, default=argparse.SUPPRESS)
    extraction.add_argument("--split", choices=("none", "auto", "manual"), default=argparse.SUPPRESS)
    extraction.add_argument("--rotation-degrees", type=int, default=argparse.SUPPRESS)
    extraction.add_argument("--pagewise", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    extraction.add_argument("--format", choices=("text", "json"), default="text")
    doctor = commands.add_parser("doctor", help="Show native and local OCR readiness", allow_abbrev=False)
    doctor.add_argument("--profile", type=Path)
    _model_arguments(doctor)
    models = commands.add_parser("models", help="Manage prepared OCR models", allow_abbrev=False)
    model_commands = models.add_subparsers(dest="model_command", required=True)
    _model_arguments(model_commands.add_parser("prepare", help="Download and verify selected models", allow_abbrev=False))
    return parser


def _model_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ocr-provider", default=argparse.SUPPRESS)
    parser.add_argument("--ocr-model", default=argparse.SUPPRESS)
    parser.add_argument("--language", default=argparse.SUPPRESS)
    parser.add_argument("--model-cache", type=Path, default=argparse.SUPPRESS)


def _json_requested(argv: list[str]) -> bool:
    if not argv or argv[0] != "extract":
        return False
    output_format = "text"
    for index, token in enumerate(argv[1:], start=1):
        if token == "--":
            break
        if token.startswith("--format="):
            output_format = token.partition("=")[2]
        elif token == "--format" and index + 1 < len(argv):
            output_format = argv[index + 1]
    return output_format == "json"


def _options(args: argparse.Namespace) -> ExtractOptions:
    profile = {}
    if getattr(args, "profile", None) is not None:
        try:
            # A profile contains settings only. Bound its size independently of source limits.
            with args.profile.open("rb") as stream:
                content = stream.read(64 * 1024 + 1)
            if len(content) > 64 * 1024:
                raise ValueError
            profile = json.loads(content.decode("utf-8"))
        except (OSError, ValueError, RecursionError):
            raise ConfigurationError("The selected profile must be a readable JSON options file.") from None
    option_names = (
        "provider", "source_type", "ocr", "pagewise", "ocr_provider", "ocr_model", "language",
        "model_cache", "render_dpi", "max_image_pixels", "ocr_timeout", "min_ocr_confidence",
    )
    overrides = {name: getattr(args, name) for name in option_names if hasattr(args, name)}
    if hasattr(args, "split") or hasattr(args, "rotation_degrees"):
        if not isinstance(profile, dict):
            raise ConfigurationError("An extraction profile must be an object.")
        selected = profile.get("preprocessing")
        if selected is not None and not isinstance(selected, dict):
            raise ConfigurationError("The preprocessing profile must be an object.")
        prep = dict(selected or {})
        if hasattr(args, "split"):
            prep["split"] = args.split
            if args.split != "manual":
                prep.pop("boxes", None)
        if hasattr(args, "rotation_degrees"):
            prep["rotation_degrees"] = args.rotation_degrees
        overrides["preprocessing"] = prep
    return ExtractOptions.from_profile(profile, **overrides)


def _error(code: str, message: str, exit_code: int, json_mode: bool) -> int:
    if json_mode:
        print(json.dumps({"schema_version": "1", "status": "error", "exit_code": exit_code,
                          "errors": [{"code": code, "message": message}]}))
    else:
        print(message, file=sys.stderr)
    return exit_code


@contextmanager
def _quiet_provider_output():
    stdout = sys.stdout
    stdout.flush()
    with open(os.devnull, "w", encoding="utf-8") as sink, os.fdopen(os.dup(1), "wb") as saved:
        os.set_inheritable(saved.fileno(), False)
        inheritable = os.get_inheritable(1)
        os.dup2(sink.fileno(), 1, inheritable=inheritable)
        try:
            # The Pagewise logger retains stderr. Suppress adapter writes to stdout,
            # including writes through the descriptor and inherited child stdout.
            with redirect_stdout(sink), redirect_stderr(sink):
                yield
        finally:
            try:
                stdout.flush()
            finally:
                os.dup2(saved.fileno(), 1, inheritable=inheritable)


def _doctor(options: ExtractOptions) -> int:
    from .providers.ocr_models import prepared_paths
    from .providers.rapidocr import check_runtime, runtime_versions

    inventory = provider_inventory()
    for name, status in inventory.items():
        print(f"{name}: {status}")
    try:
        rapidocr, runtime = runtime_versions()
    except DependencyMissingError as exc:
        print(f"rapidocr: OCR dependencies unavailable. {exc}")
    else:
        print(f"rapidocr: installed version {rapidocr}, ONNX Runtime {runtime}")
        try:
            check_runtime(options)
        except DependencyMissingError as exc:
            print(f"rapidocr: CPU runtime unavailable. {exc}")
        else:
            print("rapidocr: CPU runtime importable")
        try:
            prepared_paths(options)
        except DependencyMissingError as exc:
            print(f"rapidocr: {exc}")
        else:
            print(f"rapidocr: {options.ocr_model} prepared for {options.language}")
    return 0 if inventory["pdfium"].startswith("available") else 4


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    json_mode = _json_requested(argv)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "doctor":
            return _doctor(_options(args))
        if args.command == "models":
            from .providers.ocr_models import prepare_models
            from .providers.rapidocr import check_runtime

            options = _options(args)
            check_runtime(options)
            prepare_models(options)
            return 0
        json_mode = args.format == "json"
        logger = logging.Logger(__name__, level=logging.INFO)
        logger.addHandler(logging.StreamHandler(sys.stderr))
        options = _options(args)
        if json_mode:
            with _quiet_provider_output():
                result = extract(args.path, options=options, logger=logger)
        else:
            result = extract(args.path, options=options, logger=logger)
    except KeyboardInterrupt:
        return 130
    except _UsageError as exc:
        if not json_mode:
            parser.print_usage(sys.stderr)
        return _error("invalid_arguments", "Invalid arguments. See --help." if json_mode else str(exc), 2, json_mode)
    except InvalidInputError as exc:
        return _error("invalid_input", str(exc), 2, json_mode)
    except ConfigurationError as exc:
        return _error("invalid_configuration", str(exc), 2, json_mode)
    except DependencyMissingError as exc:
        return _error("dependency_missing", str(exc), 4, json_mode)
    except UnsupportedCapabilityError as exc:
        return _error("unsupported_capability", str(exc), 4, json_mode)
    except ExtractionError as exc:
        return _error("provider_failed", str(exc), 4, json_mode)

    if json_mode:
        print(json.dumps(result.to_dict()))
    else:
        if result.text.strip():
            print(result.text)
        if result.status != "ok":
            print(f"Extraction status: {result.status}", file=sys.stderr)
    return 0 if result.status == "ok" else 3


if __name__ == "__main__":
    raise SystemExit(main())
