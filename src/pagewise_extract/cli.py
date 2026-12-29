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
    extraction.add_argument("--ocr", default=argparse.SUPPRESS, help="OCR policy (never)")
    extraction.add_argument("--pagewise", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    extraction.add_argument("--format", choices=("text", "json"), default="text")
    commands.add_parser("doctor", help="Show native availability and installed provider IDs", allow_abbrev=False)
    return parser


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
    if args.profile is not None:
        try:
            # A profile contains settings only. Bound its size independently of source limits.
            with args.profile.open("rb") as stream:
                content = stream.read(64 * 1024 + 1)
            if len(content) > 64 * 1024:
                raise ValueError
            profile = json.loads(content.decode("utf-8"))
        except (OSError, ValueError, RecursionError):
            raise ConfigurationError("The selected profile must be a readable JSON options file.") from None
    overrides = {name: getattr(args, name) for name in ("provider", "source_type", "ocr", "pagewise")
                 if hasattr(args, name)}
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


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    json_mode = _json_requested(argv)
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        if args.command == "doctor":
            inventory = provider_inventory()
            for name, status in inventory.items():
                print(f"{name}: {status}")
            return 0 if inventory["pdfium"].startswith("available") else 4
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
