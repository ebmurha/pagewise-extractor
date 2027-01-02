"""Verify setup and inspection through the public CLI without provider side effects."""

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from pagewise_extract.cli import main
from pagewise_extract.exceptions import DependencyMissingError


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="pagewise setup ")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.wheel = self.root / "pagewise_extract-1.0.0.dev20-py3-none-any.whl"
        self.wheel.touch()

    def call(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            return main(list(arguments)), output, errors

    def plan(self, *args):
        status, stdout, _ = self.call("setup", "--plan", "--format", "json", "--source", str(self.wheel), *args)
        data = json.loads(stdout.getvalue())
        self.assertEqual(status, 0, data)
        return data

    def test_install_matrix_and_no_side_effects(self):
        with (patch("socket.create_connection", side_effect=AssertionError("network")),
              patch("subprocess.Popen", side_effect=AssertionError("process")),
              patch("builtins.input", side_effect=AssertionError("prompt"))):
            for manager, expected in (("pip", ["python", "-m", "pip", "install"]),
                                      ("uv", ["uv", "add"]),
                                      ("pipx", ["pipx", "install"])):
                plan = self.plan("--package-manager", manager, "--features", "ocr", "--features", "ocr",
                                 "--features", "images", "--pagewise")
                self.assertEqual(plan["install"], [*expected, str(self.wheel.resolve()) + "[images,ocr]"])
                self.assertEqual(plan["profile"], {"pagewise": True})
                self.assertNotIn("--ocr", plan["first_run"])
                self.assertIsNone(plan["prepare"])
            ocr = self.plan("--route", "ocr", "--language", "fr")
            self.assertEqual(ocr["route_added"], ["ocr"])
            self.assertEqual(ocr["prepare"], ["pagewise-extract", "models", "prepare", "--language", "fr",
                                              "--ocr-model", "pp-ocrv6-small"])
            docling = self.plan("--route", "docling", "--artifacts-path", str(self.root))
            self.assertEqual(docling["install"][:5], ["uv", "pip", "install", "--torch-backend", "cpu"])
            self.assertEqual(docling["profile"]["ocr"], "never")
            self.assertEqual(docling["profile"]["capabilities"], ["text", "layout", "tables"])
            vision = self.plan("--route", "vision")
            self.assertEqual(vision["first_run"][1], "process")
            self.assertNotIn("--ollama-allow-remote", vision["first_run"])

    def test_profile_explicit_write_and_inspect_precedence(self):
        target = self.root / "scan.json"
        self.plan("--route", "ocr", "--profile-out", str(target))
        self.assertFalse(target.exists())
        self.plan("--route", "ocr", "--profile-out", str(target), "--write-profile", "--language", "fr")
        baseline = target.read_bytes()
        code, out, _ = self.call("setup", "--plan", "--source", str(self.wheel), "--profile-out", str(target),
                                 "--write-profile", "--format", "json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["status"], "error")
        self.assertEqual(target.read_bytes(), baseline)
        profile = json.loads(baseline)
        profile.update(provider_config={"key": "opaque-value"}, model_cache=str(self.root), pagewise=True)
        target.write_text(json.dumps(profile), encoding="utf-8")
        with patch("pagewise_extract.document.resolve_provider", side_effect=AssertionError("provider loaded")):
            code, out, _ = self.call("inspect", "--profile", str(target), "--no-pagewise", "--format", "json")
        self.assertEqual(code, 0)
        self.assertNotIn("opaque-value", out.getvalue())
        self.assertNotIn(str(self.root), out.getvalue())
        options = json.loads(out.getvalue())["options"]
        self.assertEqual((options["language"], options["ocr"], options["pagewise"]), ("fr", "always", False))
        code, out, _ = self.call("inspect", "--image-kind", "embedded", "--format", "json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["options"]["image_options"]["kinds"], ["embedded"])

    def test_doctor_checks_only_explicitly_selected_route(self):
        with patch("pagewise_extract.document.resolve_provider", side_effect=DependencyMissingError("Prepare the model.")) as check:
            code, _, _ = self.call("doctor")
            self.assertEqual(code, 0)
            check.assert_not_called()
            code, _, err = self.call("doctor", "--ocr", "auto", "--language", "fr")
            self.assertEqual(code, 4)
            self.assertIn("Prepare the model.", err.getvalue())
            self.assertEqual(check.call_args.args[0].language, "fr")

    def test_doctor_shares_declared_source_routing(self):
        options = ("--source-type", "image/png", "--ocr", "never")
        code, out, err = self.call("doctor", *options)
        self.assertEqual(code, 4)
        self.assertNotIn("ready for the selected settings", out.getvalue())
        self.assertIn("Enable OCR", err.getvalue())

        profile = self.root / "png.json"
        profile.write_text('{"source_type": "image/png", "ocr": "never"}', encoding="utf-8")
        code, _, _ = self.call("doctor", "--profile", str(profile))
        self.assertEqual(code, 4)

        code, out, _ = self.call("doctor", "--source-type", "application/pdf", "--ocr", "never")
        self.assertEqual(code, 0)
        self.assertIn("pdfium: ready for the selected settings", out.getvalue())

        with patch("pagewise_extract.document.resolve_provider",
                   return_value=SimpleNamespace(input_types=("image/png",))) as check:
            code, out, _ = self.call("doctor", "--source-type", "image/png", "--ocr", "auto")
        self.assertEqual(code, 0)
        self.assertEqual(check.call_args.args[0].provider, "rapidocr")
        self.assertIn("rapidocr: ready for the selected settings", out.getvalue())

    def test_python_floor_for_selected_extras(self):
        from pagewise_extract import ImageOptions
        from pagewise_extract.images import require_pillow
        from pagewise_extract.preprocessing import require_preprocessing

        with patch("pagewise_extract.config.sys", SimpleNamespace(version_info=(3, 10))):
            code, out, _ = self.call("doctor", "--source-type", "application/pdf", "--ocr", "never")
            self.assertEqual(code, 0)
            self.assertIn("pdfium: ready", out.getvalue())

            for args in (("--ocr", "always"), ("--provider", "docling")):
                with self.subTest(args=args):
                    code, out, err = self.call("doctor", *args)
                    self.assertEqual(code, 4)
                    self.assertIn("requires Python 3.11 or newer", err.getvalue())
                    self.assertNotIn("ready for the selected settings", out.getvalue())

            require_pillow(ImageOptions())
            with self.assertRaisesRegex(DependencyMissingError, r"\[images\] requires Python 3\.11"):
                require_pillow(ImageOptions(kinds=("rendered",)))
            with self.assertRaisesRegex(DependencyMissingError, r"\[preprocessing\] requires Python 3\.11"):
                require_preprocessing()
            plan = self.plan("--features", "ocr")
            self.assertIn("These extras require Python 3.11 or newer.", plan["notes"])

    def test_interactive_cancel_and_noninteractive_error(self):
        code, out, _ = self.call("setup", "--format", "json")
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["status"], "error")

        class Terminal(io.StringIO):
            def isatty(self):
                return True

        from pagewise_extract.cli import build_parser
        from pagewise_extract.onboarding import run_setup

        target = self.root / "new.json"
        args = build_parser().parse_args(["setup", "--source", str(self.wheel), "--profile-out", str(target)])
        with (patch("sys.stdin", Terminal()), patch("sys.stdout", Terminal()),
              patch("builtins.input", side_effect=["1 2", "native", "pip", "n", "q"])):
            with self.assertRaises(KeyboardInterrupt):
                run_setup(args)
        self.assertFalse(target.exists())
        plan = self.plan("--features", "ocr", "--features", "preprocessing")
        self.assertEqual(args.features, [item["id"] for item in plan["features"]])
