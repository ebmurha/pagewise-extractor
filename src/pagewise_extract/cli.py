"""Command-line interface for document extraction."""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path

from .config import IMAGE_KINDS, ExtractOptions
from .document import extract
from .exceptions import (
    ConfigurationError,
    DependencyMissingError,
    ExtractionError,
    ExportError,
    ConcurrencyError,
    ProgressError,
    InvalidInputError,
    UnsupportedCapabilityError,
)
from .providers.registry import provider_inventory, resolve_provider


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
    _extraction_arguments(extraction)
    extraction.add_argument("--format", choices=("text", "json", "markdown"), default="text")
    _export_arguments(extraction)
    extraction.add_argument("--export-markdown", action="store_true")
    extraction.add_argument("--export-pages", action="store_true")
    images = commands.add_parser("images", help="Collect PDF images without extracting text", allow_abbrev=False)
    images.add_argument("path", type=Path)
    images.add_argument("--profile", type=Path)
    images.add_argument("--format", choices=("json",), default="json")
    _image_arguments(images, "--kind")
    _export_arguments(images)
    from .legacy_cli import add_processing_arguments

    processing = commands.add_parser("process", help="Process a PDF into durable page Markdown", allow_abbrev=False)
    add_processing_arguments(processing)
    processing.add_argument("--format", choices=("text", "json"), default="text")
    doctor = commands.add_parser("doctor", help="Show native and local OCR readiness", allow_abbrev=False)
    _extraction_arguments(doctor)
    inspect = commands.add_parser("inspect", help="Show effective extraction settings", allow_abbrev=False)
    _extraction_arguments(inspect)
    inspect.add_argument("--format", choices=("text", "json"), default="text")
    from .onboarding import add_setup_arguments

    setup = commands.add_parser("setup", help="Preview installation and setup", allow_abbrev=False)
    add_setup_arguments(setup)
    _model_arguments(setup)
    models = commands.add_parser("models", help="Manage prepared OCR models", allow_abbrev=False)
    model_commands = models.add_subparsers(dest="model_command", required=True)
    prepare = model_commands.add_parser("prepare", help="Download and verify selected models", allow_abbrev=False)
    prepare.add_argument("--profile", type=Path)
    _model_arguments(prepare)
    return parser


