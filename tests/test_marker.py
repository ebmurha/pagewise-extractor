"""Controlled local checks for portable process cleanup and Marker routing."""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from unittest.mock import patch

from pagewise_extract import ExtractionConfig, ProgressError, process_pdf, validate_environment
from pagewise_extract.markdown import page_filename
from pagewise_extract.preprocessing import prepare_page_for_ocr
from pagewise_extract.providers import subprocesses
from pagewise_extract.providers.marker_ocr import PAGE_BREAK, _logical_page_headings, marker_profile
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

    @unittest.skipUnless(os.name == "posix", "tests cleanup of an isolated POSIX process group")
    def test_timeout_reaps_group_after_leader_exits(self):
        import fcntl

        descendant = """
import fcntl, os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGTERM, signal.SIG_IGN)
leader = int(sys.argv[1])
with open('owned.lock', 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    while os.getppid() == leader:
        time.sleep(0.01)
    Path('leader-exited').touch()
    time.sleep(6)
"""
        leader = (
            "import os, subprocess, sys;"
            "subprocess.Popen((sys.executable, '-c', sys.argv[1], str(os.getpid())))"
        )
        with tempfile.TemporaryDirectory() as directory, patch.object(subprocesses, "_TEARDOWN_SECONDS", 0.2):
            root = Path(directory)
            with self.assertRaises(CommandFailure) as caught:
                run_bounded((sys.executable, "-c", leader, descendant), b"", isolate=True, timeout=2,
                            stdout_limit=1024, stderr_limit=1024, cwd=root)
            self.assertEqual(caught.exception.reason, "timeout")
            self.assertTrue((root / "leader-exited").is_file())
            deadline = time.monotonic() + 1
            with (root / "owned.lock").open("r+") as lock:
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.fail("A descendant still holds the file after group cleanup.")
                        time.sleep(0.01)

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
    def test_logical_page_markers(self):
        self.assertEqual(_logical_page_headings("Plain text", 1), "Plain text")
        self.assertEqual(_logical_page_headings(f"{{0}}{PAGE_BREAK}\r\nFirst page", 1), "First page")
        self.assertEqual(_logical_page_headings(f"{{0}}{PAGE_BREAK}\nFirst\n{{1}}{PAGE_BREAK}\nSecond", 2),
                         "## Logical Page 1\n\nFirst\n\n## Logical Page 2\n\nSecond")
        for text, pages in ((f"{{bad}}{PAGE_BREAK}", 1), (PAGE_BREAK, 1),
                            (f"{{0}}{PAGE_BREAK}\nFirst\n{{bad}}{PAGE_BREAK}\n{{1}}{PAGE_BREAK}\nSecond", 2)):
            with self.subTest(text=text), self.assertRaises(CommandFailure) as caught:
                _logical_page_headings(text, pages)
            self.assertEqual(caught.exception.reason, "invalid_output")

    def existing_runtime(self, root, profile=None):
        profile = profile or marker_profile()
        installation = root / "installation"
        binary = installation / ("Scripts/marker_single.exe" if os.name == "nt" else "bin/marker_single")
        packages = installation / ("Lib/site-packages" if os.name == "nt" else "lib/python3.12/site-packages")
        binary.parent.mkdir(parents=True)
        binary.touch(mode=0o700)
        if os.name == "nt":
            binary.with_name("python.exe").touch()
        for name, version in profile.packages.items():
            metadata = packages / f"{name.replace('-', '_')}-{version}.dist-info"
            metadata.mkdir(parents=True)
            (metadata / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n", encoding="utf-8")
        cache = root / "models"
        for revision in profile.cache_revisions:
            model = cache / revision
            model.mkdir(parents=True)
            (model / "manifest.json").write_text('{"files":["file"]}', encoding="utf-8")
            (model / "file").write_bytes(b"placeholder")
        font = cache / profile.cache_font
        font.parent.mkdir(parents=True, exist_ok=True)
        font.write_bytes(b"placeholder")
        return replace(FORCED, marker_executable=binary, marker_model_cache_dir=cache, marker_accept_terms=True)

    def test_runtime_is_selected_read_only_with_explicit_opt_in(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            config = self.existing_runtime(root)
            before = sorted(root.rglob("*"))
            report = validate_environment(config)
            self.assertFalse(report.has_fatal_errors)
            self.assertTrue(report.providers["marker"].available)
            self.assertFalse(validate_environment(replace(config, marker_accept_terms=False)).providers["marker"].available)
            self.assertNotIn("marker_accept_terms", FORCED.to_dict())
            self.assertNotIn("marker_timeout_seconds", FORCED.to_dict())
            command = [sys.executable, "-B", "-m", "pagewise_extract.cli", "process", "--validate-environment",
                       "--text-provider", "pdfium", "--ocr-provider", "marker", "--force-ocr",
                       "--no-visual-tables", "--fallback-provider", "none", "--marker-accept-terms",
                       "--marker-timeout-seconds", "10", "--marker-model-cache-dir", str(config.marker_model_cache_dir),
                       "--marker-executable", str(config.marker_executable), "--format", "json"]
            response = subprocess.run(command, cwd=root, capture_output=True, text=True, timeout=10)
            self.assertEqual(response.returncode, 0, response.stderr)
            self.assertTrue(json.loads(response.stdout)["providers"]["marker"]["available"])
            self.assertEqual(sorted(root.rglob("*")), before)
            (config.marker_model_cache_dir / marker_profile().cache_revisions[0] / "file").unlink()
            self.assertFalse(validate_environment(config).providers["marker"].available)

    def test_profile_update_selects_a_new_version_without_adapter_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            original = self.existing_runtime(root / "original")
            resource = files("pagewise_extract.providers").joinpath("marker_profile.json")
            data = json.loads(resource.read_text(encoding="utf-8"))
            data["packages"]["marker-pdf"] = "9.99.1"
            data["cache_revisions"][0] = "layout/new-revision"
            path = root / resource.name
            path.write_text(json.dumps(data), encoding="utf-8")
            original = replace(original, marker_profile_path=path)
            updated = self.existing_runtime(root / "updated", marker_profile(original))
            updated = replace(updated, marker_profile_path=path)
            self.assertFalse(validate_environment(original).providers["marker"].available)
            self.assertTrue(validate_environment(updated).providers["marker"].available)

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
            "assert Path(os.environ['TORCHINDUCTOR_CACHE_DIR']).parent==Path.cwd();"
            "assert (Path.cwd()/'prepared-page.pdf').is_file();"
            "print('private console transcript', file=sys.stderr);"
            "p=Path(sys.argv[1])/'prepared-page'; p.mkdir(parents=True);"
            "text=sys.argv[2] or 'Accepted controlled content. ![image](https://invalid.example/a.png)';"
            "(p/'prepared-page.md').write_text(text, encoding='utf-8')"
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = self.existing_runtime(root)
            profile_path = root / "selected-profile.json"
            profile_bytes = files("pagewise_extract.providers").joinpath("marker_profile.json").read_bytes()
            profile_path.write_bytes(profile_bytes)
            config = replace(config, marker_profile_path=profile_path)
            pdf = root / "source.pdf"
            pdf.write_bytes(synthetic_pdf(*[(NOTICE, False)] * 3))
            work = []

            def controlled(argv, payload, **settings):
                work.append(settings["cwd"])
                if os.name == "nt":
                    self.assertEqual(Path(argv[0]), config.marker_executable.with_name("python.exe"))
                    self.assertEqual(argv[1:3], ("-I", "-c"))
                else:
                    self.assertEqual(Path(argv[0]), config.marker_executable)
                self.assertIn("--disable_multiprocessing", argv)
                self.assertIn("--disable_image_extraction", argv)
                output = argv[argv.index("--output_dir") + 1]
                malformed = f"{{bad}}{PAGE_BREAK}" if len(work) == 2 else ""
                return run_bounded((sys.executable, "-I", "-c", child, output, malformed), payload, **settings)

            with (patch.dict(os.environ, {"PAGEWISE_FAKE_SECRET": "secret"}),
                  patch(f"{ADAPTER}.run_bounded", side_effect=controlled),
                  patch("pagewise_extract.api.PyMuPDFTextExtractor.extract_page") as native):
                first = process_pdf(pdf, root / "out", config=config)
                self.assertEqual(first.failed_pages, [2])
                pages = [first.output_dir / page_filename(number) for number in range(1, 4)]
                successful = {path: path.stat().st_mtime_ns for path in pages if "Accepted" in path.read_text("utf-8")}
                self.assertEqual(len(successful), 2)
                progress = first.progress_path.read_text("utf-8")
                self.assertEqual(json.loads(progress)["config_used"]["marker_profile_sha256"],
                                 hashlib.sha256(profile_bytes).hexdigest())
                self.assertNotIn("private console transcript", progress)
                self.assertIn("invalid_output", progress)
                self.assertNotIn(PAGE_BREAK, pages[1].read_text("utf-8"))
                self.assertIn(marker_profile().version, progress)
                second = process_pdf(pdf, root / "out", config=config)
                self.assertEqual(second.status, "ok")
                self.assertEqual(len(work), 4)
                self.assertEqual({path: path.stat().st_mtime_ns for path in successful}, successful)
                self.assertTrue(all(not path.exists() for path in work))
                self.assertTrue(all("![image](https://" not in path.read_text("utf-8") for path in pages))
                self.assertTrue(json.loads(second.progress_path.read_bytes())["completed_at"])
                profile_path.write_bytes(profile_bytes + b"\n")
                with self.assertRaises(ProgressError):
                    process_pdf(pdf, root / "out", config=config)
                native.assert_not_called()
