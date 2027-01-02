"""Synthetic provider packaged independently for the installed-wheel test."""

import os
import subprocess
import sys

from pagewise_extract import ProviderError
from pagewise_extract.models import ProviderCapability, ProviderResult

_NOISY = os.environ.get("PAGEWISE_TEST_PROVIDER_OUTPUT") == "1"
if _NOISY:
    os.write(1, b"Provider loaded\n")


class ExampleProvider:
    id = "wheel-example"
    version = "0.1.0"
    contract_version = "1"
    input_types = ("text/plain",)
    capabilities = ("text",)

    def validate(self, options):
        if _NOISY:
            os.write(1, b"Provider validated\n")
        return ProviderCapability(self.id, True)

    def extract(self, request):
        if _NOISY:
            os.write(1, b"Provider extracting\n")
            subprocess.run([sys.executable, "-c", "print('Provider child progress')"], check=True)
        if request.content == b"provider failure":
            raise ProviderError("Synthetic provider failure.")
        return ProviderResult(request.content.decode("utf-8"), "ok")
