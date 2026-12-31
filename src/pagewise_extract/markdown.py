"""Markdown output helpers."""

import re
from dataclasses import replace
from pathlib import Path

from .exceptions import ConfigurationError
from .models import DocumentResult, LayoutArtifact

PAGE_FILENAME_TEMPLATE = "page_{page:04d}.md"
FAILURE_PLACEHOLDER = "OCR FAILED"
_HTML_OPENING = re.compile(r"<(?=/?[a-z][a-z0-9-]*(?::[a-z][a-z0-9-]*)?(?:[\s/>]|$)|[!?])", re.IGNORECASE)


def page_filename(page_number: int) -> str:
    return PAGE_FILENAME_TEMPLATE.format(page=page_number)


def write_page_markdown(
    output_dir: Path,
    page_number: int,
    content: str,
    layout_artifacts: list[LayoutArtifact] | None = None,
) -> Path:
    page_path = output_dir / page_filename(page_number)
    page_path.write_text(_page_body(page_number, content, layout_artifacts), encoding="utf-8")
    return page_path


def _page_body(page_number, content, layout_artifacts):
    body = f"# Page {page_number}\n\n{content.strip()}\n"
    if layout_artifacts:
        body = f"{body}\n{_layout_artifacts_markdown(layout_artifacts, content)}\n"
    return body


def write_failure_markdown(output_dir: Path, page_number: int, error_message: str) -> Path:
    page_path = output_dir / page_filename(page_number)
    page_path.write_text(_failure_body(page_number, error_message), encoding="utf-8")
    return page_path


def _failure_body(page_number: int, error_message: str) -> str:
    return f"# Page {page_number}\n\n{FAILURE_PLACEHOLDER}\n\nError: {error_message}\n"


def _layout_artifacts_markdown(
    layout_artifacts: list[LayoutArtifact],
    page_content: str = "",
) -> str:
    lines = ["## Layout Artifacts", ""]
    for index, artifact in enumerate(layout_artifacts, start=1):
        bbox = f" bbox={list(artifact.to_dict().get('bbox') or [])}" if artifact.bbox else ""
        lines.append(f"- {index}. `{artifact.kind}`{bbox}")
        if artifact.kind == "table" and artifact.text and artifact.text.strip() not in page_content:
            lines.extend(["", artifact.text.strip(), ""])
        elif artifact.kind != "table" and artifact.text:
            lines.append(f"  - text: {artifact.text.strip()}")
    return "\n".join(lines).rstrip()


def _supplement(result, page, content):
    seen = set()
    artifacts = []
    for artifact in result.layout_artifacts:
        if (not isinstance(artifact, LayoutArtifact) or (page is not None and artifact.page_number != page)
                or artifact.kind == "logical_page"):
            continue
        text = artifact.text.strip() if isinstance(artifact.text, str) else ""
        represented = artifact.metadata.get("in_page_text") is True
        if represented:
            key = (artifact.kind, artifact.metadata.get("item_id"))
        else:
            key = (artifact.kind, text or tuple(artifact.bbox or ()))
        if key not in seen:
            seen.add(key)
            artifacts.append(replace(artifact, text=None) if represented or (text and text in content) else artifact)
    return artifacts


def _image_links(result, page_number, files):
    if result.images is None or not files:
        return ""
    from .images import image_filename

    links = []
    for artifact in result.images.artifacts:
        if artifact.page_number == page_number and artifact.id in files:
            filename = image_filename(artifact)
            if files[artifact.id] != filename:
                raise ConfigurationError("Invalid relative image export reference.")
            links.append(f"![Page {page_number} {artifact.kind.replace('_', ' ')}]({filename})")
    return "\n".join(links)


def _inert_source_markup(body: str) -> str:
    # One opener covers both inline and reference Markdown images.
    body = body.replace("![", r"!\[")
    return _HTML_OPENING.sub("&lt;", body)


def to_page_markdown(result: DocumentResult, page_number: int, *, image_files=None) -> str:
    """Serialize one physical page from its existing text span."""
    if (not isinstance(result, DocumentResult) or result.source_type != "application/pdf"
            or type(page_number) is not int or not 1 <= page_number <= len(result.page_refs)):
        raise ConfigurationError("Page Markdown requires an available physical PDF page.")
    ref = result.page_refs[page_number - 1]
    if ref.page_number != page_number:
        raise ConfigurationError("Invalid physical PDF page references.")
    text = result.text[ref.start:ref.end]
    if ref.status == "ok":
        artifacts = _supplement(result, page_number, text)
    else:
        text = {"blank": "_Blank page._", "quality_unresolved": "_Page held: unresolved text._",
                "failed": "_Page held: extraction failed._"}.get(ref.status, "_Page held._")
        artifacts = []
    body = _inert_source_markup(_page_body(page_number, text, artifacts))
    links = _image_links(result, page_number, image_files)
    return f"{body.rstrip()}\n\n{links}\n" if links else body


def to_markdown(result: DocumentResult, *, image_files=None) -> str:
    """Serialize a document in physical page order without reading its source."""
    if not isinstance(result, DocumentResult):
        raise ConfigurationError("Markdown serialization requires a DocumentResult.")
    if result.page_refs:
        return "\n\n".join(to_page_markdown(result, ref.page_number, image_files=image_files).rstrip()
                           for ref in result.page_refs) + "\n"
    if result.text.strip():
        text = result.text.rstrip()
        artifacts = _supplement(result, None, text)
        if artifacts:
            text += "\n\n" + _layout_artifacts_markdown(artifacts, text)
        return _inert_source_markup(text) + "\n"
    return "_Document held: unresolved text._\n"
