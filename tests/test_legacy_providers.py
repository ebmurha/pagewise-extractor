"""Controlled first-party vision transport through the persisted PDF API."""

import base64
import json
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from pagewise_extract import ConfigurationError, ExtractionConfig, ProgressError, process_pdf
from pagewise_extract.exceptions import ProviderError
from pagewise_extract.providers.ollama_vision import _request
from test_document import NOTICE, synthetic_pdf

DIGEST = "a" * 64
MODEL = "vision-test:latest"
CONFIG = ExtractionConfig(text_provider="pdfium", ocr_provider=None, force_fallback=True,
                          prefer_visual_tables=False, ollama_model=MODEL, render_dpi=72)


class TestServer(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request()

    def handle_request(self):
        server = self.server
        length = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(length)) if length else None
        server.calls.append((self.path, request))
        mode = server.mode
        if self.path == "/api/version":
            value = {"version": "0.17.4"}
        elif self.path == "/api/tags":
            entry = {"name": MODEL, "size": 10, "digest": server.digest}
            if mode == "remote":
                entry["remote_host"] = "https://invalid.example"
            value = {"models": [] if mode == "missing" else [entry]}
        elif self.path == "/api/show":
            value = {"capabilities": ["completion"] if mode == "not_vision" else ["vision"]}
        elif self.path == "/api/generate":
            server.generations += 1
            if mode == "delete_at_generation" or (mode == "partial" and server.generations == 2):
                self.send_error(404)
                return
            if mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "/api/pull")
                self.end_headers()
                return
            if mode == "slow":
                time.sleep(1.2)
            text = "<|ref|>text<|/ref|><|det|>[[10,20,30,40]]<|/det|>\nAccepted synthetic vision text."
            if mode == "retag_during_generation":
                server.digest = "b" * 64
                text = "Output from the replacement model."
            elif mode == "unclosed_reference":
                text = "<|ref|>Long metadata label with no recovered document text"
            elif mode == "unclosed_detection":
                text = "<|det|>[[10,20,30,40]] followed by a long metadata label"
            value = {"model": MODEL, "response": text,
                     "done": mode != "incomplete", "done_reason": "stop", "thinking": "ignore this"}
        else:
            self.send_error(400)
            return
        body = json.dumps(value).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


class OllamaTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.source = self.root / "source.pdf"
        self.source.write_bytes(synthetic_pdf(*[(NOTICE, False)] * 3))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TestServer)
        self.server.calls = []
        self.server.mode = "ok"
        self.server.digest = DIGEST
        self.server.generations = 0
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.config = replace(CONFIG, ollama_endpoint=f"127.0.0.1:{self.server.server_port}")

    def test_endpoint_consent_and_format(self):
        for endpoint in ("http://example.test", "http://8.8.8.8", "http://169.254.1.1", "http://192.168.1.2/a",
                         "http://guest:secret@127.0.0.1", "https://127.0.0.1:99999", "http://127.0.0.1?",
                         "http://[::1]extra"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ConfigurationError):
                replace(CONFIG, ollama_endpoint=endpoint, ollama_allow_remote=True,
                        ollama_allow_insecure_lan=True).validate()
        for allowed in (False, True):
            with self.assertRaises(ConfigurationError):
                replace(CONFIG, ollama_endpoint="http://192.168.1.2", ollama_allow_remote=allowed,
                        ollama_allow_insecure_lan=not allowed).validate()
        replace(CONFIG, ollama_endpoint="http://192.168.1.2", ollama_allow_remote=True,
                ollama_allow_insecure_lan=True).validate()
        replace(CONFIG, ollama_endpoint="https://example.test", ollama_allow_remote=True).validate()
        self.assertEqual(self.server.calls, [])

    def test_resume_refuses_changed_model_and_then_retries_only_failed_page(self):
        self.server.mode = "partial"
        with patch.dict("os.environ", {"HTTP_PROXY": "http://127.0.0.1:9", "OLLAMA_HOST": "invalid.example"}):
            result = process_pdf(self.source, self.root / "out", config=self.config)
        self.assertEqual(result.failed_pages, [2])
        status, vision = result.pages[0].attempts
        self.assertEqual((status.provider, status.status), ("pdfium", "skipped"))
        self.assertEqual((vision.version, vision.metadata["model_digest"]), ("0.17.4", DIGEST))
        self.assertEqual(result.pages[1].attempts[-1].metadata["model_digest"], DIGEST)
        payload, = [data for path, data in self.server.calls if path == "/api/generate"][:1]
        self.assertEqual(len(payload["images"]), 1)
        self.assertTrue(base64.b64decode(payload["images"][0]).startswith(b"\x89PNG\r\n"))
        self.assertIs(payload["stream"], False)
        self.assertEqual(payload["model"], MODEL)
        markdown = result.pages[0].output_file.read_text(encoding="utf-8")
        self.assertIn("Accepted synthetic vision text.", markdown)
        self.assertNotIn("10,20,30,40", markdown)
        self.assertNotIn("ignore this", markdown)
        success = result.pages[0].output_file.stat().st_mtime_ns
        checkpoint = result.progress_path.read_bytes()
        page_files = {page.output_file: page.output_file.read_bytes() for page in result.pages}
        self.server.mode = "ok"
        self.server.digest = "b" * 64
        with self.assertRaisesRegex(ProgressError, "model changed"):
            process_pdf(self.source, self.root / "out", config=self.config)
        self.assertEqual(self.server.generations, 3)
        self.assertEqual(result.progress_path.read_bytes(), checkpoint)
        self.server.digest = DIGEST
        self.server.mode = "retag_during_generation"
        with self.assertRaisesRegex(ProgressError, "model changed during generation"):
            process_pdf(self.source, self.root / "out", config=self.config)
        self.assertEqual(self.server.generations, 4)
        self.assertEqual(self.server.calls[-1][0], "/api/tags")
        self.assertEqual(result.progress_path.read_bytes(), checkpoint)
        self.assertEqual({path: path.read_bytes() for path in page_files}, page_files)
        self.server.mode = "ok"
        self.server.digest = DIGEST
        resumed = process_pdf(self.source, self.root / "out", config=self.config)
        self.assertEqual(resumed.status, "ok")
        self.assertEqual(self.server.generations, 5)
        self.assertEqual(result.pages[0].output_file.stat().st_mtime_ns, success)
        before = len(self.server.calls)
        process_pdf(self.source, self.root / "out", config=self.config)
        self.assertEqual(len(self.server.calls), before)

    def test_wire_refusals_and_timeout(self):
        self.source.write_bytes(synthetic_pdf((NOTICE, False)))
        for mode, reason, generated in (
            ("missing", "model_unavailable", 0), ("remote", "model_not_local", 0),
            ("not_vision", "model_not_vision", 0), ("delete_at_generation", "model_unavailable", 1),
            ("redirect", "http_failed", 1), ("incomplete", "invalid_generation", 1), ("slow", "timeout", 1),
            ("unclosed_reference", "invalid_generation", 1), ("unclosed_detection", "invalid_generation", 1),
        ):
            with self.subTest(mode=mode):
                self.server.mode = mode
                before = self.server.generations
                result = process_pdf(self.source, self.root / mode, config=replace(self.config, ollama_timeout_seconds=1))
                self.assertEqual(result.failed_pages, [1])
                self.assertEqual(result.pages[0].attempts[-1].reasons, [reason])
                self.assertEqual(self.server.generations - before, generated)
                self.assertNotIn("metadata label", result.pages[0].output_file.read_text(encoding="utf-8"))
        self.assertNotIn("/api/pull", {path for path, _ in self.server.calls})
        with self.assertRaises(ProviderError) as caught:
            _request(self.config.ollama_origin(), "/api/tags", time.monotonic() + 2, 10)
        self.assertEqual(caught.exception.reason, "response_limit")

    def test_disabled_vision_never_contacts_server(self):
        config = replace(self.config, force_fallback=False)
        self.assertEqual(process_pdf(self.source, self.root / "out", config=config).status, "ok")
        self.assertEqual(self.server.calls, [])
