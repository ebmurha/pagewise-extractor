# Features

Pagewise Extract provides a consistent interface for extracting content from PDFs and supported images, with optional engines and independently reusable processing capabilities.

## Extraction and quality

- **Lightweight native extraction (base):** extract text from PDFs with PDFium, using one document handle.
- **Embedded-text quality checks (base):** identify unreliable or missing text using quality signals such as corrupt characters and abnormal spacing. Distinguish usable text, verified blank pages and unresolved content.
- **Selective local OCR (`ocr`):** opt in to automatic OCR for unresolved PDF pages, or force OCR. Process mixed native/scanned PDFs and single-frame JPEG/PNG images with RapidOCR and CPU ONNX Runtime.
- **Explicit model preparation (`ocr`):** choose supported recognition languages and Small or Medium model assets; prepare and verify the cache before inference.
- **Quality diagnostics:** retain confidence and failure information instead of silently accepting an unresolved result. Thresholds and extraction limits are configurable; these are heuristics, not a guarantee of correctness.

## Preprocessing and images

- **Independent raster preparation (`preprocessing`):** prepare an image or PDF page for your own OCR engine or use it with Pagewise OCR.
- **Multi-region scanning (`preprocessing`):** detect two-up and other supported strip/grid layouts, preserve the whole raster if no safe boundary is found, or supply manual regions. Optional rotation and source-coordinate transforms preserve region provenance.
- **Embedded-image extraction (base):** collect supported original JPEG streams with their occurrence identity and physical page.
- **Image decoding, page rendering and cropping (`images`):** produce PNG artifacts from supported PDF streams, rendered pages or selected regions; share prepared OCR regions when requested and compatible.
- **Bounded image output:** obtain image metadata, encoded bytes or explicit exported artifacts. Original embedded streams do not necessarily reproduce page appearance or provide placement.

## Document structure and output

- **Document-first results (base):** extract in memory from a path, bytes or seekable binary stream. Physical PDF page references are retained whether or not page grouping is selected.
- **Structured layout and tables (`docling`):** select prepared CPU Docling for PDF layout, reading order and table analysis. This route is distinct from integrated OCR; request supported capabilities explicitly.
- **Independent normalization:** normalize a compatible provider result or a supplied Docling document/conversion result without re-extracting the source. Missing or ambiguous coverage remains visible.
- **Versioned JSON and provenance:** return source SHA-256 and MIME type, status, text, page references and offsets, provider attempts, requested/used capabilities, warnings and errors. Standalone images do not fabricate PDF page numbers.
- **Optional Markdown and page exports (base):** serialize an existing result as document or physical-page Markdown, and explicitly export selected content and image artifacts. No mandatory output directories.

## Durable PDF processing

- **Pagewise persistence:** opt into `process_pdf` / `process` for physical-page Markdown and atomic progress checkpoints.
- **Selective recovery:** resume verified runs, retry only failed or unattempted pages, and reuse successful artifacts.
- **Integrity and isolation:** match source, configuration and extractor version; verify artifact hashes/sizes, protect concurrent runs with locks, refuse incompatible or tampered checkpoints, and support separate runs.
- **Combined Markdown and fail-fast:** optionally finalize a combined document from verified page files and stop at the first failed page when requested. Recovery applies to the durable page-processing path, not arbitrary whole-document providers.

## Provider ecosystem and operation

- **Compatible external providers:** register an installed entry-point adapter, pass a provider instance or register a trusted command with the Python API. Select a provider explicitly against the versioned capability contract without changing the core.
- **Caller-managed compatibility engines:** use PyMuPDF for native text, selected isolated Marker for OCR, or Ollama for opt-in vision in the durable PDF route. The caller installs runtimes, prepares assets, and handles their applicable terms. Vision fallback is off by default.
- **Modular installation:** base uses PDFium, with independently selectable `ocr`, `preprocessing`, `images`, `docling` and `vision` extras. Installing an extra makes its capability available; execution remains explicitly controlled by policy/configuration.
- **Guided setup and diagnostics:** preview dependency commands, generate a JSON profile on confirmation, inspect effective options, and check required runtimes/assets with `doctor`. Explicit options override the profile and defaults.
- **Local-first execution:** native extraction and prepared local OCR can run offline. Optional networked vision requires explicit selection and a caller-managed server. Model preparation and file exports are explicit. Durable processing writes its checkpoint and page files to the selected output root.
- **Distribution choices:** use Python package managers or an isolated CLI environment, or run the optional core/OCR container built from the same distribution. Docker is not required.

For instructions and exact supported options, see [API](API.md), [configuration](CONFIGURATION.md), [installation and provider setup](PACKAGING.md), and [troubleshooting](ENVIRONMENT.md). Provider-specific capabilities, input types, licenses, model requirements and extraction limits apply.
