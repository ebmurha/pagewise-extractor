"""Local RapidOCR adapter shared by PDF pages and standalone images."""

from __future__ import annotations

import io
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from importlib.metadata import PackageNotFoundError, version
from numbers import Real
from pathlib import Path

from ..config import ExtractOptions, _require_extra_python
from ..exceptions import ConfigurationError, DependencyMissingError, InvalidInputError, ProviderError
from ..models import Diagnostic, ProviderAttempt, ProviderCapability, ProviderResult, RegionOutcome
from ..quality import assess_embedded_text
from .base import CONTRACT_VERSION, OCR_IMAGE_TYPES, ProviderRequest
from .ocr_models import RAPIDOCR_VERSION, prepared_paths

_RUNTIME_VERSION = "1.32.0"
_SESSIONS: OrderedDict[tuple, object] = OrderedDict()
# Serializing inference also bounds concurrent engine creation and eviction.
_SESSION_LOCK = threading.Lock()
OCR_ERRORS = {
    "ocr_timeout": "The local OCR time budget was reached.",
    "ocr_execution_failed": "RapidOCR could not process the image.",
    "ocr_invalid_result": "RapidOCR returned an invalid recognition result.",
    "ocr_render_limit": "The PDF page exceeds the OCR render pixel limit.",
    "ocr_render_failed": "PDFium could not render the page for OCR.",
}
_MIME_FORMAT = {"image/jpeg": "JPEG", "image/png": "PNG"}


def runtime_versions() -> tuple[str, str]:
    _require_extra_python("ocr")
    try:
        versions = (version("rapidocr"), version("onnxruntime"))
    except PackageNotFoundError:
        raise DependencyMissingError("Install pagewise-extract[ocr] to use local CPU OCR.") from None
    if versions != (RAPIDOCR_VERSION, _RUNTIME_VERSION):
        raise DependencyMissingError(
            f"Install pagewise-extract[ocr] with RapidOCR {RAPIDOCR_VERSION} "
            f"and CPU ONNX Runtime {_RUNTIME_VERSION} for this Python version."
        )
    return versions


def check_runtime(options: ExtractOptions) -> None:
    runtime_versions()
    try:
        import onnxruntime
        from omegaconf import flag_override  # noqa: F401
        from PIL import Image  # noqa: F401
        from rapidocr import ModelType, OCRVersion, RapidOCR
        from rapidocr.utils.typings import TaskType

        cpu_available = "CPUExecutionProvider" in onnxruntime.get_available_providers()
        size = ModelType(options.ocr_model.rsplit("-", 1)[-1])
        languages = RapidOCR.list_supported_langs(TaskType.REC, OCRVersion.PPOCRV6, size)
    except Exception:
        raise DependencyMissingError(
            "Local OCR dependencies could not be imported. Reinstall pagewise-extract[ocr] "
            "in a compatible CPU Python environment."
        ) from None
    if not cpu_available:
        raise DependencyMissingError("ONNX Runtime has no CPU execution provider.")
    if options.language not in languages:
        raise ConfigurationError("The selected PP-OCRv6 model does not support this language code.")


@dataclass(frozen=True, slots=True)
class Recognition:
    text: str
    status: str
    reasons: tuple[str, ...] = ()
    confidence: float | None = None
    invoked: bool = False

    def attempt(self, page_number: int | None = None) -> ProviderAttempt:
        return ProviderAttempt(
            "rapidocr", self.status, version=RAPIDOCR_VERSION, page_number=page_number,
            reasons=list(self.reasons), confidence=self.confidence,
        )


