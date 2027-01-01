# Configuration

Use `ExtractOptions` for document extraction. Pass an explicit JSON profile with `--profile PATH`. Command-line flags and Python overrides take precedence over profile values. Built-in defaults fill omitted fields.

```json
{
  "ocr": "auto",
  "language": "fr",
  "pagewise": true
}
```

```sh
pagewise-extract inspect --profile scan.json --ocr always --format json
pagewise-extract doctor --profile scan.json
pagewise-extract extract scan.pdf --profile scan.json --format json
```

`inspect` validates the settings and shows effective options. It substitutes status labels for configured cache paths and opaque provider settings. It never initializes the selected provider. `doctor` checks readiness for an explicitly selected route. An explicitly selected third-party provider may run its own availability check.

## Setup plans and profiles

```sh
pagewise-extract setup --plan --source . --features ocr --route ocr --package-manager pip --language fr
pagewise-extract setup --plan --source . --route ocr --profile-out scan.json --write-profile
```

The plan previews ordinary package-manager commands, distinguishes installation from explicit model preparation, and shows your first extraction command. The terminal wizard offers the same options. In automation, use `--plan --format json`. A profile is created only after the explicit write flag or terminal confirmation. To revise a profile, choose a new output path or edit your existing file.

## Durable PDF processing

`ExtractionConfig` and `pagewise-extract process` configure durable physical-page processing. Use `--text-provider pdfium --ocr-provider none --no-visual-tables` for native text and replace `none` with `rapidocr` to enable prepared local OCR. Select `--combined-markdown` to add a combined artifact.

The legacy chain supports a licensed PyMuPDF installation, an explicitly selected Marker executable with prepared models, and opt-in Ollama fallback. Pagewise passes the model cache to the Marker process and uses already prepared assets. Ollama uses the configured origin, rejects credential-bearing URLs, and requires explicit authorization for nonloopback endpoints. See the [provider settings](PACKAGING.md) and [resume contract](API.md).

For the released `pagewise-pdf-extractor` settings and environment variables, see the [v0.3.0 configuration reference](https://github.com/ebmurha/pagewise-extractor/blob/v0.3.0/docs/CONFIGURATION.md).
