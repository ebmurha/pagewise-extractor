"""Generate vision text using an already installed local Ollama model."""

from __future__ import annotations

import base64
import http.client
import json
import re
import socket
import threading
import time
from contextlib import closing
from pathlib import Path
from queue import Empty, Queue

from ..config import ExtractOptions, ExtractionConfig, _require_extra_python
from ..document import _read_source
from ..exceptions import DependencyMissingError, InvalidInputError, ProgressError, ProviderError
from ..images import _BoundedOutput, _ImageByteLimit
from ..models import ProviderCapability, ProviderResult
from ..progress import _unique_json_keys
from .base import PageExtractor, markdown_layout_artifacts, text_quality_status
from .pdfium import _PDFIUM_LOCK, open_pdf, render_raster

DEEPSEEK_TAG_RE = re.compile(r"<\|/?(?:ref|det)\|>")
DEEPSEEK_METADATA_RE = re.compile(
    r"<\|ref\|>[^<]*<\|/ref\|>|<\|det\|>\[\[[^<\]]+\]\]<\|/det\|>"
)
DEEPSEEK_LABEL_LINES = {
    "text", "title", "section_header", "sub_title", "caption", "footnote", "formula", "list_item", "table",
}
_MODEL_DIGEST = re.compile(r"[a-f0-9]{64}")
_SERVER_VERSION = re.compile(r"(\d{1,4})\.(\d{1,4})\.(\d{1,4})")
_IMAGE_BYTES = 16 * 1024 * 1024
_REQUEST_BYTES = 24 * 1024 * 1024
_RESPONSE_BYTES = 8 * 1024 * 1024
_METADATA_BYTES = 2 * 1024 * 1024


class OllamaFailure(ProviderError):
    def __init__(self, reason: str):
        super().__init__("The Ollama vision request failed.")
        self.reason = reason


class OllamaModelChanged(ProgressError):
    pass


def valid_ollama_identity(version, digest):
    return (isinstance(version, str) and bool(_SERVER_VERSION.fullmatch(version))
            and isinstance(digest, str) and bool(_MODEL_DIGEST.fullmatch(digest)))


class OllamaVisionExtractor(PageExtractor):
    name = "ollama"

    def __init__(self, expected_digest: str | None = None):
        self.expected_digest = expected_digest
        self.provenance: dict[str, str] = {}

    def validate(self, config: ExtractionConfig) -> ProviderCapability:
        config.ollama_origin()
        config.local_ollama_model()
        try:
            _require_extra_python("vision")
            from PIL import Image  # noqa: F401
        except (DependencyMissingError, ImportError, OSError) as exc:
            message = (str(exc) if isinstance(exc, DependencyMissingError)
                       else "Install pagewise-extract[vision] for Ollama page rendering.")
            return ProviderCapability(self.name, False, ["Pillow"], fatal=[message] if config.force_fallback else [],
                                      degraded=[] if config.force_fallback else [message])
        return ProviderCapability(self.name, True)

    def extract_page(
        self, pdf_path: Path | bytes, page_number: int, total_pages: int, config: ExtractionConfig,
    ) -> ProviderResult:
        self.provenance = {}
        deadline = time.monotonic() + config.ollama_timeout_seconds
        origin = config.ollama_origin()
        model = config.local_ollama_model()
        version, digest = _model_identity(origin, model, deadline)
        if self.expected_digest is not None and digest != self.expected_digest:
            raise OllamaModelChanged("The installed Ollama model changed. Use a separate run.")
        self.expected_digest = digest
        self.provenance = {"server_version": version, "model": model, "model_digest": digest}
        try:
            image = _render_png(pdf_path, page_number, config.render_dpi)
        except OllamaFailure:
            raise
        except (InvalidInputError, ProviderError, OSError, RuntimeError, ValueError):
            raise OllamaFailure("image_render_failed") from None
        result = _request(origin, "/api/generate", deadline, _RESPONSE_BYTES, {
            "model": model, "prompt": config.ollama_prompt, "images": [base64.b64encode(image).decode("ascii")],
            "stream": False, "options": {"num_predict": 2048, "temperature": 0},
        })
        if (result.get("done") is not True or result.get("done_reason") != "stop"
                or result.get("model") != model or not isinstance(result.get("response"), str) or _is_remote(result)):
            raise OllamaFailure("invalid_generation")
        # Ollama's generation response identifies a tag, so check its
        # installed digest again before treating the response as usable.
        try:
            generated_digest = _listed_model_digest(origin, model, deadline)
        except OllamaFailure:
            self.provenance = {}
            raise
        if generated_digest != digest:
            raise OllamaModelChanged("The installed Ollama model changed during generation. Use a separate run.")
        text = _normalize_ollama_output(result["response"])
        status = text_quality_status(
            text, config.min_ocr_chars, ok_status="ollama_ok", empty_status="ollama_empty",
            low_status="ollama_low_quality",
        )
        return ProviderResult(text=text, status=status, characters=len(text), metadata=self.provenance.copy(),
                              layout_artifacts=markdown_layout_artifacts(text, page_number))


