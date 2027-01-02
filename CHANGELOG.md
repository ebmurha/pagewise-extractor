# Changelog

All notable changes to this project are documented in this file.

## 1.0.0

- Introduce the separate pagewise-extract distribution, pagewise_extract import and pagewise-extract CLI.
- Extract document-first text with PDFium and opt into CPU OCR, image collection, layout, page grouping and Markdown export.
- Offer durable page processing with verified checkpoints, selective recovery and caller-managed OCR or vision providers.
- Add local setup previews, named extras, and optional Linux x86-64 core and OCR containers.

See the [1.0.0 release notes](docs/releases/v1.0.0.md) for compatibility and migration.

## 1.0.0.dev21

- Apply extraction route checks in `doctor` for the selected input and OCR mode.
- Add theme-aware Pagewise artwork and an extraction routing diagram to the README.

## 1.0.0.dev20

- Add installation previews, optional JSON profiles, and effective settings inspection.
- Document local installation and add non-root core and CPU OCR container builds.

## 1.0.0.dev19

- Discard Ollama OCR when the selected model digest changes across generation.
- Reject malformed DeepSeek grounding markers before accepting OCR text.

## 1.0.0.dev18

- Use caller-managed PyMuPDF for optional native text extraction.
- Add explicit Ollama vision using prepared local models and bounded PDFium page input.

## 1.0.0.dev17

- Support local Marker profile overrides and provide a Marker 2.2.1 fast-mode profile.
- Update the Pagewise PDFium binding to 5.16.1.

## 1.0.0.dev16

- Run the Marker OCR worker directly on Windows and isolate its Torch cache.

## 1.0.0.dev15

- Bundle Marker runtime compatibility details as data so compatible upgrades need no adapter change.

## 1.0.0.dev14

- Use an existing Marker 1.10.2 installation and prepared cache for explicit Marker OCR.

## 1.0.0.dev13

- Reject malformed Marker page separators before accepting OCR output.
- Tear down the isolated POSIX subprocess group when its leader exits before a timeout.

## 1.0.0.dev12

- Bound provider subprocess output and make timeout and interrupt cleanup portable.
- Prepare Marker OCR input PDF pages through PDFium. Add read-only checks for a separate Marker runtime and keep live Marker OCR disabled pending qualification.

## 1.0.0.dev11

- Preserve published checkpoints when processing is interrupted.
- Reject missing page records below the processing checkpoint cursor.

## 1.0.0.dev10

- Resume verified processing runs by retrying only failed and unattempted physical pages.
- Optionally rebuild combined Markdown from the committed page files.

## 1.0.0.dev9

- Reject endpoint credentials before writing processing output, including when fallback is disabled.
- Report invalid stored layout as a progress error.

## 1.0.0.dev8

- Expose compatible PDF processing APIs and the `pagewise-extract process` command.
- Checkpoint physical page Markdown and verify matching completed runs before reuse.
- Require explicit selection for fallback OCR.

## 1.0.0.dev7

- Derive Docling capability evidence from retained layout and tables.
- Keep each rendered Docling text block in its page text once when exporting Markdown.

## 1.0.0.dev6

- Add an optional CPU Docling provider for PDF layout and table structure.
- Normalize supplied Docling results without reopening or converting the PDF.

## 1.0.0.dev5

- Reject malformed embedded JPEG streams before returning original image bytes.
- Render source image markup as text in document and page Markdown exports.

## 1.0.0.dev4

- Extract original embedded JPEGs and optionally collect decoded, rendered, or cropped PNGs from PDFs.
- Export document Markdown, physical page Markdown, and collected images to an explicitly selected new directory.

## 1.0.0.dev3

- Check proposed automatic splits for crossing content along the full boundary.

## 1.0.0.dev2

- Add optional in-memory preparation for Pillow images and individual PDF pages.
- Support explicit crop boxes, quarter-turn rotation, and conservative automatic splitting into up to four regions.
- Report ordered region geometry and text spans when local OCR uses preprocessing.

## 1.0.0.dev1

- Add opt-in CPU OCR for PDFs and standalone JPEG and PNG images.
- Prepare and verify PP-OCRv6 Small or Medium models explicitly with the CLI.
- Report the OCR policy, actual provider attempts and line confidence evidence in document results.

## 1.0.0.dev0

- Add document-first native PDF extraction with PDFium, text quality checks, and physical page references.
- Add the `pagewise_extract` Python API and `pagewise-extract` CLI with versioned JSON results.
- Support explicitly selected provider entry points, registered Python adapters, and bounded JSON command adapters.
- Package the development build as `pagewise-extract`. The published `pagewise-pdf-extractor` releases remain available.

## v0.3.0 - 2026-06-08

### Added

- Structural embedded-text quality diagnostics for corrupt Type3 glyph streams, non-printable content, abnormal word spacing, and table-heavy pages.
- Configurable 350 DPI image-only preprocessing for Marker OCR.
- Automatic two-up page detection and left-to-right logical-page splitting.
- `logical_page` layout artifacts with source PDF coordinates, logical order, render DPI, and split confidence.
- Configuration and CLI controls for text-quality validation, visual table routing, two-up detection, and Marker render DPI.
- Regression coverage using the supplied two-up scan and structurally broken Distiller PDF samples.

### Changed

- Embedded text is accepted only after length and structural quality validation.
- Marker now receives a temporary image-only PDF so corrupt embedded text cannot influence OCR.
- Table-heavy pages prefer visual OCR/layout extraction while clean born-digital prose remains on the faster text path.
- Multi-page Marker output is reconstructed under explicit `## Logical Page N` headings.
- Empty PyMuPDF grid detections are excluded from table artifacts.
- Existing table Markdown is no longer duplicated in the appended layout-artifact section.

### Fixed

- Two-up scanned pages no longer merge left and right logical pages during OCR.
- Corrupt but high-character-count text layers no longer bypass OCR.
- Production-DPI split detection now handles sparse two-up pages consistently.

### Verification

- Full test suite: 23 tests passed.
- Local no-fallback extraction: all 3 physical pages of the two-up sample succeeded and produced 2 logical pages each.
- Local no-fallback extraction: all 20 pages of the Distiller sample succeeded, with damaged and table-heavy pages routed through Marker.
- No Ollama or token-based service was used for sample verification.

## v0.2.0

Adds layout artifact preservation for richer PDF structure, including tables, figures/images, and vector drawing metadata where providers expose it.

## v0.1.1

Release prepared for PyPI publication after the original `v0.1.0` Git tag was created before the publishing workflow existed.

## v0.1.0

First public integration release of `pagewise-pdf-extractor`.

See the detailed release notes: [docs/releases/v0.1.0.md](docs/releases/v0.1.0.md).
