"""Durable processing through the public API and installed command."""

import hashlib
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pagewise_extract
from pagewise_extract import (
    ConcurrencyError, ConfigurationError, DependencyMissingError, ExtractionConfig, ProgressError, extract,
    process_pdf, validate_environment,
)
from pagewise_extract.api import atomic_write_json
from test_document import NOTICE, synthetic_pdf
from test_ocr import OCR_CACHE, french_fixture

NATIVE = ExtractionConfig(text_provider="pdfium", ocr_provider=None, fallback_provider=None,
                          prefer_visual_tables=False)


class DurableProcessingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.pdf = self.root / "source.pdf"
        self.output = self.root / "out"
        self.pdf.write_bytes(synthetic_pdf((NOTICE, False), ("", False)))

    def test_one_open_checkpoint_under_lock_and_complete_reuse(self):
        from pypdfium2 import PdfDocument

        statuses = []
        logger = logging.getLogger("processing.test")

        def write(path, data, run_id):
            self.assertTrue((path.parent / ".pagewise-extractor.lock").is_file())
            for record in data["pages"].values():
                content = Path(record["output_file"]).read_bytes()
                self.assertEqual(hashlib.sha256(content).hexdigest(), record["output_sha256"])
                self.assertEqual(len(content), record["output_bytes"])
            statuses.append((data["status"], data["last_completed_page"]))
            atomic_write_json(path, data, run_id)

        with (patch("pypdfium2.PdfDocument", wraps=PdfDocument) as opened,
              patch("pagewise_extract.api.atomic_write_json", side_effect=write),
              self.assertLogs(logger) as logs):
            result = process_pdf(self.pdf, self.output, config=NATIVE, run_id="known", logger=logger)
        self.assertEqual(opened.call_count, 1)
        self.assertEqual(statuses, [("running", 0), ("running", 1), ("running", 2), ("ok", 2)])
        self.assertEqual(len(logs.records), 2)
        self.assertEqual(logs.records[1].page, 2)
        self.assertEqual(result.extractor_version, pagewise_extract.__version__)
        self.assertEqual(result.input_sha256, hashlib.sha256(self.pdf.read_bytes()).hexdigest())
        self.assertEqual([p.output_file.name for p in result.pages], ["page_0001.md", "page_0002.md"])
        self.assertEqual(result.pages[1].characters, 0)
        self.assertIn("_Blank page._", result.pages[1].output_file.read_text(encoding="utf-8"))
        self.assertFalse((result.output_dir / ".pagewise-extractor.lock").exists())

        files = [result.progress_path, *(page.output_file for page in result.pages)]
        snapshot = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}
        with patch("pagewise_extract.providers.pdfium._read_page", side_effect=AssertionError("unexpected extraction")):
            reused = process_pdf(self.pdf, self.output, config=NATIVE)
        self.assertEqual(reused.to_dict(), result.to_dict())
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}, snapshot)
        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=NATIVE, run_id="other")
        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=replace(NATIVE, resume=False))
        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=replace(NATIVE, min_text_chars=8))

    def test_fail_fast_keeps_real_attempted_pages_and_holds_scan(self):
        from pagewise_extract.providers import pdfium

        self.pdf.write_bytes(synthetic_pdf((NOTICE, False), ("", True), (NOTICE, False)))
        with patch.object(pdfium, "_read_page", wraps=pdfium._read_page) as read:
            result = process_pdf(self.pdf, self.output, config=replace(NATIVE, fail_fast=True))
        self.assertEqual(read.call_count, 2)
        self.assertEqual((result.status, result.total_pages, result.failed_pages), ("partial_failure", 3, [2]))
        self.assertEqual(len(result.pages), 2)
        self.assertIn("image_without_usable_text", result.pages[1].attempts[0].reasons)
        self.assertIn("OCR FAILED", result.pages[1].output_file.read_text(encoding="utf-8"))
        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=replace(NATIVE, fail_fast=True))
        self.assertFalse((result.output_dir / "page_0003.md").exists())
        first = self.root / "first.pdf"
        first.write_bytes(synthetic_pdf(("", True), (NOTICE, False)))
        failure = process_pdf(first, self.output, config=replace(NATIVE, fail_fast=True))
        self.assertEqual((failure.status, failure.failed_pages, len(failure.pages)), ("failed", [1], 1))

    def test_interruption_and_checkpoint_failure_keep_uncommitted_state(self):
        self.output.mkdir()
        expected = self.output / hashlib.sha256(self.pdf.read_bytes()).hexdigest()

        def fail(path, data, run_id):
            if data["last_completed_page"] == 1:
                raise ProgressError("Injected checkpoint failure.")
            atomic_write_json(path, data, run_id)

        with (patch("pagewise_extract.api.atomic_write_json", side_effect=fail),
              self.assertRaises(ProgressError)):
            process_pdf(self.pdf, self.output, config=NATIVE)
        self.assertTrue((expected / "page_0001.md").exists())
        self.assertFalse((expected / ".pagewise-extractor.lock").exists())
        self.assertEqual(json.loads((expected / "progress.json").read_bytes())["pages"], {})
        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=NATIVE)

        config = replace(NATIVE, separate_runs=True)
        with (patch("pagewise_extract.providers.pdfium._read_page", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            process_pdf(self.pdf, self.output, config=config, run_id="interrupted")
        interrupted = expected / "interrupted"
        self.assertEqual(json.loads((interrupted / "progress.json").read_bytes())["status"], "interrupted")
        self.assertFalse((interrupted / ".pagewise-extractor.lock").exists())

        with (patch("pagewise_extract.api.atomic_write_json", side_effect=KeyboardInterrupt),
              self.assertRaises(KeyboardInterrupt)):
            process_pdf(self.pdf, self.output, config=config, run_id="before_baseline")
        self.assertEqual(list((expected / "before_baseline").iterdir()), [])

    def test_invalid_paths_tampering_and_foreign_lock_are_rejected(self):
        for run_id in ("", "../other", "NUL", "drive:relative", "with space"):
            with self.subTest(run_id=run_id), self.assertRaises(ConfigurationError):
                process_pdf(self.pdf, self.output, config=replace(NATIVE, separate_runs=True), run_id=run_id)
        unrelated = self.root / "elsewhere"
        unrelated.mkdir()
        alias = self.root / "alias"
        try:
            alias.symlink_to(unrelated, target_is_directory=True)
        except OSError:
            pass
        else:
            with self.assertRaises(ProgressError):
                process_pdf(self.pdf, alias, config=NATIVE)
            self.assertFalse(list(unrelated.iterdir()))

        result = process_pdf(self.pdf, self.output, config=NATIVE)
        lock = result.output_dir / ".pagewise-extractor.lock"
        lock.write_bytes(b"other owner")
        with self.assertRaises(ConcurrencyError):
            process_pdf(self.pdf, self.output, config=NATIVE)
        self.assertEqual(lock.read_bytes(), b"other owner")
        lock.unlink()
        manifest = json.loads(result.progress_path.read_bytes())
        manifest["pages"]["2"]["output_file"] = str(unrelated / "outside.md")
        result.progress_path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=NATIVE)
        self.assertFalse(list(unrelated.iterdir()))
        manifest["pages"]["2"]["output_file"] = str(result.pages[1].output_file)
        result.progress_path.write_text(json.dumps(manifest), encoding="utf-8")
        result.pages[0].output_file.write_text("changed", encoding="utf-8")
        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=NATIVE)
        self.assertEqual(result.pages[0].output_file.read_text(encoding="utf-8"), "changed")

    def test_no_implicit_writes_or_legacy_fallback(self):
        self.assertEqual(extract(self.pdf).text.splitlines()[0], NOTICE)
        self.assertFalse(self.output.exists())
        self.assertFalse(ExtractionConfig().fallback_enabled)
        self.assertNotIn("language", ExtractionConfig().model_dump())
        self.assertEqual(set(validate_environment(NATIVE).providers), {"pdfium"})
        with self.assertRaises(ConfigurationError):
            process_pdf(self.pdf, self.output, config=replace(NATIVE, force_ocr=True))
        opts = replace(NATIVE, ocr_provider="rapidocr", force_ocr=True)
        with (patch("pagewise_extract.providers.rapidocr.RapidOCRProvider.validate",
                    side_effect=DependencyMissingError("Prepare the selected OCR models.")),
              self.assertRaisesRegex(DependencyMissingError, "Prepare")):
            process_pdf(self.pdf, self.output, config=opts)
        self.assertFalse(list(self.output.rglob("progress.json")))

    def test_legacy_runtime_is_not_activated_by_binary_discovery(self):
        with patch("shutil.which", return_value="present"):
            for config, provider in ((ExtractionConfig(force_ocr=True), "marker"),
                                     (ExtractionConfig(force_fallback=True), "ollama")):
                with self.subTest(provider=provider):
                    report = validate_environment(config)
                    self.assertTrue(report.has_fatal_errors)
                    self.assertEqual(set(report.providers), {provider})
                    self.assertFalse(report.providers[provider].available)
                    with self.assertRaises(DependencyMissingError):
                        process_pdf(self.pdf, self.output, config=config)
        self.assertFalse(list(self.output.rglob("progress.json")))

    def test_cli_returns_one_json_envelope_and_nonzero_on_conflict(self):
        result = self._cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "ok")
        self.assertIn("page 1/2", result.stderr)
        result = self._cli("--no-resume")
        self.assertEqual(result.returncode, 4)
        self.assertEqual(json.loads(result.stdout)["errors"][0]["code"], "progress_failed")

    def _cli(self, *flags):
        args = [sys.executable, "-B", "-m", "pagewise_extract.cli", "process", str(self.pdf),
                "--output-root", str(self.output), "--text-provider", "pdfium", "--no-visual-tables",
                "--ocr-provider", "none", "--no-fallback", "--format", "json", *flags]
        return subprocess.run(args, capture_output=True, encoding="utf-8",
                              env={**os.environ, "PYTHONIOENCODING": "utf-8"})

    def test_disabled_fallback_rejects_credentials_before_output(self):
        secret = "synthetic-credential-marker"
        endpoint = f"http://dummy:{secret}@localhost:11434"
        with self.assertRaises(ConfigurationError) as error:
            process_pdf(self.pdf, self.output, config=replace(NATIVE, ollama_endpoint=endpoint))
        self.assertNotIn(secret, str(error.exception))
        result = self._cli("--ollama-endpoint", endpoint)
        self.assertEqual(result.returncode, 2)
        self.assertEqual(json.loads(result.stdout)["errors"][0]["code"], "invalid_configuration")
        self.assertNotIn(secret, result.stdout + result.stderr)
        self.assertFalse(self.output.exists())

        safe = replace(NATIVE, ollama_endpoint="localhost:11434")
        result = process_pdf(self.pdf, self.output, config=safe)
        self.assertEqual(result.to_dict()["config_used"], safe.to_dict())
        saved = json.loads(result.progress_path.read_bytes())
        self.assertEqual((saved["config_used"], saved["config_hash"]), (safe.to_dict(), safe.hash()))

    def test_invalid_checkpoint_layout_is_a_progress_error_and_keeps_output(self):
        result = process_pdf(self.pdf, self.output, config=replace(NATIVE, fallback_provider="ollama"))
        manifest = json.loads(result.progress_path.read_bytes())
        manifest["pages"]["1"]["layout_artifacts"] = [{"kind": "caption", "page_number": 3}]
        result.progress_path.write_text(json.dumps(manifest), encoding="utf-8")
        files = [result.progress_path, *(page.output_file for page in result.pages)]
        before = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}

        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=result.config_used)
        cli = self._cli()
        self.assertEqual(cli.returncode, 4)
        self.assertEqual(json.loads(cli.stdout)["errors"][0]["code"], "progress_failed")
        self.assertFalse((result.output_dir / ".pagewise-extractor.lock").exists())
        self.assertEqual({path: (path.read_bytes(), path.stat().st_mtime_ns) for path in files}, before)