class RapidOCRProvider:
    id = "rapidocr"
    version = RAPIDOCR_VERSION
    contract_version = CONTRACT_VERSION
    input_types = OCR_IMAGE_TYPES
    capabilities = ("text",)

    def validate(self, options: ExtractOptions) -> ProviderCapability:
        if options.provider_config:
            raise ConfigurationError("RapidOCR uses the named OCR options.")
        check_runtime(options)
        self._paths = prepared_paths(options)
        return ProviderCapability(self.id, True)

    def extract(self, request: ProviderRequest) -> ProviderResult:
        deadline = time.monotonic() + request.options.ocr_timeout
        options = request.options
        prep = options.preprocessing
        limit = min(options.max_image_pixels, prep.max_image_pixels) if prep else options.max_image_pixels
        regions = []
        with _decode_image(request.content, request.source_type, limit) as image:
            if prep is None:
                outcome = self.recognize(image, options, deadline)
            else:
                outcome, regions = self.recognize_prepared(image, options, deadline)
        if outcome.status == "failed":
            raise ProviderError(OCR_ERRORS[outcome.reasons[0]])
        warnings = []
        if outcome.status != "ok":
            warnings.append(Diagnostic("ocr_unresolved", "Local OCR did not produce reliable text."))
        return ProviderResult(
            outcome.text, outcome.status, attempts=[outcome.attempt()], warnings=warnings, ocr_used=outcome.invoked,
            regions=regions,
        )

    def recognize_prepared(
        self, image, options: ExtractOptions, deadline: float, *, page_number=None, dpi=None, collect_raster=None,
    ):
        from ..preprocessing import _prepare
        from .pdfium import _PAGE_NUMBER

        outcomes = []
        regions = []
        with _prepare(image, options.preprocessing, page_number=page_number, dpi=dpi) as prepared:
            for region in prepared.regions:
                outcome = self.recognize(region.image, options, deadline)
                if page_number is not None and outcome.status == "ok" and _PAGE_NUMBER.fullmatch(outcome.text):
                    outcome = replace(outcome, text="", status="quality_unresolved", reasons=("ocr_page_number_only",))
                outcomes.append(outcome)
                regions.append(RegionOutcome(region.geometry, outcome.status, outcome.reasons))
            if collect_raster is not None:
                collect_raster(image, prepared)

        invoked = any(outcome.invoked for outcome in outcomes)
        scores = [outcome.confidence for outcome in outcomes if outcome.confidence is not None]
        confidence = min(scores, default=None)
        failure = next((outcome for outcome in outcomes if outcome.status == "failed"), None)
        if failure is None:
            failure = next((outcome for outcome in outcomes if outcome.status != "ok"), None)
        if failure is not None:
            return replace(failure, invoked=invoked, confidence=confidence), regions

        texts, offset = [], 0
        for index, outcome in enumerate(outcomes):
            text = outcome.text.replace("\r\n", "\n").replace("\r", "\n")
            texts.append(text)
            end = offset + len(text)
            regions[index] = replace(regions[index], start=offset, end=end)
            offset = end + 2
        return Recognition("\n\n".join(texts), "ok", confidence=confidence, invoked=invoked), regions

    def recognize(self, image, options: ExtractOptions, deadline: float) -> Recognition:
        key = (options.ocr_model, options.language, _RUNTIME_VERSION, self._paths)
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not _SESSION_LOCK.acquire(timeout=remaining):
            return Recognition("", "failed", ("ocr_timeout",))
        invoked = False
        try:
            engine = _SESSIONS.get(key)
            if engine is None:
                if len(_SESSIONS) >= 2:
                    _SESSIONS.popitem(last=False)
                engine = _new_engine(options.ocr_model, options.language, self._paths)
                _SESSIONS[key] = engine
            _SESSIONS.move_to_end(key)
            if time.monotonic() >= deadline:
                return Recognition("", "failed", ("ocr_timeout",))
            invoked = True
            output = engine(image)
            if time.monotonic() >= deadline:
                return Recognition("", "failed", ("ocr_timeout",), invoked=True)
            return replace(_assess_output(output, options.min_ocr_confidence), invoked=True)
        except Exception:
            return Recognition("", "failed", ("ocr_execution_failed",), invoked=invoked)
        finally:
            _SESSION_LOCK.release()


