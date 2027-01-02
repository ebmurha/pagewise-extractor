"""Preview setup and describe effective options without initializing providers."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import sys
from collections.abc import Mapping
from dataclasses import fields, is_dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from . import __version__
from .config import ExtractOptions, OCR_MODELS
from .exceptions import ConfigurationError

_FEATURES = {
    "ocr": ("ocr", "Local OCR", ("rapidocr", "onnxruntime"), "CPU ONNX Runtime and prepared models"),
    "preprocessing": ("preprocessing", "Raster regions", ("numpy", "Pillow"), "Local Pillow and NumPy"),
    "images": ("images", "Decoded images, renders and crops", ("Pillow",), "Local Pillow"),
    "docling": ("docling", "Docling layout and tables", ("docling-slim",), "CPU PyTorch and prepared local models"),
    "marker": ("preprocessing", "Existing Marker", ("numpy", "Pillow"), "Caller-managed Marker executable, cache and applicable model terms"),
    "pymupdf": (None, "Existing PyMuPDF", ("PyMuPDF",), "Caller-managed installation under AGPL or commercial terms"),
    "vision": ("vision", "Optional Ollama vision", ("Pillow",), "Caller-managed local-only server and installed vision model"),
}
_ROUTES = ("native", "ocr", "images", "docling", "marker", "pymupdf", "vision")
_LEGACY_ROUTES = ("marker", "pymupdf", "vision")


def add_setup_arguments(parser):
    parser.add_argument("--plan", action="store_true", help="Preview setup without prompts")
    parser.add_argument("--features", choices=tuple(_FEATURES), action="append", default=[])
    parser.add_argument("--package-manager", choices=("pip", "uv", "pipx"))
    parser.add_argument("--route", choices=_ROUTES)
    parser.add_argument("--source", help="Existing Pagewise checkout or wheel, or pypi for a published release")
    parser.add_argument("--pagewise", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    parser.add_argument("--artifacts-path", type=Path, help="Prepared Docling model directory")
    parser.add_argument("--profile-out", type=Path, help="Path for a new optional JSON profile")
    parser.add_argument("--write-profile", action="store_true", help="Explicitly write --profile-out in plan mode")
    parser.add_argument("--format", choices=("text", "json"), default="text")


def inspect_options(options, json_mode):
    settings = {}
    for field in fields(options):
        value = getattr(options, field.name)
        if field.name in ("provider_config", "model_cache"):
            settings[field.name] = "configured" if value else "unset"
        elif is_dataclass(value):
            nested = {}
            for item in fields(value):
                member = getattr(value, item.name)
                nested[item.name] = dict(member) if isinstance(member, Mapping) else member
            settings[field.name] = nested
        else:
            settings[field.name] = value
    if json_mode:
        print(json.dumps({"schema_version": "1", "status": "ok", "options": settings}))
    else:
        for name, value in settings.items():
            print(f"{name}: {json.dumps(value)}")
    return 0


def _selected_source(source):
    if source == "pypi":
        if ".dev" in __version__:
            raise ConfigurationError("This development build needs --source pointing to a Pagewise checkout or wheel.")
        return f"pagewise-extract=={__version__}"
    if source is None:
        raise ConfigurationError("Set --source to an existing Pagewise checkout or wheel.")
    try:
        path = Path(source).expanduser().resolve(strict=True)
        if path.is_dir():
            project = path / "pyproject.toml"
            with project.open("rb") as stream:
                metadata = stream.read(64 * 1024)
            if re.search(rb'(?m)^\s*name\s*=\s*["\x27]pagewise-extract["\x27]', metadata):
                return str(path)
        elif path.is_file() and re.fullmatch(r"pagewise_extract-[A-Za-z0-9_.+-]+(?:-[A-Za-z0-9_.+-]+){3,}\.whl",
                                              path.name):
            return str(path)
    except (OSError, RuntimeError, ValueError):
        pass
    raise ConfigurationError("Select an existing Pagewise checkout or wheel.")


def _installed(name):
    try:
        return version(name)
    except PackageNotFoundError:
        return None


def _prompt(message, default):
    try:
        answer = input(message).strip()
    except EOFError:
        raise KeyboardInterrupt from None
    if answer.lower() in ("q", "quit", "cancel"):
        raise KeyboardInterrupt
    return answer or default


def _interactive(args):
    print("Choose optional features. Native PDF text is included.")
    for index, (name, (_, title, _, _)) in enumerate(_FEATURES.items(), 1):
        print(f"  {index}. [{'x' if name in args.features else ' '}] {title}")
    choices = _prompt("Feature numbers separated by spaces, Enter to keep selections, or q to cancel: ", "")
    if choices:
        try:
            numbers = [int(number) for number in choices.replace(",", " ").split()]
            if any(not 1 <= number <= len(_FEATURES) for number in numbers):
                raise ValueError
            args.features = [tuple(_FEATURES)[number - 1] for number in numbers]
        except ValueError:
            raise ConfigurationError("Choose the listed feature numbers.") from None
    args.route = _prompt(f"First route ({', '.join(_ROUTES)}) [{args.route or 'native'}]: ", args.route or "native")
    if args.source is None:
        args.source = _prompt("Existing checkout or wheel [.]: ", ".")
    if args.package_manager is None:
        args.package_manager = _prompt("Package manager (pip, uv, pipx) [pip]: ", "pip")
    if args.route == "ocr":
        if not hasattr(args, "language"):
            args.language = _prompt("OCR language [en]: ", "en")
        if not hasattr(args, "ocr_model"):
            args.ocr_model = _prompt(f"OCR model ({', '.join(OCR_MODELS)}) [pp-ocrv6-small]: ", "pp-ocrv6-small")
        if not hasattr(args, "model_cache"):
            cache = _prompt("Prepared model cache (Enter for the default): ", "")
            if cache:
                args.model_cache = Path(cache)
    if args.route == "docling" and args.artifacts_path is None:
        artifacts = _prompt("Prepared Docling model directory: ", "")
        if artifacts:
            args.artifacts_path = Path(artifacts)
    if args.route in ("native", "ocr", "docling") and not hasattr(args, "pagewise"):
        args.pagewise = _prompt("Include page references in JSON? [y/N]: ", "n").lower() in ("y", "yes")
    if args.route not in _LEGACY_ROUTES and args.profile_out is None:
        profile = _prompt("Optional new JSON profile path (Enter to skip): ", "")
        if profile:
            args.profile_out = Path(profile)


def build_plan(args):
    route = args.route or "native"
    if route not in _ROUTES:
        raise ConfigurationError("Choose a listed first route.")
    if args.artifacts_path is not None and route != "docling":
        raise ConfigurationError("--artifacts-path requires the Docling route.")
    if getattr(args, "pagewise", False) and route == "images":
        raise ConfigurationError("Image results already identify their physical pages.")
    if args.profile_out is not None and route in _LEGACY_ROUTES:
        raise ConfigurationError("Use process flags for the selected legacy route.")

    source = _selected_source(args.source)
    selected = set(args.features)
    added = [route] if route != "native" and route not in selected else []
    selected.update(added)
    extras = sorted({details[0] for name, details in _FEATURES.items() if name in selected and details[0]})
    if extras:
        if args.source == "pypi":
            source = f"pagewise-extract[{','.join(extras)}]=={__version__}"
        else:
            source += f"[{','.join(extras)}]"
    manager = args.package_manager or "pip"
    if manager not in ("pip", "uv", "pipx"):
        raise ConfigurationError("Choose pip, uv, or pipx.")
    install = {
        "pip": ["python", "-m", "pip", "install"], "uv": ["uv", "add"], "pipx": ["pipx", "install"],
    }[manager]
    notes = [
        "This is a preview. Installation can use the network, and Pagewise never executes these commands.",
        ("These extras require Python 3.11 or newer." if extras else "The base package requires Python 3.10 or newer."),
        "Installed sizes vary by platform and dependency versions.",
        "For an existing installation, include every extra you want and use your package manager's explicit upgrade workflow.",
    ]
    if "docling" in selected:
        install = ["uv", "pip", "install", "--torch-backend", "cpu"]
        notes.append("For Docling, run uv venv in a new environment and use the CPU install command shown.")
    profile = {} if route not in _LEGACY_ROUTES else None
    prepare = None
    doctor = ["pagewise-extract", "doctor"]
    run = ["pagewise-extract", "extract", "input.pdf", "--format", "json"]
    settings = {name: getattr(args, name) for name in ("ocr_provider", "ocr_model", "language", "model_cache")
                if hasattr(args, name)}
    if "model_cache" in settings:
        settings["model_cache"] = str(settings["model_cache"].expanduser().absolute())
    if settings and "ocr" not in selected:
        raise ConfigurationError("Select the OCR feature to configure its model settings.")
    validated = ExtractOptions.from_profile(settings)
    if route == "ocr":
        profile.update(settings, ocr="always")
        flags = ["--language", validated.language, "--ocr-model", validated.ocr_model]
        if validated.model_cache is not None:
            flags += ["--model-cache", str(validated.model_cache)]
        prepare = ["pagewise-extract", "models", "prepare", *flags]
        run += ["--ocr", "always", *flags]
        doctor += ["--ocr", "always", *flags]
    elif route == "docling":
        if args.artifacts_path is None:
            raise ConfigurationError("Select the prepared Docling directory with --artifacts-path.")
        profile.update(provider="docling", capabilities=["text", "layout", "tables"], ocr="never",
                       provider_config={"artifacts_path": str(args.artifacts_path.expanduser().absolute())})
        target = str(args.profile_out or Path("pagewise-profile.json"))
        run += ["--profile", target]
        doctor += ["--profile", target]
        if not (args.profile_out and args.write_profile):
            notes.append("Save the shown Docling profile to the path in the commands before using them.")
    elif route == "images":
        profile["image_options"] = {"kinds": ["embedded"], "decode_embedded": True}
        run = ["pagewise-extract", "images", "input.pdf", "--kind", "embedded", "--decode-embedded",
               "--export-images", "--export-dir", "pagewise-output"]
        doctor += ["--image-kind", "embedded", "--decode-embedded"]
    elif route in _LEGACY_ROUTES:
        flags = ["--text-provider", "pdfium", "--ocr-provider", "none", "--no-visual-tables"]
        if route == "marker":
            flags = ["--text-provider", "pdfium", "--ocr-provider", "marker", "--no-visual-tables",
                     "--force-ocr", "--fallback-provider", "none", "--marker-executable", "MARKER_EXECUTABLE",
                     "--marker-model-cache-dir", "MARKER_CACHE"]
            notes.append("Replace the Marker paths. Add --marker-accept-terms only for an authorized model use.")
        elif route == "pymupdf":
            flags = ["--text-provider", "pymupdf", "--ocr-provider", "none"]
        else:
            flags += ["--force-fallback", "--ollama-model", "deepseek-ocr:3b"]
            notes.append("Prepare the vision model on a loopback Ollama server with cloud features disabled.")
        doctor = ["pagewise-extract", "process", "--validate-environment", *flags]
        run = ["pagewise-extract", "process", "input.pdf", "--format", "json", *flags]
    if profile is not None:
        if getattr(args, "pagewise", False):
            profile["pagewise"] = True
            run.append("--pagewise")
        ExtractOptions.from_profile(profile)
    if "ocr" in selected:
        from .providers.ocr_models import model_details

        assets = model_details(validated)
        notes.append(f"{validated.ocr_model} assets: {assets['bytes']:,} bytes. {assets['license']}. "
                     "Explicit preparation may download missing files.")
    if "docling" in selected:
        notes.append("Docling layout and table assets total about 384 MB separately from its CPU runtime. See the packaging guide for model terms.")
    if prepare is None and "ocr" in selected:
        notes.append("Use the OCR route to preview its preparation command.")
    features = []
    for name, (extra, title, packages, requirement) in _FEATURES.items():
        if name in selected:
            features.append({"id": name, "label": title, "extra": extra, "requirement": requirement,
                             "installed_versions": {package: _installed(package) for package in packages}})
    return {"schema_version": "1", "status": "ok", "route": route, "features": features, "route_added": added,
            "extras": extras, "install": [*install, source], "prepare": prepare, "doctor": doctor,
            "first_run": run, "profile": profile, "profile_written": None, "notes": notes}


def _shell_command(command):
    if os.name != "nt":
        return shlex.join(command)
    return command[0] + " " + " ".join("'" + arg.replace("'", "''") + "'" for arg in command[1:])


def _show_plan(plan):
    print(f"First route: {plan['route']}")
    for name in plan["route_added"]:
        print(f"Added for the selected route: {name}")
    for feature in plan["features"]:
        versions = ", ".join(f"{name} {found or '(not installed)'}" for name, found in feature["installed_versions"].items())
        print(f"- {feature['label']}: {feature['requirement']}. {versions}")
    for key, title in (("install", "Install"), ("prepare", "Prepare"), ("doctor", "Check"), ("first_run", "Try it")):
        command = plan[key]
        if command:
            print(f"{title}: {_shell_command(command)}")
    for note in plan["notes"]:
        print(note)
    if plan["profile"] is not None:
        print("Optional JSON profile:")
        print(json.dumps(plan["profile"], indent=2))


def _write_profile(path, profile):
    payload = (json.dumps(profile, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
    if len(payload) > 64 * 1024:
        raise ConfigurationError("The profile exceeds 64 KiB.")
    owned = False
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        owned = True
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
    except BaseException as exc:
        if owned:
            path.unlink(missing_ok=True)
        if isinstance(exc, (OSError, ValueError)):
            raise ConfigurationError("Choose a new profile path in a writable directory. Existing files are preserved.") from None
        raise


def run_setup(args):
    if not args.plan:
        if args.format == "json" or not (sys.stdin.isatty() and sys.stdout.isatty()):
            raise ConfigurationError("Use setup --plan --source CHECKOUT_OR_WHEEL for noninteractive setup.")
        _interactive(args)
    if args.write_profile and args.profile_out is None:
        raise ConfigurationError("--write-profile requires --profile-out.")
    plan = build_plan(args)
    if args.format == "text":
        _show_plan(plan)
    confirmed = args.plan and args.write_profile
    if not args.plan and args.profile_out is not None:
        confirmed = _prompt("Write the new profile? [y/N]: ", "n").lower() in ("y", "yes")
    if confirmed:
        _write_profile(args.profile_out, plan["profile"])
        plan["profile_written"] = str(args.profile_out)
        if args.format == "text":
            print(f"Profile written to {args.profile_out}")
    if args.format == "json":
        print(json.dumps(plan))
    return 0