def _extraction_arguments(parser):
    parser.add_argument("--profile", type=Path, help="Read explicit defaults from a JSON options file")
    parser.add_argument("--provider", default=argparse.SUPPRESS, help="Provider ID")
    parser.add_argument("--capability", dest="capabilities", action="append", default=argparse.SUPPRESS,
                        help="Requested capability; repeat to request several")
    parser.add_argument("--source-type", default=argparse.SUPPRESS, help="Input MIME type")
    parser.add_argument("--ocr", choices=("never", "auto", "always"), default=argparse.SUPPRESS)
    _model_arguments(parser)
    for name in ("render-dpi", "max-image-pixels", "rotation-degrees"):
        parser.add_argument(f"--{name}", type=int, default=argparse.SUPPRESS)
    for name in ("ocr-timeout", "min-ocr-confidence"):
        parser.add_argument(f"--{name}", type=float, default=argparse.SUPPRESS)
    parser.add_argument("--split", choices=("none", "auto", "manual"), default=argparse.SUPPRESS)
    parser.add_argument("--pagewise", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    _image_arguments(parser, "--image-kind")


def _image_arguments(parser, kind_flag):
    parser.add_argument(kind_flag, dest="image_kinds", action="append", choices=IMAGE_KINDS, default=argparse.SUPPRESS)
    parser.add_argument("--image-page", dest="image_pages", type=int, action="append", default=argparse.SUPPRESS)
    parser.add_argument("--image-dpi", type=int, default=argparse.SUPPRESS)
    parser.add_argument("--decode-embedded", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    parser.add_argument("--prepared-regions", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    parser.add_argument("--inline-images", action="store_true")


def _export_arguments(parser):
    parser.add_argument("--export-dir", type=Path)
    parser.add_argument("--export-images", action="store_true")


def _model_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ocr-provider", default=argparse.SUPPRESS)
    parser.add_argument("--ocr-model", default=argparse.SUPPRESS)
    parser.add_argument("--language", default=argparse.SUPPRESS)
    parser.add_argument("--model-cache", type=Path, default=argparse.SUPPRESS)


def _json_requested(argv: list[str]) -> bool:
    if argv and argv[0] == "images":
        return True
    if not argv or argv[0] not in ("extract", "process", "inspect", "setup"):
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
        "provider", "capabilities", "source_type", "ocr", "pagewise", "ocr_provider", "ocr_model", "language",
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
    image_names = {"image_kinds": "kinds", "image_pages": "pages", "image_dpi": "render_dpi",
                   "decode_embedded": "decode_embedded", "prepared_regions": "prepared_regions"}
    image_settings = {name: getattr(args, flag) for flag, name in image_names.items() if hasattr(args, flag)}
    if image_settings:
        if not isinstance(profile, dict):
            raise ConfigurationError("An extraction profile must be an object.")
        selected = profile.get("image_options")
        if selected is not None and not isinstance(selected, dict):
            raise ConfigurationError("The image profile must be an object.")
        overrides["image_options"] = dict(selected or {}) | image_settings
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


def _doctor(options: ExtractOptions, *, selected: bool) -> int:
    inventory = provider_inventory()
    for name, status in inventory.items():
        print(f"{name}: {status}")
    if selected:
        from .preprocessing import require_preprocessing

        if options.preprocessing is not None:
            require_preprocessing()
        resolve_provider(options, None)
        print(f"{options.provider}: ready for the selected settings")
        return 0
    from .providers.rapidocr import runtime_versions

    try:
        rapidocr, runtime = runtime_versions()
    except DependencyMissingError as exc:
        print(f"rapidocr: OCR dependencies unavailable. {exc}")
    else:
        print(f"rapidocr: installed version {rapidocr}, ONNX Runtime {runtime}; use --ocr auto to check readiness")
    return 0 if inventory["pdfium"].startswith("available") else 4


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    json_mode = _json_requested(argv)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "doctor":
            selected = args.profile is not None or any(name not in ("command", "profile", "inline_images")
                                                       for name in vars(args))
            options = _options(args)
            if args.profile is None and not hasattr(args, "ocr") and any(
                hasattr(args, name) for name in ("ocr_provider", "ocr_model", "language", "model_cache")
            ):
                from dataclasses import replace

                options = replace(options, ocr="auto")
                options.validate()
            return _doctor(options, selected=selected)
        if args.command == "setup":
            from .onboarding import run_setup

            return run_setup(args)
        if args.command == "inspect":
            from .onboarding import inspect_options

            return inspect_options(_options(args), json_mode)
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
        if args.command == "process":
            return _run_processing(args, logger)
        options = _options(args)
        data, rendered_output, result = _run_output(args, options, logger)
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
    except ExportError as exc:
        return _error("export_failed", str(exc), 4, json_mode)
    except ConcurrencyError as exc:
        return _error("processing_locked", str(exc), 4, json_mode)
    except ProgressError as exc:
        return _error("progress_failed", str(exc), 4, json_mode)
    except UnsupportedCapabilityError as exc:
        return _error("unsupported_capability", str(exc), 4, json_mode)
    except ExtractionError as exc:
        return _error("provider_failed", str(exc), 4, json_mode)

    if json_mode:
        print(json.dumps(data))
    else:
        if rendered_output:
            print(rendered_output, end="" if args.format == "markdown" else "\n")
        if result.status != "ok":
            print(f"Extraction status: {result.status}", file=sys.stderr)
    return 0 if result.status == "ok" else 3


def _run_processing(args, logger):
    from .api import process_pdf
    from .environment import validate_environment
    from .legacy_cli import _format_environment_report, processing_config

    config = processing_config(args)
    if args.validate_environment:
        report = validate_environment(config)
        print(json.dumps(report.to_dict()) if args.format == "json" else _format_environment_report(report))
        return 4 if report.has_fatal_errors else 0
    if not args.input_pdf:
        raise ConfigurationError("A PDF path is required for processing.")
    with _quiet_provider_output():
        result = process_pdf(args.input_pdf, args.output_root, config=config, run_id=args.run_id, logger=logger)
    if args.format == "json":
        print(json.dumps(result.to_dict()))
    else:
        print(f"status={result.status} output_dir={result.output_dir}")
    return 0 if result.status == "ok" else 3


def _run_output(args, options, logger):
    from .export import export_result
    from .images import extract_images
    from .markdown import to_markdown

    markdown = getattr(args, "export_markdown", False)
    pages = getattr(args, "export_pages", False)
    write_images = args.export_images
    if (args.export_dir is not None) != (markdown or pages or write_images):
        raise ConfigurationError("Use --export-dir with one or more export flags.")
    if args.inline_images and (args.format != "json" or write_images):
        raise ConfigurationError("Inline images require JSON and exclude image file export.")
    image_only = args.command == "images"
    if not image_only and (write_images or args.inline_images) and options.image_options is None:
        raise ConfigurationError("Select image collection before exporting or inlining images.")
    if args.format in ("json", "markdown"):
        with _quiet_provider_output():
            result = (extract_images(args.path, options=options.image_options) if image_only
                      else extract(args.path, options=options, logger=logger))
    else:
        result = extract(args.path, options=options, logger=logger)
    data = None
    if args.format == "json":
        data = (result.to_dict(inline=args.inline_images) if image_only
                else result.to_dict(inline_images=args.inline_images))
    if args.export_dir is not None:
        receipt = export_result(result, args.export_dir, markdown=markdown, pages=pages, images=write_images)
        if data is not None:
            if write_images:
                files = receipt["images"]
                data = result.to_dict(files=files) if image_only else result.to_dict(image_files=files)
            data["exports"] = receipt
    if args.format == "markdown":
        return data, to_markdown(result), result
    return data, result.text if not image_only and result.text.strip() else "", result


if __name__ == "__main__":
    raise SystemExit(main())
