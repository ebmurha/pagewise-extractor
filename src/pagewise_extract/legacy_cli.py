"""Command-line entrypoint."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from .config import ExtractionConfig
from .exceptions import ExtractionError, InvalidInputError
from .models import EnvironmentReport


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Extract a PDF into page-wise Markdown.")
    add_processing_arguments(parser)
    return parser


def add_processing_arguments(parser):
    parser.add_argument("input_pdf", nargs="?", help="Path to the source PDF file")
    parser.add_argument("--output-root", default="output", help="Directory where extraction outputs are written")
    parser.add_argument("--ollama-model", default="deepseek-ocr", help="Ollama model used for fallback OCR")
    parser.add_argument("--ollama-endpoint", default=None, help="Optional Ollama endpoint/host")
    parser.add_argument("--ollama-timeout-seconds", type=int, default=300, help="Ollama deadline per page")
    parser.add_argument("--ollama-allow-remote", action="store_true", help="Authorize the selected remote Ollama server")
    parser.add_argument("--ollama-allow-insecure-lan", action="store_true", help="Permit an authorized private LAN test")
    parser.add_argument("--marker-model-cache-dir", type=Path, help="Existing Marker model cache directory")
    parser.add_argument("--marker-executable", type=Path, help="Absolute path to an existing marker_single executable")
    parser.add_argument("--marker-profile", type=Path, help="Absolute path to a trusted Marker compatibility profile")
    parser.add_argument("--marker-timeout-seconds", type=int, default=300, help="Marker subprocess deadline per page")
    parser.add_argument("--marker-accept-terms", action="store_true", help="Record acceptance of Marker model terms")
    parser.add_argument("--force-ocr", action="store_true", help="Skip embedded text extraction and use OCR")
    parser.add_argument("--force-fallback", "--force-ollama-fallback", action="store_true", help="Use fallback OCR on every page")
    fallback = parser.add_mutually_exclusive_group()
    fallback.add_argument("--no-fallback", dest="fallback_enabled", action="store_false", default=False)
    fallback.add_argument("--fallback", dest="fallback_enabled", action="store_true", help="Enable Ollama fallback")
    parser.add_argument("--text-provider", choices=("pdfium", "pymupdf"), default="pymupdf")
    parser.add_argument("--ocr-provider", choices=("none", "rapidocr", "marker"))
    parser.add_argument("--fallback-provider", choices=("none", "ollama"), default="ollama")
    parser.add_argument("--min-text-chars", type=int, default=50, help="Minimum chars for accepting embedded text")
    parser.add_argument("--min-ocr-chars", type=int, default=20, help="Minimum chars for accepting OCR output")
    parser.add_argument("--no-text-quality-check", action="store_true", help="Disable structural validation of embedded text")
    parser.add_argument("--no-visual-tables", action="store_true", help="Allow embedded text on table-heavy pages")
    parser.add_argument("--no-two-up-detection", action="store_true", help="Disable automatic two-up page splitting")
    parser.add_argument("--marker-render-dpi", type=int, default=350, help="DPI used to preprocess pages for Marker OCR")
    parser.add_argument("--render-dpi", type=int, default=200, help="DPI used when rendering pages for fallback OCR")
    parser.add_argument("--separate-runs", action="store_true", help="Write output under <sha256>/<run_id>")
    parser.add_argument("--run-id")
    parser.add_argument("--fail-fast", action="store_true")
    parser.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    parser.add_argument("--combined-markdown", action="store_true", help="Also write a combined document.md")
    parser.add_argument("--language")
    parser.add_argument("--ocr-model")
    parser.add_argument("--model-cache", type=Path)
    parser.add_argument("--min-ocr-confidence", type=float)
    parser.add_argument("--validate-environment", action="store_true", help="Validate providers and exit")
    return parser


def processing_config(args) -> ExtractionConfig:
    ocr_provider = args.ocr_provider
    if ocr_provider is None and args.text_provider == "pymupdf":
        ocr_provider = "marker"
    return ExtractionConfig(
        text_provider=args.text_provider,
        ocr_provider=None if ocr_provider == "none" else ocr_provider,
        fallback_provider=None if args.fallback_provider == "none" else args.fallback_provider,
        fallback_enabled=args.fallback_enabled,
        force_ocr=args.force_ocr,
        force_fallback=args.force_fallback,
        min_text_chars=args.min_text_chars,
        min_ocr_chars=args.min_ocr_chars,
        validate_text_quality=not args.no_text_quality_check,
        prefer_visual_tables=not args.no_visual_tables,
        detect_two_up=not args.no_two_up_detection,
        marker_render_dpi=args.marker_render_dpi,
        marker_model_cache_dir=args.marker_model_cache_dir,
        marker_timeout_seconds=args.marker_timeout_seconds,
        marker_accept_terms=args.marker_accept_terms,
        marker_executable=args.marker_executable,
        marker_profile_path=args.marker_profile,
        ollama_model=args.ollama_model,
        ollama_endpoint=args.ollama_endpoint,
        ollama_timeout_seconds=args.ollama_timeout_seconds,
        ollama_allow_remote=args.ollama_allow_remote,
        ollama_allow_insecure_lan=args.ollama_allow_insecure_lan,
        render_dpi=args.render_dpi,
        separate_runs=args.separate_runs,
        fail_fast=args.fail_fast,
        resume=args.resume,
        combined_markdown=args.combined_markdown,
        language=args.language,
        ocr_model=args.ocr_model,
        model_cache=args.model_cache,
        min_ocr_confidence=args.min_ocr_confidence,
    )


def main(argv: list[str] | None = None) -> int:
    from .api import process_pdf
    from .environment import validate_environment

    parser = build_parser()
    args = parser.parse_args(argv)
    config = processing_config(args)

    if args.validate_environment:
        report = validate_environment(config)
        print(_format_environment_report(report))
        return 1 if report.has_fatal_errors else 0

    if not args.input_pdf:
        parser.error("input_pdf is required unless --validate-environment is used")

    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(message)s")
    try:
        result = process_pdf(Path(args.input_pdf), Path(args.output_root), config=config, run_id=args.run_id)
    except KeyboardInterrupt:
        return 130
    except InvalidInputError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except ExtractionError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"status={result.status} output_dir={result.output_dir}")
    return 0


def _format_environment_report(report: EnvironmentReport) -> str:
    lines = ["Environment report:"]
    for name, capability in report.providers.items():
        state = "available" if capability.available else "missing"
        lines.append(f"- {name}: {state}")
        if capability.missing_python_packages:
            lines.append(f"  missing Python packages: {', '.join(capability.missing_python_packages)}")
        if capability.missing_binaries:
            lines.append(f"  missing binaries: {', '.join(capability.missing_binaries)}")
        for item in capability.degraded:
            lines.append(f"  degraded: {item}")
        for item in capability.fatal:
            lines.append(f"  fatal: {item}")
    lines.append(f"summary: {report.summary}")
    if report.missing_binaries:
        lines.append("install hints:")
        if "marker_single" in report.missing_binaries:
            lines.append("- marker_single: select an existing Marker installation with --marker-executable.")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