def _render_png(source, number, dpi):
    limits = ExtractOptions()
    content = _read_source(source, limits.max_input_bytes)
    with _PDFIUM_LOCK, closing(open_pdf(content, limits.max_pdf_pages)) as document:
        with closing(document[number - 1]) as page, render_raster(page, dpi, limits.max_image_pixels) as image:
            try:
                with _BoundedOutput(_IMAGE_BYTES) as output:
                    image.save(output, "PNG")
                    return output.getvalue()
            except _ImageByteLimit:
                raise OllamaFailure("image_limit") from None


def _is_remote(record):
    return bool(record.get("remote_host") or record.get("remote_model") or record.get("cloud"))


def _model_identity(origin, model, deadline):
    version = _request(origin, "/api/version", deadline, _METADATA_BYTES).get("version")
    match = _SERVER_VERSION.fullmatch(version) if isinstance(version, str) else None
    if match is None or tuple(map(int, match.groups())) < (0, 13, 0):
        raise OllamaFailure("unsupported_server")
    digest = _listed_model_digest(origin, model, deadline)
    show = _request(origin, "/api/show", deadline, _METADATA_BYTES, {"model": model})
    capabilities = show.get("capabilities")
    if _is_remote(show) or not isinstance(capabilities, list) or "vision" not in capabilities:
        raise OllamaFailure("model_not_vision")
    return version, digest


def _listed_model_digest(origin, model, deadline):
    entries = _request(origin, "/api/tags", deadline, _METADATA_BYTES).get("models")
    if not isinstance(entries, list):
        raise OllamaFailure("invalid_model_listing")
    matches = [entry for entry in entries if isinstance(entry, dict) and entry.get("name", entry.get("model")) == model]
    if len(matches) != 1:
        raise OllamaFailure("model_unavailable")
    entry = matches[0]
    digest = entry.get("digest")
    if (_is_remote(entry) or not isinstance(digest, str) or not _MODEL_DIGEST.fullmatch(digest)
            or type(entry.get("size")) is not int or entry["size"] <= 0):
        raise OllamaFailure("model_not_local")
    return digest


def _request(origin, path, deadline, limit, data=None):
    try:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8") if data is not None else None
    except UnicodeError:
        raise OllamaFailure("invalid_request") from None
    if payload is not None and len(payload) > _REQUEST_BYTES:
        raise OllamaFailure("request_limit")
    scheme, host, port = origin
    timeout = deadline - time.monotonic()
    if timeout <= 0:
        raise OllamaFailure("timeout")
    factory = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    connection = factory(host, port, timeout=timeout)
    responses: Queue = Queue(maxsize=1)
    cancelled = threading.Event()
    connected = []

    def exchange():
        try:
            connection.connect()
            connected.append(connection.sock)
            if cancelled.is_set() or time.monotonic() >= deadline:
                return
            connection.request("GET" if data is None else "POST", path, body=payload,
                               headers={"Content-Type": "application/json", "Connection": "close"})
            with connection.getresponse() as response:
                if response.status != 200:
                    raise OllamaFailure("model_unavailable" if response.status == 404 else "http_failed")
                length = response.length
                if length is not None and length > limit:
                    raise OllamaFailure("response_limit")
                body = response.read(limit + 1)
                if len(body) > limit:
                    raise OllamaFailure("response_limit")
                if length is not None and length != len(body):
                    raise OllamaFailure("invalid_response")
            value = json.loads(body, object_pairs_hook=_unique_json_keys)
            if not isinstance(value, dict) or "error" in value:
                raise OllamaFailure("invalid_response")
        except OllamaFailure as exc:
            responses.put(exc)
        except TimeoutError:
            responses.put(OllamaFailure("timeout"))
        except (UnicodeError, ValueError, RecursionError):
            responses.put(OllamaFailure("invalid_response"))
        except (OSError, http.client.HTTPException):
            responses.put(OllamaFailure("transport_failed"))
        else:
            responses.put(value)
        finally:
            connection.close()

    # The wall clock includes DNS, TLS, headers, and the complete response.
    # Cancellation closes the connected socket, even while http.client is reading.
    threading.Thread(target=exchange, daemon=True).start()
    try:
        result = responses.get(timeout=max(0, deadline - time.monotonic()))
        if time.monotonic() >= deadline:
            raise OllamaFailure("timeout")
        if isinstance(result, OllamaFailure):
            raise result
        return result
    except Empty:
        raise OllamaFailure("timeout") from None
    finally:
        cancelled.set()
        if connected:
            try:
                connected[0].shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def _normalize_ollama_output(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    text = DEEPSEEK_METADATA_RE.sub("", text)
    if DEEPSEEK_TAG_RE.search(text):
        raise OllamaFailure("invalid_generation")
    text = re.sub(r"\n{3,}", "\n\n", text)
    cleaned_lines = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        if line.strip().lower() in DEEPSEEK_LABEL_LINES:
            continue
        cleaned_lines.append(line)
    return "\n".join(cleaned_lines).strip()
