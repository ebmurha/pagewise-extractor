# Environment checks

Use Python 3.10 or newer for the base wheel and Python 3.11 or newer for optional extras. The base wheel requires PDFium. Pillow, NumPy, RapidOCR and Docling are installed through the relevant [optional extras](PACKAGING.md). Legacy providers use explicitly installed runtimes.

```sh
pagewise-extract doctor
pagewise-extract doctor --ocr auto --language fr
pagewise-extract doctor --profile layout.json
```

The first command shows lightweight inventory. The second requires the CPU OCR runtime and matching prepared models. The last checks the selected route and its required assets. Exit status 4 identifies an unavailable dependency, capability, or provider. Run the preparation command shown by the diagnostic with the same language, model and cache. A corrupted model file is replaced only by explicit preparation.

Use `process --validate-environment` with your selected legacy flags to check local prerequisites. The explicit vision route checks the authorized model and endpoint when vision is attempted. Installation and explicit model preparation may use the network; native PDF and prepared RapidOCR extraction run locally. Third-party adapters can have their own requirements.

The [v0.3.0 setup guide](https://github.com/ebmurha/pagewise-extractor/blob/v0.3.0/docs/ENVIRONMENT.md) covers the published legacy command.
