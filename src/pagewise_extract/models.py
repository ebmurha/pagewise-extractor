"""Structured models used by the public API and progress file."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import ExtractionConfig


@dataclass(slots=True)
class ProviderAttempt:
    provider: str
    status: str
    characters: int = 0
    duration_seconds: float | None = None
    error: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    version: str | None = None
    page_number: int | None = None
    reasons: list[str] = field(default_factory=list)
    confidence: float | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        for key in ("version", "page_number", "reasons"):
            if not data[key]:
                del data[key]
        if self.confidence is None:
            del data["confidence"]
        return data

    def document_dict(self) -> dict[str, Any]:
        data = {
            "provider": self.provider,
            "version": self.version,
            "status": self.status,
            "page_number": self.page_number,
            "reasons": list(self.reasons),
        }
        if self.confidence is not None:
            data["confidence"] = self.confidence
        return data

    def model_dump(self) -> dict[str, Any]:
        return self.to_dict()


@dataclass(slots=True)
class ProviderCapability:
    provider: str
    available: bool
    missing_python_packages: list[str] = field(default_factory=list)
    missing_binaries: list[str] = field(default_factory=list)
    degraded: list[str] = field(default_factory=list)
    fatal: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(slots=True)
class LayoutArtifact:
    kind: str
    page_number: int
    bbox: tuple[float, float, float, float] | None = None
    text: str | None = None
    rows: list[list[str]] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.bbox is not None:
            data["bbox"] = [round(value, 3) for value in self.bbox]
        return data

    def model_dump(self) -> dict[str, Any]:
        return self.to_dict()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "LayoutArtifact":
        bbox = data.get("bbox")
        return cls(
            kind=str(data.get("kind", "unknown")),
            page_number=int(data.get("page_number", 0)),
            bbox=tuple(float(value) for value in bbox) if bbox is not None else None,
            text=data.get("text"),
            rows=[list(map(str, row)) for row in data.get("rows", [])],
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(slots=True)
class ProviderResult:
    text: str
    status: str
    characters: int = 0
    metadata: dict[str, Any] = field(default_factory=dict)
    layout_artifacts: list[LayoutArtifact] = field(default_factory=list)
    contract_version: str = "1"
    page_refs: list[PageReference] = field(default_factory=list)
    warnings: list[Diagnostic] = field(default_factory=list)
    errors: list[Diagnostic] = field(default_factory=list)
    used_capabilities: tuple[str, ...] | None = None
    attempts: list[ProviderAttempt] | None = None
    ocr_used: bool = False
    regions: list[RegionOutcome] = field(default_factory=list)
    images: ImageResult | None = None


@dataclass(frozen=True, slots=True)
class RegionGeometry:
    logical_index: int
    source_size: tuple[int, int]
    bbox: tuple[int, int, int, int]
    prepared_size: tuple[int, int]
    transform: tuple[int, int, int, int, int, int]
    coordinate_space: str
    page_number: int | None = None
    render_dpi: int | None = None
    split_confidence: float | None = None


@dataclass(frozen=True, slots=True)
class RegionOutcome:
    geometry: RegionGeometry
    status: str
    reasons: tuple[str, ...]
    start: int | None = None
    end: int | None = None


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class PageReference:
    page_number: int
    start: int
    end: int
    status: str
    reasons: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class ImageArtifact:
    id: str
    kind: str
    source_sha256: str
    page_number: int
    mime_type: str
    width: int
    height: int
    payload_sha256: str
    data: bytes = field(repr=False)
    geometry: RegionGeometry | None = None
    limitations: tuple[str, ...] = ()

    @property
    def byte_length(self) -> int:
        return len(self.data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "kind": self.kind, "source_sha256": self.source_sha256,
            "page_number": self.page_number, "mime_type": self.mime_type, "width": self.width,
            "height": self.height, "byte_length": self.byte_length, "payload_sha256": self.payload_sha256,
            "geometry": asdict(self.geometry) if self.geometry is not None else None,
            "coordinate_space": self.geometry.coordinate_space if self.geometry is not None else "unavailable",
            "limitations": list(self.limitations),
        }


@dataclass(frozen=True, slots=True)
class ImageResult:
    source_sha256: str
    source_type: str
    status: str
    requested_kinds: tuple[str, ...]
    used_kinds: tuple[str, ...]
    visited_pages: tuple[int, ...]
    artifacts: tuple[ImageArtifact, ...]
    warnings: tuple[Diagnostic, ...] = ()
    errors: tuple[Diagnostic, ...] = ()
    max_inline_bytes: int = 8 * 1024 * 1024
    schema_version: str = field(default="1", init=False)

    def to_dict(self, *, inline: bool = False, files=None) -> dict[str, Any]:
        from .images import serialize_images

        return serialize_images(self, inline=inline, files=files)


@dataclass(slots=True)
class DocumentResult:
    source_sha256: str
    source_type: str
    status: str
    text: str
    page_refs: list[PageReference]
    attempts: list[ProviderAttempt]
    warnings: list[Diagnostic]
    errors: list[Diagnostic]
    requested_capabilities: list[str]
    used_capabilities: list[str]
    pages: list[dict[str, Any]] | None = None
    ocr: dict[str, Any] | None = None
    preprocessing: dict[str, Any] | None = None
    images: ImageResult | None = None
    layout_artifacts: list[LayoutArtifact] = field(default_factory=list)
    schema_version: str = field(default="1", init=False)

    def to_dict(self, *, inline_images: bool = False, image_files=None) -> dict[str, Any]:
        from dataclasses import replace

        data = asdict(replace(self, images=None, layout_artifacts=[]))
        del data["layout_artifacts"], data["images"]
        data["attempts"] = [attempt.document_dict() for attempt in self.attempts]
        if self.pages is None:
            del data["pages"]
        if self.ocr is None:
            del data["ocr"]
        if self.preprocessing is None:
            del data["preprocessing"]
        if self.images is not None:
            data["images"] = self.images.to_dict(inline=inline_images, files=image_files)
        if "layout" in self.requested_capabilities or "tables" in self.requested_capabilities:
            data["layout_artifacts"] = [artifact.to_dict() for artifact in self.layout_artifacts]
        return data


@dataclass(slots=True)
class PageExtractionResult:
    page_number: int
    status: str
    output_file: Path
    characters: int
    duration_seconds: float
    final_provider: str | None
    fallback_used: bool
    attempts: list[ProviderAttempt]
    layout_artifacts: list[LayoutArtifact] = field(default_factory=list)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["output_file"] = str(self.output_file)
        data["attempts"] = [attempt.to_dict() for attempt in self.attempts]
        data["layout_artifacts"] = [artifact.to_dict() for artifact in self.layout_artifacts]
        return data

    def model_dump(self) -> dict[str, Any]:
        return self.to_dict()


@dataclass(slots=True)
class ExtractionResult:
    input_pdf: Path
    output_dir: Path
    progress_path: Path
    extractor_version: str
    input_sha256: str
    total_pages: int
    pages: list[PageExtractionResult]
    failed_pages: list[int]
    status: str
    run_id: str
    schema_version: str
    started_at: datetime
    completed_at: datetime | None
    config_hash: str
    config_used: ExtractionConfig

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["input_pdf"] = str(self.input_pdf)
        data["output_dir"] = str(self.output_dir)
        data["progress_path"] = str(self.progress_path)
        data["started_at"] = self.started_at.isoformat()
        data["completed_at"] = self.completed_at.isoformat() if self.completed_at else None
        data["config_used"] = self.config_used.to_dict()
        data["pages"] = [page.to_dict() for page in self.pages]
        return data

    def model_dump(self) -> dict[str, Any]:
        return self.to_dict()


@dataclass(slots=True)
class EnvironmentReport:
    providers: dict[str, ProviderCapability]
    missing_python_packages: list[str] = field(default_factory=list)
    missing_binaries: list[str] = field(default_factory=list)
    degraded_capabilities: list[str] = field(default_factory=list)
    fatal_blockers: list[str] = field(default_factory=list)

    @property
    def has_fatal_errors(self) -> bool:
        return bool(self.fatal_blockers)

    @property
    def summary(self) -> str:
        if not self.fatal_blockers:
            return "Environment validation passed."
        return "; ".join(self.fatal_blockers)

    def to_dict(self) -> dict[str, Any]:
        return {
            "providers": {name: capability.to_dict() for name, capability in self.providers.items()},
            "missing_python_packages": self.missing_python_packages,
            "missing_binaries": self.missing_binaries,
            "degraded_capabilities": self.degraded_capabilities,
            "fatal_blockers": self.fatal_blockers,
            "has_fatal_errors": self.has_fatal_errors,
            "summary": self.summary,
        }
