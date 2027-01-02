<h1 align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/logo-dark.svg">
    <source media="(prefers-color-scheme: light)" srcset="docs/assets/logo-light.svg">
    <img src="https://img.shields.io/badge/Pagewise-Extract-0F766E?style=for-the-badge" width="380" alt="Pagewise Extract">
  </picture>
</h1>

<p align="center">Extract PDF text, run local OCR, or analyze document layout with a Python API and CLI. Trace each result to its source and physical pages.</p>

<p align="center">
  <a href="https://github.com/ebmurha/pagewise-extractor/actions/workflows/ci.yml"><img src="https://img.shields.io/github/actions/workflow/status/ebmurha/pagewise-extractor/ci.yml?branch=main&amp;style=flat-square" alt="CI on main"></a>
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.10%2B-0F766E?style=flat-square&amp;logo=python&amp;logoColor=white" alt="Python 3.10 and newer"></a>
  <a href="https://github.com/ebmurha/pagewise-extractor/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-Apache%202.0-0F766E?style=flat-square" alt="Apache 2.0 license"></a>
  <a href="https://github.com/ebmurha/pagewise-extractor"><img src="https://img.shields.io/github/stars/ebmurha/pagewise-extractor?style=flat-square&amp;label=GitHub%20stars" alt="GitHub stars"></a>
  <a href="https://pypi.org/project/pagewise-pdf-extractor/0.3.0/"><img src="https://img.shields.io/badge/legacy%20PyPI-0.3.0-0F766E?style=flat-square" alt="Legacy PyPI release 0.3.0"></a>
  <a href="https://pepy.tech/projects/pagewise-pdf-extractor" title="Legacy pagewise-pdf-extractor download statistics">Legacy <img src="https://static.pepy.tech/badge/pagewise-pdf-extractor" alt="PyPI downloads for the legacy pagewise-pdf-extractor distribution"></a>
  <a href="https://github.com/ebmurha/pagewise-extractor/commits/main/"><img src="https://img.shields.io/github/last-commit/ebmurha/pagewise-extractor/main?style=flat-square" alt="Latest commit on main"></a>
</p>

<p align="center">
  <a href="https://github.com/ebmurha/pagewise-extractor/blob/main/docs/PACKAGING.md"><img src="https://img.shields.io/badge/Docs-0F766E?style=for-the-badge&amp;logo=readthedocs&amp;logoColor=white" alt="Docs"></a>
  &middot; <a href="mailto:admin@riseos.work"><img src="https://img.shields.io/badge/%E2%9C%89%20Contact-0F766E?style=for-the-badge" alt="Contact"></a>
  &middot; <a href="https://github.com/ebmurha/pagewise-extractor/issues"><img src="https://img.shields.io/badge/Report%20issue-0F766E?style=for-the-badge&amp;logo=github&amp;logoColor=white" alt="Report issue"></a>
</p>

