"""Versioned JSON adapter for an explicitly configured local command."""

from __future__ import annotations

import base64
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path

from ..config import ExtractOptions
from ..exceptions import ConfigurationError, DependencyMissingError, ProviderError
from ..models import Diagnostic, PageReference, ProviderCapability, ProviderResult
from .base import CONTRACT_VERSION, ProviderRequest
from .subprocesses import run_bounded


@dataclass(frozen=True, slots=True)
class CommandProvider:
    id: str
    version: str
    argv: tuple[str, ...]
    input_types: tuple[str, ...]
    capabilities: tuple[str, ...] = ("text",)
    timeout: float = 30
    stdout_limit: int = 16 * 1024 * 1024
    stderr_limit: int = 64 * 1024
    contract_version: str = CONTRACT_VERSION

    def _executable(self) -> str | None:
        executable = shutil.which(self.argv[0])
        if executable and os.name == "nt" and Path(executable).suffix.lower() not in {".exe", ".com"}:
            raise ConfigurationError("Configure a Windows executable, such as python.exe with a script argument.")
        return os.path.abspath(executable) if executable else None

    def validate(self, options: ExtractOptions) -> ProviderCapability:
        if options.provider_config:
            raise ConfigurationError("Put command configuration in the fixed argv.")
        if not isinstance(self.argv, tuple) or not self.argv or not self.argv[0] or any(
            not isinstance(arg, str) or "\0" in arg for arg in self.argv
        ):
            raise ConfigurationError("Configure a fixed executable and argument tuple.")
        if type(self.timeout) not in (int, float) or not 0 < self.timeout <= 1e9 or any(
            type(limit) is not int or limit <= 0 for limit in (self.stdout_limit, self.stderr_limit)
        ):
            raise ConfigurationError("Set positive command timeout and output limits.")
        executable = self._executable()
        return ProviderCapability(self.id, executable is not None)

    def extract(self, request: ProviderRequest) -> ProviderResult:
        executable = self._executable()
        if executable is None:
            raise DependencyMissingError("The configured provider command could not be found.")
        payload = json.dumps({
            "contract_version": CONTRACT_VERSION,
            "source_type": request.source_type,
            "source_sha256": request.source_sha256,
            "content_base64": base64.b64encode(request.content).decode("ascii"),
            "requested_capabilities": list(request.capabilities),
        }, separators=(",", ":")).encode("utf-8")
        stdout = run_bounded(
            (executable, *self.argv[1:]), payload, timeout=self.timeout,
            stdout_limit=self.stdout_limit, stderr_limit=self.stderr_limit,
        )
        return _decode_result(stdout, request.options.max_pdf_pages)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate fields")
    return result


def _items(values, limit: int, model) -> list:
    if not isinstance(values, list) or len(values) > limit:
        raise ValueError("Invalid collection")
    return [model(**value) for value in values]


def _decode_result(stdout: bytes, max_pdf_pages: int) -> ProviderResult:
    try:
        data = json.loads(stdout.decode("utf-8"), object_pairs_hook=_unique_fields)
        if not isinstance(data, dict) or set(data) - {
            "contract_version", "status", "text", "page_refs", "warnings", "errors", "used_capabilities",
        }:
            raise ValueError("Invalid result envelope")
        return ProviderResult(
            text=data["text"],
            status=data["status"],
            contract_version=data["contract_version"],
            page_refs=_items(data.get("page_refs", []), max_pdf_pages, PageReference),
            warnings=_items(data.get("warnings", []), 100, Diagnostic),
            errors=_items(data.get("errors", []), 100, Diagnostic),
            used_capabilities=data.get("used_capabilities"),
        )
    except (KeyError, TypeError, ValueError, RecursionError):
        raise ProviderError("The provider command returned an invalid JSON result.") from None
