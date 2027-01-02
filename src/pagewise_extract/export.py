"""Publish explicitly selected artifacts from a completed extraction."""

from __future__ import annotations

import ctypes
import errno
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

from .exceptions import ConfigurationError, ExportError
from .images import image_filename
from .markdown import page_filename, to_markdown, to_page_markdown
from .models import DocumentResult, ImageResult


def export_result(
    result: DocumentResult | ImageResult, destination, *,
    markdown: bool = False, pages: bool = False, images: bool = False,
) -> dict:
    """Write a new directory of selected outputs and return relative filenames."""
    if (not isinstance(result, (DocumentResult, ImageResult))
            or any(type(flag) is not bool for flag in (markdown, pages, images))
            or not (markdown or pages or images)):
        raise ConfigurationError("Select outputs to export from an extracted result.")
    document = result if isinstance(result, DocumentResult) else None
    collection = document.images if document is not None else result
    if (markdown or pages) and document is None:
        raise ConfigurationError("Markdown export requires a document result.")
    if pages and not document.page_refs:
        raise ConfigurationError("Page export requires physical PDF page references.")
    if images and collection is None:
        raise ConfigurationError("Image export requires an explicitly collected image result.")
    try:
        target = Path(destination)
        if "\0" in str(target) or ".." in target.parts or not target.name:
            raise ValueError
        if os.name == "nt" and any(
            component.endswith((".", " ")) or any(char in component for char in ':<>|"*?')
            or Path(component).is_reserved()
            for component in target.parts if component != target.anchor
        ):
            raise ValueError
        target = target.absolute()
    except (TypeError, ValueError, OSError):
        raise ExportError("Select a valid new export directory.") from None

    entries = {}
    files = {}
    receipt: dict = {}
    if images:
        receipt["images"] = files
        for artifact in collection.artifacts:
            name = image_filename(artifact)
            if name in entries or type(artifact.data) is not bytes:
                raise ExportError("Invalid or repeated image export name.")
            entries[name] = artifact.data
            files[artifact.id] = name
    if markdown:
        entries["document.md"] = to_markdown(document, image_files=files).encode("utf-8")
        receipt["markdown"] = "document.md"
    if pages:
        receipt["pages"] = []
        for ref in document.page_refs:
            body = to_page_markdown(document, ref.page_number, image_files=files)
            name = page_filename(ref.page_number)
            if name in entries:
                raise ExportError("Repeated physical page export name.")
            entries[name] = body.encode("utf-8")
            receipt["pages"].append(name)

    _publish(target, entries)
    return receipt


def _plain_directory(path: Path):
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise OSError("Export parent must be a real directory.")
    return info


def _checked_parent(target: Path):
    for directory in reversed(target.parents):
        info = _plain_directory(directory)
    if os.path.lexists(target):
        raise FileExistsError(target.name)
    return info


def _publish(target: Path, entries: dict[str, bytes]):
    parent_fd = None
    stage = None
    try:
        parent_info = _checked_parent(target)
        parent = target.parent
        if sys.platform.startswith("linux"):
            parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            if not os.path.samestat(parent_info, os.fstat(parent_fd)):
                raise OSError("Export parent changed.")
            parent = Path("/proc/self/fd") / str(parent_fd)
        stage = Path(tempfile.mkdtemp(prefix=".pagewise-export-", dir=parent))
        for name, payload in entries.items():
            _write_file(stage / name, payload)
        if not os.path.samestat(parent_info, _checked_parent(target)):
            raise OSError("Export parent changed.")
        _rename_new(stage, parent / target.name, parent_fd)
        stage = None
    except (OSError, ValueError, AttributeError):
        raise ExportError("Could not publish a new export directory. Check its parent and destination.") from None
    finally:
        try:
            if stage is not None:
                shutil.rmtree(stage)
        except FileNotFoundError:
            pass
        except OSError:
            raise ExportError("Could not clean up the export staging directory.") from None
        finally:
            if parent_fd is not None:
                os.close(parent_fd)


def _write_file(path: Path, payload: bytes):
    with path.open("xb") as stream:
        stream.write(payload)


def _rename_new(stage: Path, target: Path, parent_fd: int | None):
    if os.name == "nt":
        os.rename(stage, target)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform.startswith("linux"):
        # RENAME_NOREPLACE also rejects another process's empty directory.
        rename = libc.renameat2
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        status = rename(parent_fd, os.fsencode(stage.name), parent_fd, os.fsencode(target.name), 1)
    elif sys.platform == "darwin":
        rename = libc.renamex_np
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        status = rename(os.fsencode(stage), os.fsencode(target), 4)
    else:
        raise OSError(errno.ENOTSUP, "Exclusive directory rename is unavailable.")
    if status:
        raise OSError(ctypes.get_errno(), "Exclusive directory publication failed.")