[&#9889; Quick start](#quick-start) &middot; [&#129520; Features](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/FEATURES.md) &middot; [&#129517; How it works](#how-it-works) &middot; [&#128269; Local OCR](#local-ocr) &middot; [&#9881; Configuration](#configuration) &middot; [&#8599; Migration](#migration)

## Why Pagewise Extract?

- **Quality-aware routing:** Use reliable embedded PDF text; selectively OCR held pages when enabled instead of blindly accepting extraction.
- **Document or pagewise:** Keep physical source references without mandatory page files; export Markdown or images only when requested.
- **Reusable preprocessing:** Prepare multi-region scans, crop and rotate images, and preserve source geometry for your own OCR engine.
- **Recover without reprocessing:** Resume compatible PDF runs from verified checkpoints and retry only failed or unattempted pages.
- **Consistent across tools:** Plug in compatible providers, normalize existing results, and consume a versioned JSON contract with explicit failure diagnostics.
- **Small by default:** One direct runtime dependency for native PDF extraction. Add OCR, layout, preprocessing or other capabilities only as needed.

**Measured footprint:** ~115 kB wheel (dependencies separate) · 32 MB Small OCR model assets, prepared separately.

**Measured local CLI runs:** 0.15 s native PDF test · 7.16 s prepared OCR test (CPU containers, reference workloads; not latency guarantees).

[Full features and performance](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/FEATURES.md) · [Application and AI-agent integration](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/INTEGRATION.md)

## Quick start

The base package supports Python 3.10 or newer. Optional extras require Python 3.11 or newer. From the root of this checkout, install Pagewise in your environment. Place a text-bearing PDF named `input.pdf` in the working directory.

```sh
python -m pip install .
pagewise-extract extract input.pdf
```

For a published 1.0.0 installation, use `python -m pip install pagewise-extract==1.0.0` in place of the checkout install. The command prints document text. Request JSON for source identity, physical page references, status, and provider attempts. Add `--pagewise` for grouped page text.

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

## How it works

<picture>
  <source media="(min-width: 0px)" srcset="docs/assets/extraction-routing.svg">
  <img src="https://raw.githubusercontent.com/ebmurha/pagewise-extractor/main/docs/assets/extraction-routing.svg" width="520" alt="Extraction routes from PDFium text, RapidOCR for images and held PDF pages, or a selected layout provider to a document result.">
</picture>

PDFium checks embedded PDF text and sends held pages to RapidOCR when OCR is enabled. Single-frame JPEG and PNG inputs require OCR. Layout extraction can use Docling or an explicitly selected compatible provider. The document result records source provenance and physical page references. Page grouping and Markdown export are opt-in.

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

Setup can write a new JSON profile with explicit confirmation. `inspect --format json` shows effective settings without opening a document. Explicit flags override the selected profile, which overrides built-in defaults. `doctor` lists known providers, and adding `--ocr auto --language en` checks the selected runtime and prepared cache. Add `--source-type image/png` or another MIME type to check the route for that input. For example, `doctor --source-type image/png --ocr never` reports `unsupported_capability`, just as extraction does for that setting. [Configuration guide](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/CONFIGURATION.md)

Native extraction and prepared RapidOCR run locally. Installation and explicit model preparation can use the network. Ollama vision requires explicit selection and a caller-managed local-only server. OCR quality depends on the source. Held pages retain their physical page numbers and diagnostic reasons. In JSON mode, the CLI returns one result or error object, with exit status 3 for unresolved or partial extraction. [Environment and troubleshooting](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/ENVIRONMENT.md)

## Packaging and extensions

Use pip or uv for a Python project, or pipx for an isolated CLI. The repository also supports building local CPU containers from the same wheel. Compatible adapters can register a Python entry point and be selected explicitly. [Installation options](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/PACKAGING.md) · [Provider API](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/API.md#providers) · [AI-agent documentation index](https://raw.githubusercontent.com/ebmurha/pagewise-extractor/main/llms.txt)

## Migration

The published [pagewise-pdf-extractor 0.3.0](https://pypi.org/project/pagewise-pdf-extractor/0.3.0/) retains its original command and import. Use the [v0.3.0 documentation](https://github.com/ebmurha/pagewise-extractor/tree/v0.3.0) for that release. Version 1.0 uses `pagewise-extract` and `pagewise_extract`. [Upgrade and rollback guide](https://github.com/ebmurha/pagewise-extractor/blob/main/docs/RELEASE.md#upgrade-and-rollback) [Legacy distribution download statistics](https://pepy.tech/projects/pagewise-pdf-extractor)

## Contributing

Created and maintained by [@ebmurha](https://github.com/ebmurha). Contributions, provider integrations, and research collaborations are welcome. See the [contribution guide](https://github.com/ebmurha/pagewise-extractor/blob/main/CONTRIBUTING.md) and [issues](https://github.com/ebmurha/pagewise-extractor/issues). Send collaboration inquiries to [admin@riseos.work](mailto:admin@riseos.work). Use [SECURITY.md](https://github.com/ebmurha/pagewise-extractor/blob/main/SECURITY.md) for private reports and `CITATION.cff` to cite the software.

Pagewise Extract is available under [Apache 2.0](https://github.com/ebmurha/pagewise-extractor/blob/main/LICENSE). Optional providers and model files carry their own terms.