@unittest.skipUnless(OCR_CACHE, "requires explicitly prepared models")
class LiveProcessingOCRTests(unittest.TestCase):
    def test_persisted_ocr_uses_shared_render_and_legacy_threshold(self):
        from rapidocr.utils.download_file import DownloadFile
        from pagewise_extract.providers import pdfium

        with tempfile.TemporaryDirectory() as folder, french_fixture() as image:
            root = Path(folder)
            source = root / "ocr.pdf"
            source.write_bytes(synthetic_pdf(("", True), raster=(*image.size, image.tobytes())))
            config = replace(NATIVE, ocr_provider="rapidocr", force_ocr=True, language="fr",
                             render_dpi=144, model_cache=OCR_CACHE, separate_runs=True)
            with (patch.object(socket.socket, "connect", side_effect=AssertionError("unexpected network")),
                  patch.object(DownloadFile, "run", side_effect=AssertionError("unexpected download")),
                  patch.object(pdfium, "render_raster", wraps=pdfium.render_raster) as rendered):
                result = process_pdf(source, root / "out", config=config, run_id="recognized")
                held = process_pdf(source, root / "out", config=replace(config, min_ocr_chars=1000),
                                   run_id="held")
            self.assertEqual(rendered.call_count, 2)
            self.assertEqual((result.status, result.pages[0].final_provider), ("ok", "rapidocr"))
            self.assertIn("Référence", result.pages[0].output_file.read_text(encoding="utf-8"))
            self.assertEqual(result.pages[0].layout_artifacts[0].page_number, 1)
            self.assertEqual(held.status, "failed")
            self.assertIn("below_minimum_ocr_characters", held.pages[0].attempts[-1].reasons)
