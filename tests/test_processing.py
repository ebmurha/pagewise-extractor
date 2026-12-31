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
from pagewise_extract.models import EnvironmentReport, ProviderResult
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
        with patch.object(pdfium, "_read_page", wraps=pdfium._read_page) as read:
            retry = process_pdf(self.pdf, self.output, config=replace(NATIVE, fail_fast=True))
        self.assertEqual((retry.status, retry.failed_pages, read.call_count), ("partial_failure", [2], 1))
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
        self.assertEqual(process_pdf(self.pdf, self.output, config=config, run_id="before_baseline").status, "ok")
        self.assertEqual(process_pdf(self.pdf, self.output, config=config, run_id="interrupted").status, "ok")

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
        result = self._cli("--combined-markdown")
        self.assertEqual(result.returncode, 0, result.stderr)
        body = json.loads(result.stdout)
        self.assertEqual(body["status"], "ok")
        self.assertTrue((Path(body["output_dir"]) / "document.md").is_file())
        self.assertIn("page 1/2", result.stderr)
        result = self._cli("--combined-markdown", "--no-resume")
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

    def test_end_cursor_recovers_only_failed_pages_and_rebuilds_combined(self):
        from pypdfium2 import PdfDocument
        from pagewise_extract.providers.pdfium import PDFiumProvider

        self.pdf.write_bytes(synthetic_pdf(*[(NOTICE, False)] * 57))
        config = replace(NATIVE, combined_markdown=True)
        called = []
        failed = {3, 4}

        def page(_provider, _page, number, *_args):
            called.append(number)
            if number in failed:
                return "", "quality_unresolved", ["image_without_usable_text"], False
            return f"Unique text for page {number:02d}.", "ok", [], False

        def manifest(result):
            return json.loads(result.progress_path.read_bytes())

        with patch.object(PDFiumProvider, "_extract_page", autospec=True, side_effect=page):
            first = process_pdf(self.pdf, self.output, config=config, run_id="stable")
            self.assertEqual(called, list(range(1, 58)))
            self.assertEqual((first.status, first.failed_pages), ("partial_failure", [3, 4]))
            before = manifest(first)
            self.assertEqual(before["last_completed_page"], 57)
            combined = first.output_dir / "document.md"
            prior_combined = combined.read_bytes()
            self.assertEqual(prior_combined.count(b"OCR FAILED"), 2)
            intact = {p.page_number: (p.output_file.read_bytes(), p.output_file.stat().st_mtime_ns)
                      for p in first.pages if p.page_number not in failed}
            high_water = []

            def write(path, data, run_id):
                self.assertTrue((path.parent / ".pagewise-extractor.lock").is_file())
                high_water.append(data["last_completed_page"])
                if data["status"] == "running":
                    self.assertEqual(combined.read_bytes(), prior_combined)
                    self.assertIsNone(data["completed_at"])
                atomic_write_json(path, data, run_id)

            failed.clear()
            called.clear()
            with (patch("pypdfium2.PdfDocument", wraps=PdfDocument) as opened,
                  patch("pagewise_extract.api.atomic_write_json", side_effect=write)):
                second = process_pdf(self.pdf, self.output, config=config)
            self.assertEqual(opened.call_count, 1)
            self.assertEqual(called, [3, 4])
            self.assertEqual(high_water, [57, 57, 57, 57])
            self.assertEqual((second.run_id, second.started_at, second.status, second.failed_pages),
                             (first.run_id, first.started_at, "ok", []))
            self.assertEqual([p.page_number for p in second.pages], list(range(1, 58)))
            after = manifest(second)
            for number, evidence in intact.items():
                page = second.pages[number - 1]
                self.assertEqual((page.output_file.read_bytes(), page.output_file.stat().st_mtime_ns), evidence)
                self.assertEqual(before["pages"][str(number)], after["pages"][str(number)])
            expected = b"\n\n".join(p.output_file.read_bytes().rstrip(b"\n") for p in second.pages) + b"\n"
            self.assertEqual(combined.read_bytes(), expected)
            self.assertNotIn(b"OCR FAILED", expected)
            self.assertEqual(after["combined_markdown"]["output_sha256"], hashlib.sha256(expected).hexdigest())
            self.assertEqual(after["combined_markdown"]["output_bytes"], len(expected))
            called.clear()
            timestamp = combined.stat().st_mtime_ns
            self.assertEqual(process_pdf(self.pdf, self.output, config=config).to_dict(), second.to_dict())
            self.assertEqual((called, combined.stat().st_mtime_ns), ([], timestamp))
            self.assertFalse((second.output_dir / ".pagewise-extractor.lock").exists())

    def test_legacy_fail_fast_repeated_failure_and_interruption_resume(self):
        self.pdf.write_bytes(synthetic_pdf(*[(NOTICE, False)] * 4))
        config = ExtractionConfig(fail_fast=True, combined_markdown=True)
        calls = []
        failed, interrupted = {2}, set()

        def text(_source, number, *_args):
            calls.append(number)
            if number in interrupted:
                raise KeyboardInterrupt
            if number in failed:
                return ProviderResult("", "text_empty")
            return ProviderResult(f"Accepted content {number}.", "text_ok", characters=19)

        with (patch("pagewise_extract.api.validate_environment", return_value=EnvironmentReport({})),
              patch("pagewise_extract.api.PyMuPDFTextExtractor.extract_page", side_effect=text),
              patch("pagewise_extract.api.MarkerOCRExtractor.extract_page", return_value=ProviderResult("", "marker_empty"))):
            first = process_pdf(self.pdf, self.output, config=config)
            self.assertEqual((calls, first.failed_pages), ([1, 2], [2]))
            combined = first.output_dir / "document.md"
            snapshot = combined.read_bytes()
            self.assertEqual(snapshot.count(b"_Page not attempted._"), 2)
            calls.clear()
            again = process_pdf(self.pdf, self.output, config=config)
            self.assertEqual((calls, again.failed_pages), ([2], [2]))
            self.assertEqual(combined.read_bytes(), snapshot)
            calls.clear()
            failed.clear()
            interrupted.add(3)
            with self.assertRaises(KeyboardInterrupt):
                process_pdf(self.pdf, self.output, config=config)
            self.assertEqual(calls, [2, 3])
            self.assertEqual(combined.read_bytes(), snapshot)
            checkpoint = json.loads(first.progress_path.read_bytes())
            self.assertEqual((checkpoint["status"], checkpoint["completed_at"], checkpoint["failed_pages"]),
                             ("interrupted", None, []))
            self.assertFalse((first.output_dir / ".pagewise-extractor.lock").exists())
            calls.clear()
            interrupted.clear()
            complete = process_pdf(self.pdf, self.output, config=config)
            self.assertEqual((calls, complete.status), ([3, 4], "ok"))

    def test_all_pages_committed_after_interrupted_finalization_need_no_provider(self):
        def interrupt(path, data, run_id):
            self.assertTrue((path.parent / ".pagewise-extractor.lock").is_file())
            if data["status"] == "ok":
                raise KeyboardInterrupt
            atomic_write_json(path, data, run_id)

        with patch("pagewise_extract.api.atomic_write_json", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            process_pdf(self.pdf, self.output, config=NATIVE)
        root, = self.output.iterdir()
        self.assertFalse((root / ".pagewise-extractor.lock").exists())
        with patch("pagewise_extract.api.validate_environment", side_effect=AssertionError("unexpected preflight")):
            result = process_pdf(self.pdf, self.output, config=NATIVE)
        self.assertEqual((result.status, len(result.pages)), ("ok", 2))

        combined_config = replace(NATIVE, separate_runs=True, combined_markdown=True)
        with patch("pagewise_extract.api.atomic_write_json", side_effect=interrupt), self.assertRaises(KeyboardInterrupt):
            process_pdf(self.pdf, self.output, config=combined_config, run_id="combined")
        document = root / "combined" / "document.md"
        before = document.read_bytes()
        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=combined_config, run_id="combined")
        self.assertEqual(document.read_bytes(), before)

    def test_uncommitted_retry_replacement_fails_closed(self):
        from pagewise_extract.providers.pdfium import PDFiumProvider

        self.pdf.write_bytes(synthetic_pdf(("", True), (NOTICE, False)))
        prior = process_pdf(self.pdf, self.output, config=NATIVE)

        def fail_checkpoint(path, data, run_id):
            if data["pages"]["1"]["status"] == "ok":
                raise ProgressError("Injected checkpoint failure.")
            atomic_write_json(path, data, run_id)

        with (patch.object(PDFiumProvider, "_extract_page", return_value=("Recovered", "ok", [], False)),
              patch("pagewise_extract.api.atomic_write_json", side_effect=fail_checkpoint), self.assertRaises(ProgressError)):
            process_pdf(self.pdf, self.output, config=NATIVE)
        changed = prior.pages[0].output_file.read_bytes()
        self.assertIn(b"Recovered", changed)
        self.assertFalse((prior.output_dir / ".pagewise-extractor.lock").exists())
        with self.assertRaises(ProgressError):
            process_pdf(self.pdf, self.output, config=NATIVE)
        self.assertEqual(prior.pages[0].output_file.read_bytes(), changed)

    def test_interrupt_after_retry_checkpoint_preserves_recovered_page(self):
        from pagewise_extract.providers.pdfium import PDFiumProvider

        self.pdf.write_bytes(synthetic_pdf((NOTICE, False), ("", True)))
        config = replace(NATIVE, combined_markdown=True)
        first = process_pdf(self.pdf, self.output, config=config)
        self.assertEqual(first.failed_pages, [2])

        def interrupt(path, data, run_id):
            self.assertTrue((path.parent / ".pagewise-extractor.lock").is_file())
            atomic_write_json(path, data, run_id)
            if data["status"] == "running" and data["pages"]["2"]["status"] == "ok":
                raise KeyboardInterrupt

        with (patch.object(PDFiumProvider, "_extract_page", return_value=("Recovered", "ok", [], False)),
              patch("pagewise_extract.api.atomic_write_json", side_effect=interrupt),
              self.assertRaises(KeyboardInterrupt)):
            process_pdf(self.pdf, self.output, config=config)
        checkpoint = json.loads(first.progress_path.read_bytes())
        self.assertEqual(checkpoint["status"], "interrupted")
        self.assertEqual(checkpoint["failed_pages"], [])
        self.assertEqual(checkpoint["pages"]["2"]["status"], "ok")
        self.assertFalse((first.output_dir / ".pagewise-extractor.lock").exists())
        with patch("pagewise_extract.api.validate_environment", side_effect=AssertionError("unexpected preflight")):
            resumed = process_pdf(self.pdf, self.output, config=config)
        self.assertEqual((resumed.status, resumed.run_id, resumed.started_at), ("ok", first.run_id, first.started_at))
        self.assertIn("Recovered", (resumed.output_dir / "document.md").read_text(encoding="utf-8"))

    def test_interrupt_after_final_checkpoint_preserves_combined_proof(self):
        config = replace(NATIVE, combined_markdown=True)
        finalized = []

        def interrupt(path, data, run_id):
            self.assertTrue((path.parent / ".pagewise-extractor.lock").is_file())
            atomic_write_json(path, data, run_id)
            if data["status"] == "ok":
                finalized.append((path.read_bytes(), path.stat().st_mtime_ns))
                raise KeyboardInterrupt

        with (patch("pagewise_extract.api.atomic_write_json", side_effect=interrupt),
              self.assertRaises(KeyboardInterrupt)):
            process_pdf(self.pdf, self.output, config=config)
        root, = self.output.iterdir()
        self.assertFalse((root / ".pagewise-extractor.lock").exists())
        path = root / "progress.json"
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), finalized[0])
        with patch("pagewise_extract.api.atomic_write_json", side_effect=AssertionError("unexpected write")):
            reused = process_pdf(self.pdf, self.output, config=config)
        self.assertEqual(reused.status, "ok")
        self.assertIn("combined_markdown", json.loads(path.read_bytes()))

    def test_checkpoint_rejects_missing_record_and_file_below_cursor(self):
        self.pdf.write_bytes(synthetic_pdf((NOTICE, False), (NOTICE, False), ("", True)))
        first = process_pdf(self.pdf, self.output, config=NATIVE)
        manifest = json.loads(first.progress_path.read_bytes())
        self.assertEqual((manifest["last_completed_page"], manifest["failed_pages"]), (3, [3]))
        del manifest["pages"]["2"]
        first.progress_path.write_text(json.dumps(manifest), encoding="utf-8")
        first.pages[1].output_file.unlink()

        def files():
            return {path.name: (path.read_bytes(), path.stat().st_mtime_ns) for path in first.output_dir.iterdir()}

        before = files()
        with (patch("pagewise_extract.api.validate_environment", side_effect=AssertionError("unexpected preflight")),
              self.assertRaises(ProgressError)):
            process_pdf(self.pdf, self.output, config=NATIVE)
        self.assertEqual(files(), before)

    def test_checkpoint_rejects_legacy_manifest_and_tampered_artifacts(self):
        self.pdf.write_bytes(synthetic_pdf((NOTICE, False), ("", True)))
        config = replace(NATIVE, combined_markdown=True)
        result = process_pdf(self.pdf, self.output, config=config)
        before = result.progress_path.read_bytes()
        lock = result.output_dir / ".pagewise-extractor.lock"
        for key, value in (
            ("extractor_version", "0.3.0"), ("schema_version", "0.9"), ("pipeline", {}),
            ("input_sha256", "a" * 64), ("last_completed_page", 1), ("failed_pages", []),
        ):
            with self.subTest(key=key):
                bad = json.loads(before)
                bad[key] = value
                payload = json.dumps(bad).encode("utf-8")
                result.progress_path.write_bytes(payload)
                with self.assertRaises(ProgressError):
                    process_pdf(self.pdf, self.output, config=config)
                self.assertEqual(result.progress_path.read_bytes(), payload)
                self.assertFalse(lock.exists())
        result.progress_path.write_bytes(before)
        for file in [result.pages[0].output_file, result.pages[1].output_file, result.output_dir / "document.md"]:
            original = file.read_bytes()
            for replacement in (None, b"tampered"):
                with self.subTest(file=file.name, replacement=replacement):
                    if replacement is None:
                        file.unlink()
                    else:
                        file.write_bytes(replacement)
                    with self.assertRaises(ProgressError):
                        process_pdf(self.pdf, self.output, config=config)
                    self.assertEqual(file.read_bytes() if file.exists() else None, replacement)
                    self.assertEqual(result.progress_path.read_bytes(), before)
                    self.assertFalse(lock.exists())
                    file.write_bytes(original)


