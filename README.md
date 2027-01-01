# Pagewise Extract

Extract text from PDFs and scans with a Python API or CLI. Start with embedded PDF text, add local OCR or layout analysis when needed, and trace the result back to the source hash and physical pages.

[![CI](https://img.shields.io/github/actions/workflow/status/ebmurha/pagewise-extractor/ci.yml?branch=main)](https://github.com/ebmurha/pagewise-extractor/actions/workflows/ci.yml)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue)](https://www.python.org/)
[![Apache 2.0](https://img.shields.io/badge/license-Apache%202.0-blue)](https://www.apache.org/licenses/LICENSE-2.0)

[Quick start](#quick-start) · [Capabilities](#capabilities) · [Local OCR](#local-ocr) · [Configuration](#configuration) · [Migration](#migration)

## Quick start

Use Python 3.10 or newer. Install the development build from the root of this checkout in your environment. Place a text-bearing PDF named `input.pdf` in the working directory.

```sh
python -m pip install .
pagewise-extract extract input.pdf
```

The command prints document text. Request JSON for source identity, physical page references, status, and provider attempts. Add `--pagewise` for grouped page text.

```sh
pagewise-extract extract input.pdf --format json --pagewise
```

The Python API accepts a path, bytes, or a seekable binary stream.

```python
from pagewise_extract import ExtractOptions, extract

result = extract("input.pdf", options=ExtractOptions(pagewise=True))
print(result.text)
print(result.to_dict()["page_refs"])
```

Use `extract` for an in-memory result. Add `--export-dir output --export-markdown --export-pages` to write Markdown explicitly. Use `process` for a durable run with one file per physical page, a checkpoint, and selective recovery. [API and output formats](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/API.md)

## Capabilities

| Task | Input | Provider | Install from checkout |
| --- | --- | --- | --- |
| Read embedded text | PDF | PDFium | `.` |
| Read a scan | PDF, single-frame JPEG or PNG | RapidOCR on CPU | `.[ocr]` |
| Prepare ordered raster regions | PDF page or image | PDFium, Pillow, NumPy | `.[preprocessing]` |
| Collect original embedded JPEGs | PDF | PDFium | `.` |
| Decode images, render pages, or crop | PDF | PDFium and Pillow | `.[images]` |
| Extract structured layout and tables | PDF | Docling on CPU | `.[docling]` with prepared assets |
| Use a caller-managed provider | PDF | PyMuPDF, Marker, or Ollama | See the setup guide |

For image collection alone, run `pagewise-extract images input.pdf`. For Docling’s CPU install, independent providers, and existing Marker or Ollama environments, follow the [packaging and provider guide](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/PACKAGING.md).

## Local OCR

From the checkout, install the extra and explicitly prepare the default PP-OCRv6 Small assets. The model files total about 32 MB separately from the Python runtime.

```sh
python -m pip install ".[ocr]"
pagewise-extract models prepare --language en
pagewise-extract extract scan.pdf --ocr auto --language en --format json
```

`--ocr auto` uses embedded text when it passes the quality checks and attempts OCR for held pages. Use `--ocr always` for a known scan. The same route accepts `scan.png` or `scan.jpg`. Use matching `--model-cache` settings across preparation and extraction.

## Configuration

`pagewise-extract setup` offers a terminal checklist and previews the package-manager commands. An equivalent noninteractive preview from a checkout is:

```sh
pagewise-extract setup --plan --source . --features ocr --route ocr --language en
```

Setup can write a new JSON profile with explicit confirmation. `inspect --format json` shows effective settings without opening a document. Explicit flags override the selected profile, which overrides built-in defaults. `doctor` lists known providers, and adding `--ocr auto --language en` checks the selected runtime and prepared cache. [Configuration guide](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/CONFIGURATION.md)

Native extraction and prepared RapidOCR run locally. Installation and explicit model preparation can use the network. Ollama vision requires explicit selection and a caller-managed local-only server. OCR quality depends on the source. Held pages retain their physical page numbers and diagnostic reasons. In JSON mode, the CLI returns one result or error object, with exit status 3 for unresolved or partial extraction. [Environment and troubleshooting](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/ENVIRONMENT.md)

## Packaging and extensions

Use pip or uv for a Python project, or pipx for an isolated CLI. The repository also supports building local CPU containers from the same wheel. Compatible adapters can register a Python entry point and be selected explicitly. [Installation options](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/PACKAGING.md) · [Provider API](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/API.md#providers)

## Migration

The published [pagewise-pdf-extractor 0.3.0](https://pypi.org/project/pagewise-pdf-extractor/0.3.0/) retains its original command and import. Use the [v0.3.0 documentation](https://github.com/ebmurha/pagewise-extractor/tree/v0.3.0) for that release. The development distribution uses `pagewise-extract` and `pagewise_extract`. [Legacy distribution download statistics](https://pepy.tech/projects/pagewise-pdf-extractor)

## Contributing

Created and maintained by [@ebmurha](https://github.com/ebmurha). Contributions, provider integrations, and research collaborations are welcome. See the [contribution guide](https://github.com/ebmurha/pagewise-extractor/blob/main/CONTRIBUTING.md) and [issues](https://github.com/ebmurha/pagewise-extractor/issues). Send collaboration inquiries to [admin@riseos.work](mailto:admin@riseos.work). Use [SECURITY.md](https://github.com/ebmurha/pagewise-extractor/blob/main/SECURITY.md) for private reports and `CITATION.cff` to cite the software.

Pagewise Extract is available under [Apache 2.0](https://github.com/ebmurha/pagewise-extractor/blob/main/LICENSE). Optional providers and model files carry their own terms.