def _new_engine(model: str, language: str, paths: tuple[Path, ...]):
    import onnxruntime as ort
    from omegaconf import flag_override
    from rapidocr import EngineType, LangCls, LangDet, ModelType, OCRVersion, RapidOCR

    size = ModelType(model.rsplit("-", 1)[-1])
    engine = RapidOCR(params={
        "Global.log_level": "critical",
        "Global.text_score": 0.0,
        "EngineConfig.onnxruntime.intra_op_num_threads": 1,
        "EngineConfig.onnxruntime.inter_op_num_threads": 1,
        "Det.ocr_version": OCRVersion.PPOCRV6,
        "Det.model_type": size,
        "Det.lang_type": LangDet.MULTI,
        "Cls.ocr_version": OCRVersion.PPOCRV4,
        "Cls.model_type": ModelType.MOBILE,
        "Cls.lang_type": LangCls.CH,
        "Rec.ocr_version": OCRVersion.PPOCRV6,
        "Rec.model_type": size,
        "Rec.lang_type": language,
        **{f"{stage}.engine_type": EngineType.ONNXRUNTIME for stage in ("Det", "Cls", "Rec")},
        **{f"{stage}.model_path": str(path) for stage, path in zip(("Det", "Cls", "Rec"), paths)},
    })
    # Check the embedded dictionary in the same recognition session RapidOCR will reuse.
    # RapidOCR otherwise falls back to downloading a dictionary when metadata is absent.
    session_options = ort.SessionOptions()
    session_options.intra_op_num_threads = session_options.inter_op_num_threads = 1
    session_options.log_severity_level = 4
    recognition = ort.InferenceSession(str(paths[2]), sess_options=session_options, providers=["CPUExecutionProvider"])
    if not recognition.get_modelmeta().custom_metadata_map.get("character", "").strip():
        raise ProviderError("The prepared recognition model has no embedded character dictionary.")
    with flag_override(engine.cfg.Rec, "allow_objects", True):
        engine.cfg.Rec.session = recognition
    return engine


def _decode_image(content: bytes, source_type: str, max_pixels: int):
    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(content), formats=(_MIME_FORMAT[source_type],)) as image:
            if image.width * image.height > max_pixels:
                raise InvalidInputError("The source image exceeds max_image_pixels.")
            if getattr(image, "n_frames", 1) != 1:
                raise InvalidInputError("OCR requires a single-frame JPEG or PNG.")
            with ImageOps.exif_transpose(image) as oriented:
                if "A" not in oriented.getbands() and "transparency" not in oriented.info:
                    return oriented.convert("RGB")
                with oriented.convert("RGBA") as rgba, Image.new("RGB", rgba.size, "white") as background:
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    return background.copy()
    except (Image.DecompressionBombError, OSError, ValueError, SyntaxError):
        raise InvalidInputError("The source is not a readable JPEG or PNG within the image limits.") from None


def _assess_output(output, threshold: float) -> Recognition:
    lines, scores = output.txts, output.scores
    if lines is None and scores is None:
        return Recognition("", "quality_unresolved", ("ocr_no_text",))
    if not isinstance(lines, (list, tuple)) or not isinstance(scores, (list, tuple)):
        return Recognition("", "failed", ("ocr_invalid_result",))
    if len(lines) != len(scores) or len(lines) > 4096 or any(
        not isinstance(line, str) or len(line) > 4096 for line in lines
    ) or any(isinstance(score, bool) or not isinstance(score, Real) or not 0 <= score <= 1 for score in scores):
        return Recognition("", "failed", ("ocr_invalid_result",))
    if not lines:
        return Recognition("", "quality_unresolved", ("ocr_no_text",))
    confidence = round(float(min(scores)), 4)
    if min(scores) < threshold:
        return Recognition("", "quality_unresolved", ("ocr_low_confidence",), confidence)
    if sum(map(len, lines)) > 256_000:
        return Recognition("", "failed", ("ocr_invalid_result",))
    text = "\n".join(line.strip() for line in lines).strip()
    if not text or not any(char.isalnum() for char in text):
        return Recognition("", "quality_unresolved", ("ocr_no_text",), confidence)
    quality = assess_embedded_text(text, min_chars=0, prefer_visual_tables=False, table_count=None)
    reasons = tuple(quality.reasons) + (("unmapped_glyphs",) if "\ufffd" in text else ())
    if reasons:
        return Recognition("", "quality_unresolved", reasons, confidence)
    return Recognition(text, "ok", confidence=confidence)