@unittest.skipUnless(OCR_CACHE, "requires explicitly prepared models")
class LiveProcessingOCRTests(unittest.TestCase):
    def test_persisted_ocr_uses_shared_render_and_legacy_threshold(self):
        from rapidocr.utils.download_file import DownloadFile
        from pagewise_extract.providers import pdfium, rapidocr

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
                unresolved = rapidocr.Recognition("", "quality_unresolved", ("ocr_low_confidence",))
                with patch.object(rapidocr.RapidOCRProvider, "recognize", return_value=unresolved):
                    before = process_pdf(source, root / "out", config=config, run_id="recovered")
                recovered = process_pdf(source, root / "out", config=config, run_id="recovered")
            self.assertEqual(rendered.call_count, 4)
            self.assertEqual((result.status, result.pages[0].final_provider), ("ok", "rapidocr"))
            self.assertIn("Référence", result.pages[0].output_file.read_text(encoding="utf-8"))
            self.assertEqual(result.pages[0].layout_artifacts[0].page_number, 1)
            self.assertEqual(held.status, "failed")
            self.assertIn("below_minimum_ocr_characters", held.pages[0].attempts[-1].reasons)
            self.assertEqual((before.status, recovered.status, recovered.started_at),
                             ("failed", "ok", before.started_at))
            self.assertIn("Référence", recovered.pages[0].output_file.read_text(encoding="utf-8"))
