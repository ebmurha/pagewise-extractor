"""Controlled local checks for portable process cleanup and Marker routing."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pagewise_extract import ExtractionConfig, process_pdf, validate_environment
from pagewise_extract.markdown import page_filename
from pagewise_extract.preprocessing import prepare_page_for_ocr
from pagewise_extract.providers import subprocesses
from pagewise_extract.providers.marker_ocr import MARKER_VERSION, MarkerRuntime
from pagewise_extract.providers.subprocesses import CommandFailure, run_bounded
from test_document import NOTICE, synthetic_pdf

FORCED = ExtractionConfig(text_provider="pdfium", ocr_provider="marker", force_ocr=True,
                          prefer_visual_tables=False, fallback_provider=None, marker_render_dpi=72)
ADAPTER = "pagewise_extract.providers.marker_ocr"


class ProcessLifecycleTests(unittest.TestCase):
    def test_child_exits_and_pipes_close_on_success_and_failure(self):
        for code, reason in (
            ("print('success')", None),
            ("import sys; sys.exit(5)", "exit_failed"),
            ("import time; time.sleep(60)", "timeout"),
            ("import sys,time; sys.stdout.write('x'*8192); sys.stdout.flush(); time.sleep(60)", "stdout_limit"),
            ("import sys,time; sys.stderr.write('x'*8192); sys.stderr.flush(); time.sleep(60)", "stderr_limit"),
        ):
            with self.subTest(reason=reason):
                process = self.run_child(code, reason)
                if reason == "timeout":
                    self.assertNotEqual(process.returncode, 0)
        with self.assertRaises(CommandFailure) as caught:
            run_bounded(("invalid\0executable",), b"", timeout=1, stdout_limit=100, stderr_limit=100)
        self.assertEqual(caught.exception.reason, "launch_failed")

    def test_interrupt_reaps_child_and_preserves_interrupt(self):
        self.run_child("import time; time.sleep(60)", KeyboardInterrupt)

    @unittest.skipUnless(os.name == "posix", "tests POSIX signal escalation")
    def test_uncooperative_child_is_killed_after_grace(self):
        code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)"
        with patch.object(subprocesses, "_TEARDOWN_SECONDS", 0.1):
            process = self.run_child(code, "timeout")
        self.assertEqual(process.returncode, -9)

    def run_child(self, code, reason):
        processes = []
        spawn = subprocess.Popen

        def capture(*args, **kwargs):
            child = spawn(*args, **kwargs)
            processes.append(child)
            return child

        started = time.monotonic()
        with patch.object(subprocesses.subprocess, "Popen", side_effect=capture):
            def run():
                return run_bounded((sys.executable, "-c", code), b"", isolate=True,
                                   timeout=1, stdout_limit=1024, stderr_limit=1024)

            if reason is KeyboardInterrupt:
                with patch.object(subprocesses.Queue, "get", side_effect=KeyboardInterrupt), self.assertRaises(reason):
                    run()
            elif reason:
                with self.assertRaises(CommandFailure) as caught:
                    run()
                self.assertEqual(caught.exception.reason, reason)
            else:
                self.assertEqual(run().strip(), b"success")
        self.assertLess(time.monotonic() - started, 6)
        child, = processes
        self.assertIsNotNone(child.returncode)
        self.assertTrue(all(pipe.closed for pipe in (child.stdin, child.stdout, child.stderr)))
        return child


class MarkerTests(unittest.TestCase):
    def test_runtime_is_selected_read_only_and_stays_disabled(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            venv = root / "runtime"
            binary = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            packages = venv / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")
            binary.parent.mkdir(parents=True)
            binary.touch()
            (venv / "pyvenv.cfg").touch()
            for name, version in (("marker_pdf", "2.2.1"), ("indra_ocr", "1.2.0"), ("surya_ocr", "0.24.0")):
                metadata = packages / f"{name}-{version}.dist-info"
                metadata.mkdir(parents=True)
                (metadata / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n", encoding="utf-8")
            before = sorted(root.rglob("*"))
            config = replace(FORCED, marker_model_cache_dir=root, marker_accept_terms=True)
            report = validate_environment(config)
            self.assertFalse(report.providers["marker"].available)
            self.assertIn("qualification", report.fatal_blockers[0])
            self.assertEqual(sorted(root.rglob("*")), before)
            self.assertNotIn("marker_accept_terms", FORCED.to_dict())
            self.assertNotIn("marker_timeout_seconds", FORCED.to_dict())
            command = [sys.executable, "-B", "-m", "pagewise_extract.cli", "process", "--validate-environment",
                       "--text-provider", "pdfium", "--ocr-provider", "marker", "--force-ocr",
                       "--no-visual-tables", "--fallback-provider", "none", "--marker-accept-terms",
                       "--marker-timeout-seconds", "10", "--marker-model-cache-dir", str(root), "--format", "json"]
            response = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(response.returncode, 4, response.stderr)
            self.assertIn("qualification", json.dumps(json.loads(response.stdout)))
            self.assertEqual(sorted(root.rglob("*")), before)

    def test_raster_pdf_is_lossless_with_rotated_crop(self):
        try:
            from PIL import Image  # noqa: F401
            import numpy  # noqa: F401
        except ImportError:
            self.skipTest("requires the preprocessing extra")
        import pypdfium2 as pdfium
        from pagewise_extract.providers.pdfium import render_raster

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "cropped.pdf"
            output = root / "raster.pdf"
            with pdfium.PdfDocument(synthetic_pdf((NOTICE, False))) as doc:
                with closing(doc[0]) as page:
                    page.set_cropbox(48, 48, 500, 648)
                    page.set_rotation(90)
                doc.save(source)
            prepared = prepare_page_for_ocr(source, 1, output, dpi=144, detect_two_up=False)
            artifact, = prepared.artifacts
            self.assertEqual(artifact.metadata["coordinate_space"], "pdf_page_raster_pixels")
            with pdfium.PdfDocument(source) as original, pdfium.PdfDocument(output) as converted:
                with closing(original[0]) as before, closing(converted[0]) as after:
                    self.assertEqual(after.get_size(), (600, 452))
                    with render_raster(before, 144, 16_000_000) as first, render_raster(after, 144, 16_000_000) as second:
                        self.assertEqual(artifact.bbox, (0, 0, *first.size))
                        with first.convert("RGB") as expected, second.convert("RGB") as actual:
                            self.assertEqual(expected.tobytes(), actual.tobytes())

    def test_partial_marker_failure_and_selective_retry(self):
        try:
            import numpy  # noqa: F401
            from PIL import Image  # noqa: F401
        except ImportError:
            self.skipTest("requires the preprocessing extra")
        child = (
            "import os,sys; from pathlib import Path;"
            "assert 'PAGEWISE_FAKE_SECRET' not in os.environ;"
            "assert os.environ['HF_HUB_OFFLINE']=='1';"
            "assert (Path.cwd()/'prepared-page.pdf').is_file();"
            "print('private console transcript', file=sys.stderr);"
            "sys.exit(7) if sys.argv[2]=='fail' else None;"
            "p=Path(sys.argv[1])/'prepared-page'; p.mkdir(parents=True);"
            "(p/'prepared-page.md').write_text('Accepted controlled content. '"
            "'![image](https://invalid.example/a.png)', encoding='utf-8')"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf = root / "source.pdf"
            pdf.write_bytes(synthetic_pdf(*[(NOTICE, False)] * 3))
            work = []

            def controlled(argv, payload, **settings):
                work.append(settings["cwd"])
                self.assertIn("--disable_multiprocessing", argv)
                self.assertIn("--disable_image_extraction", argv)
                output = argv[argv.index("--output_dir") + 1]
                status = "fail" if len(work) == 2 else "ok"
                return run_bounded((sys.executable, "-I", "-c", child, output, status), payload, **settings)

            with (patch.dict(os.environ, {"PAGEWISE_FAKE_SECRET": "secret"}),
                  patch(f"{ADAPTER}._authorized_runtime", return_value=MarkerRuntime(Path(sys.executable), root)),
                  patch(f"{ADAPTER}.run_bounded", side_effect=controlled),
                  patch("pagewise_extract.api.PyMuPDFTextExtractor.extract_page") as native):
                first = process_pdf(pdf, root / "out", config=FORCED)
                self.assertEqual(first.failed_pages, [2])
                pages = [first.output_dir / page_filename(number) for number in range(1, 4)]
                successful = {path: path.stat().st_mtime_ns for path in pages if "Accepted" in path.read_text("utf-8")}
                self.assertEqual(len(successful), 2)
                progress = first.progress_path.read_text("utf-8")
                self.assertNotIn("private console transcript", progress)
                self.assertIn("exit_failed", progress)
                self.assertIn(MARKER_VERSION, progress)
                second = process_pdf(pdf, root / "out", config=FORCED)
                self.assertEqual(second.status, "ok")
                self.assertEqual(len(work), 4)
                self.assertEqual({path: path.stat().st_mtime_ns for path in successful}, successful)
                self.assertTrue(all(not path.exists() for path in work))
                self.assertTrue(all("![image](https://" not in path.read_text("utf-8") for path in pages))
                self.assertTrue(json.loads(second.progress_path.read_bytes())["completed_at"])
                native.assert_not_called()
