# Features

**One extraction interface. A small native core. Advanced capabilities only when needed.**

Choose Pagewise Extract for consistent, quality-aware and traceable extraction across compatible engines, with independently reusable processing and recovery.

## Core: included in every installation

Install `pagewise-extract`. Its only direct runtime dependency is PDFium. The base package supports Python 3.10 or newer.

| Capability | What you get |
| --- | --- |
| Native PDF extraction | In-memory embedded text extraction with a single PDF handle; no models. |
| Text quality checks | Detect unreliable text layers; distinguish usable text, verified blank pages and unresolved content. |
| Source traceability | Versioned JSON, source SHA-256, physical page references, text offsets and provider diagnostics. |
| Flexible output | Document-first text, optional page grouping, Markdown and explicit file exports. |
| Original PDF images | Independently collect supported embedded JPEGs with occurrence and page identity. |
| Selective recovery | Opt into durable PDF processing with verified checkpoints; retry failed or unattempted pages only. |
| Provider interoperability | Register compatible Python/command adapters and normalize existing results without re-extraction. |

## Add only what you need

These extras require Python 3.11 or newer.

| Extra | Adds | When to choose it |
| --- | --- | --- |
| `ocr` | Local CPU RapidOCR, automatic or forced OCR; Small/Medium models | Scanned or mixed PDFs, JPEG/PNG photos |
| `preprocessing` | Two-up and multi-region splitting, manual crops, rotation and source-coordinate mapping | Multi-region scans or preparation for your own OCR |
| `images` | Supported image decoding, PNG page renders and crops | Images or actual page appearance |
| `docling` | CPU PDF layout, reading order, table structure and existing-result normalization | Structured documents and tables |
| `vision` | PNG encoding for the optional caller-managed Ollama vision route | Explicitly selected local vision workflow |

**Existing runtimes:** caller-installed PyMuPDF, isolated Marker and Ollama are selectable without bundling them into the core. Extras are opt-in; models must be prepared explicitly. Docling's supplied layout route does not run integrated OCR. Unsafe or ambiguous splits are held intact; quality checks do not guarantee accuracy. [Provider setup](PACKAGING.md)

## Performance and resource footprint

Measured locally on pre-publication 1.0.0 builds.

| Metric | Native core | Local OCR (Small) |
| --- | ---: | ---: |
| Pagewise wheel, excluding dependencies | ~115 kB | Same wheel |
| Direct runtime dependencies in base | 1 | Adds OCR dependencies |
| Prepared model files | None | 31.75 MB |
| Local container image | 51.9 MB | 211.0 MB |
| CLI test time | 0.153 s | 7.159 s |
| CLI peak RSS | 32.4 MiB | 564.6 MiB |

Wheel: [42a2883](https://github.com/ebmurha/pagewise-extractor/tree/42a2883dbaaff2969031d9370906caae5f4b0e3c). Container measurements: [7d1bea1](https://github.com/ebmurha/pagewise-extractor/tree/7d1bea159d46946bb4624f06454705b2fe75e956), same native source and requirements, local Linux x86-64 WSL2/Docker CPU, Python 3.12, different native/OCR test workloads, prepared read-only model cache. Image sizes exclude models and are local image bytes, not registry transfer sizes. Small model files total 31.75 MB; optional Medium files total 139.33 MB.

**Earlier development reference:** warm in-process extraction of a synthetic 40-page French text PDF took a median of 41 ms on Windows and 53 ms on Ubuntu/WSL2 (two warmups, five runs, Python 3.12). An offline synthetic mixed PDF and two standalone image tests each recovered 8/8 expected fields. These are earlier-build measurements on specific fixtures, not final-build latency, universal accuracy or cross-engine comparisons.

## Integrate

[Application and AI-agent integration](INTEGRATION.md) · [API and output formats](API.md) · [Installation](PACKAGING.md) · [Configuration](CONFIGURATION.md) · [Troubleshooting](ENVIRONMENT.md)

Use a single engine directly when its own interface suffices. Pagewise adds value when shared controls, optional capabilities and consistent results across tools are useful.
