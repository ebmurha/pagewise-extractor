"""Synthetic provider packaged independently for the installed-wheel test."""

from pagewise_extract.models import ProviderCapability, ProviderResult


class ExampleProvider:
    id = "wheel-example"
    version = "0.1.0"
    contract_version = "1"
    input_types = ("text/plain",)
    capabilities = ("text",)

    def validate(self, options):
        return ProviderCapability(self.id, True)

    def extract(self, request):
        return ProviderResult(request.content.decode("utf-8"), "ok")
