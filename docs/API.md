# Document API

```python
from pagewise_extract import ExtractOptions, extract

result = extract("document.pdf", options=ExtractOptions(pagewise=True))
data = result.to_dict()
```

`extract(source, *, options=None, providers=None, logger=None)` accepts a local path, bytes, or a readable seekable binary stream. Streams are read from the start and returned to their original position. The caller owns the stream. A SHA-256 digest identifies the exact bytes read. The default input ceiling is 64 MiB and the default PDF page limit is 1,000. Use `ExtractOptions` to adjust these bounds and the minimum text length used as a quality signal.

The default provider is `pdfium` with OCR policy `never`. PDFium uses one document handle. Native extraction checks a 120-second budget between pages, so an individual native call can exceed it. The spacing heuristic uses PDFium character geometry where available. Table structure and reading order need separate validation. A short credible passage can be accepted. A verified blank page can appear alongside successfully extracted pages.

With `ExtractOptions.from_profile(profile, **overrides)`, explicit overrides take precedence over the selected profile. The built-in defaults fill in omitted settings. The CLI accepts a JSON object with option field names through `--profile PATH`. Explicit CLI flags override the selected profile. Choose `--pagewise` or `--no-pagewise` to override page grouping. Use `source_type` for bytes or streams whose MIME type cannot be inferred from a supported signature. File extensions are used when a local path lacks a recognized signature.

## Result format

`DocumentResult.to_dict()` and `pagewise-extract extract PATH --format json` use schema version `"1"`. The envelope includes source MIME type and SHA-256, status, text, page references, provider attempts, warnings, errors, and requested and used capabilities. Page references contain 1-based physical page numbers, status and reason codes. Offsets are half-open Unicode code-point indices into the LF-normalized document text. Two line feeds separate physical page spans and are excluded from those spans. Blank and unresolved pages have empty spans. Page grouping adds a `pages` list derived from those spans. Other document formats carry an empty `page_refs` list.

| CLI exit | Result |
| --- | --- |
| 0 | `ok`, the requested extraction succeeded |
| 2 | `error`, invalid input or configuration |
| 3 | `partial_failure` with usable output, or `quality_unresolved` with no usable text |
| 4 | `error`, unavailable capability, dependency or provider failure |
| 130 | Interrupted |

In JSON mode, stdout contains one result or error object. Error objects include `schema_version`, `status`, `exit_code` and coded diagnostics. Interruption or help can exit before returning an envelope. Progress goes to stderr in the CLI or to the caller's logger in the API. The API raises typed exceptions for fatal failures.

## Local OCR

Install the `ocr` extra, then run `pagewise-extract models prepare --language fr` to prepare the default PP-OCRv6 Small models explicitly. Choose `--ocr-model pp-ocrv6-medium` for a separate Medium preparation. JPEG and PNG inputs must contain one frame. PDFs use PDFium and RapidOCR with CPU ONNX Runtime. Prepared models are checked locally before extraction. Running `doctor --language fr` reports dependencies, runtime availability and cache readiness. Pass the same `--model-cache` to preparation, doctor and extraction to use a custom cache.

`ocr="auto"` uses credible embedded text, preserves verified blank pages and runs OCR where native text is unresolved. `ocr="always"` renders each PDF page and runs OCR on it. Both policies OCR standalone JPEG and PNG images directly. Use `ExtractOptions(ocr="auto", language="fr")` in Python. English is the default recognition language.

Rendered pages use 200 DPI by default. The pixel ceiling is 16 million per image or rendered page. Adjust `render_dpi`, `max_image_pixels`, and the cooperative 120-second `ocr_timeout` through options or flags. OCR returns text in engine order. The `min_ocr_confidence` threshold defaults to 0.5 per line. The attempt confidence is the minimum recognized line score, and a line below the threshold leaves the page unresolved. The optional `ocr` object records the enabled policy, provider, model, language and whether inference ran. Page attempts show each actual route and its outcome.

The model assets are distributed under the upstream Apache-2.0 terms. [Model license and attribution](https://github.com/RapidAI/RapidOCR/blob/v3.10.1/python/rapidocr/MODEL_LICENSES.md)

## Raster preparation

Install `pagewise-extract[preprocessing]` to prepare images for your own OCR engine or another application. The result owns its region images and closes them when its context exits. The input image or stream stays open.

```python
from PIL import Image
from pagewise_extract import PreprocessOptions, preprocess_image, preprocess_pdf_page

options = PreprocessOptions(split="auto", max_regions=4)
with Image.open("scan.png") as image, preprocess_image(image, options=options) as prepared:
    for region in prepared.regions:
        print(region.geometry.logical_index, region.geometry.bbox, region.image.size)

with preprocess_pdf_page("scan.pdf", 3, options=options, render_dpi=200) as prepared:
    print(prepared.regions[0].geometry)
```

`split="auto"` looks for balanced gutters or separator rules in horizontal or vertical strips and 2Ã—2 grids. It checks the full length of each proposed boundary for crossing content, including headers and footers. It preserves all source pixels and keeps the whole image when it finds no safe split. Some forms, text columns and mixed layouts can resemble separate pages. Use `split="manual"` with ordered, nonoverlapping `boxes` when the layout is known. The default is `split="none"`. Set `rotation_degrees` to 0, 90, 180 or 270 for counter-clockwise rotation after cropping. The raster limit is 16 million pixels and `max_regions` accepts 1â€“4.

Boxes are half-open `(left, top, right, bottom)` coordinates on the source raster, with the origin at the top left. Each region records source and prepared dimensions and the affine transform `(a,b,c,d,e,f)`. A prepared pixel edge `(x,y)` maps to `(a*x+b*y+c, d*x+e*y+f)` on the source raster. PDF regions also record the 1-based physical page and rendering DPI, with coordinates in the rendered page's pixels. Split confidence is a heuristic.

With both extras installed and a model prepared, use `ExtractOptions(ocr="auto", language="fr", preprocessing=options)` or run:

```sh
pagewise-extract extract scan.pdf --ocr auto --language fr --split auto --rotation-degrees 90 --format json
```

To supply manual boxes, pass a JSON file with `--profile`, for example `{"ocr":"always","preprocessing":{"split":"manual","boxes":[[0,0,600,800],[620,0,1220,800]]}}`. Inline manual boxes apply to a standalone image or a single-page PDF. Use `preprocess_pdf_page` to crop a selected page in a longer PDF. Under `ocr="auto"`, accepted native text bypasses preparation.

When selected, the JSON `preprocessing` field reports the requested settings, outcome and ordered regions. Accepted region text is separated by two line feeds. Region offsets are half-open Unicode code-point indices into document text and exclude the separator. If any required region fails or is unresolved, the physical page or standalone image contributes no text and its region offsets are null. Image regions have a null PDF page number.

## PDF images

```python
from pagewise_extract import ImageOptions, extract_images

images = extract_images("scan.pdf")  # Original embedded JPEGs
for artifact in images.artifacts:
    print(artifact.page_number, artifact.kind, artifact.width, artifact.height)
    use_image_bytes = artifact.data
```

Each occurrence has its own ID even when its encoded bytes match another occurrence. An original JPEG is a directly embedded 8-bit DCT stream that passes frame and scan checks and PDFium object decoding. The returned bytes match the source stream. With `pagewise-extract[images]` and `decode_embedded=True`, supported other streams can be decoded into PNG. Embedded results have unknown PDF placement and may omit separate masks, clipping, transforms, and page appearance. Select `rendered` or `cropped` for page appearance. Those PNGs carry physical page numbers, actual DPI, and top-left raster geometry. An empty result on a page with no images is successful. Unsupported streams and exhausted limits are reported in the image status and diagnostics.

`ImageOptions` accepts distinct `kinds` (`embedded`, `rendered`, `cropped`), physical `pages`, and `render_dpi` from 72 to 600. To crop, supply `crops={2: ((0, 0, 300, 400),)}` with the `cropped` kind. Boxes are half-open raster coordinates. For combined OCR and image extraction, pass `ExtractOptions(image_options=...)` or a JSON profile with an `image_options` object. Set `prepared_regions=True` with the `cropped` kind and matching OCR DPI to get the existing prepared regions. Combined extraction reserves text status and physical spans for text. A usable text result with incomplete requested images has status `partial_failure`.

Image collection limits include 16 million pixels per raster, 128 artifacts, 16 MiB per encoded artifact, 32 MiB aggregate, and 8 MiB of inline bytes before base64 encoding. The options also bound visited objects, nested forms, and elapsed work. JSON includes metadata by default. Request payloads with `images.to_dict(inline=True)` or `DocumentResult.to_dict(inline_images=True)`.

```sh
pagewise-extract images scan.pdf --kind rendered --kind embedded --image-page 1 --image-dpi 144
pagewise-extract extract scan.pdf --image-kind embedded --decode-embedded --format json
```

## Markdown and file exports

`to_markdown(result)` and `to_page_markdown(result, physical_page_number)` serialize an existing document. PDF Markdown uses physical page order and marks blank and held pages. Image markup and raw HTML from the source are escaped as text. `--format markdown` writes document Markdown to stdout.

```python
from pagewise_extract import export_result

receipt = export_result(result, "exported", markdown=True, pages=True, images=True)
```

```sh
pagewise-extract extract scan.pdf --image-kind embedded --export-dir exported \
  --export-markdown --export-pages --export-images --format json
```

Each export flag works independently. Page files require physical PDF references. Image export uses the bytes already collected, and exported Markdown links to any images written alongside it. The destination must be new with an existing, writable parent. Pagewise stages the selected files and publishes the complete directory with an exclusive rename. JSON reports relative filenames in the export receipt. Use `--inline-images` for bounded base64 JSON instead of image file export.

## Durable PDF processing

Use `process_pdf()` when page Markdown and progress should be written during extraction. The base wheel supports persisted native PDF extraction through PDFium.

```python
from pathlib import Path
from pagewise_extract import ExtractionConfig, process_pdf

config = ExtractionConfig(
    text_provider="pdfium", ocr_provider=None, fallback_provider=None,
    prefer_visual_tables=False,
)
result = process_pdf(Path("source.pdf"), Path("output"), config=config)
```

```sh
pagewise-extract process source.pdf --output-root output --text-provider pdfium --ocr-provider none --no-visual-tables --no-fallback --format json
```

Pagewise stores physical page files such as `page_0001.md` and `progress.json` under the input SHA-256. Add `--separate-runs` to use a distinct child directory for each run. Run IDs are portable ASCII filename segments. Each committed page is recorded with its size and SHA-256.

Repeat the same request to retry failed or unattempted pages in a verified run. With separate runs, repeat the original explicit run ID. Successful page files and completed runs are reused after artifact verification. Checkpoints must match the exact extractor version, source, and configuration. Missing or changed files, uncommitted output, and older manifests require a separate run. `--fail-fast` stops after the first failed page in the current invocation. Exit 3 reports a recorded partial or failed run, and exit 4 reports dependency, lock, or progress failures.

Set `combined_markdown=True` or pass `--combined-markdown` on the first invocation to also write `document.md`. Pagewise rebuilds it at finalization from verified physical page files and includes a marker for each unattempted page. The 16 MiB output limit applies to the combined file. While a retry is running or interrupted, a previously committed combined file is a snapshot of the preceding finalized state. Check `progress.json` for current status.

With the `ocr` extra and prepared models, select `ocr_provider="rapidocr"` or `--ocr-provider rapidocr`. `force_ocr` selects OCR for every page. Set `detect_two_up=False` or `--no-two-up-detection` to disable automatic region preparation. A scan without usable text is held. A verified blank page has zero characters and an explicit blank marker.

The compatibility configuration supports caller-installed PyMuPDF for embedded text and an explicit Ollama vision fallback. Fallback defaults to off. With the legacy provider chain, set `fallback_enabled=True` to allow vision after local text and OCR attempts fail. For vision on every physical page, select `text_provider="pdfium"`, `ocr_provider=None`, `fallback_provider="ollama"`, `force_fallback=True`, and `prefer_visual_tables=False`. See the [Ollama setup](PACKAGING.md#ollama-vision).

The forced Marker configuration selects `text_provider="pdfium"`, `ocr_provider="marker"`, `force_ocr=True`, `prefer_visual_tables=False` and `fallback_provider=None`. The adapter renders only the selected physical page, optionally splits a two-up raster and prepares a lossless image-only PDF. It reports unrotated page geometry in top-left PDF points and rotated page geometry in source-raster pixels. The adapter has a per-page deadline of 300 seconds by default, configurable with `marker_timeout_seconds` from 1 through 1800 seconds. The corresponding CLI flags include `--marker-timeout-seconds`, `--marker-model-cache-dir` and `--marker-accept-terms`.

Select a trusted existing installation with the absolute `marker_executable` path, `marker_model_cache_dir` and `marker_accept_terms=True`. The CLI accepts `--marker-executable` for the executable path. Use `validate_environment(config)` or `process --validate-environment` with the selected flags to inspect provider availability. See the [existing runtime and cache requirements](PACKAGING.md#reuse-an-existing-marker-installation). The original distribution keeps its separate import and command.

Set `marker_profile_path` or pass `--marker-profile` to use a trusted local compatibility profile for a different Marker runtime. Changing that file changes the processing run's identity.

## Providers

Select the optional Docling provider for native PDF layout and tables. Install the CPU dependencies and prepare the local model files described in the [packaging guide](PACKAGING.md). Use an extraction profile such as:

```json
{"provider":"docling","capabilities":["text","layout","tables"],"provider_config":{"artifacts_path":"models"}}
```

Run `pagewise-extract doctor --profile docling.json` to check the runtime and models, then `pagewise-extract extract report.pdf --profile docling.json --format json`. Repeat `--capability` to replace the profile's selection. Docling runs one CPU conversion with OCR disabled. Request `tables` to enable table analysis. Integrated OCR, preprocessing and image collection use separate routes.

In Python, `pagewise_extract.providers.docling.normalize_docling(result, source_sha256=..., provider_version=...)` accepts a supplied PDF `DoclingDocument` or `ConversionResult`. Supply the original source SHA-256 and the actual producer version. A bare document provides no conversion coverage evidence and therefore reports incomplete coverage. Unattributed or ambiguous cross-page text is held rather than duplicated.

Structured JSON includes selected `layout_artifacts` in producer order. Available boxes use top-left PDF page points. Tables expose half-open row and column cell spans, header flags, and a rectangular rows projection when the original cells support it. Missing geometry or projections are explicit. The result uses the same page references, Markdown serialization and export helpers as other providers.

The `in_page_text` artifact flag identifies content already included in the serialized page text. Markdown exports retain its layout annotation without repeating the body text.

Install an adapter that declares a no-argument factory in the `pagewise_extract.providers` entry-point group, or pass an adapter object in the `providers` mapping keyed by its ID. Select it with `ExtractOptions(provider="my-adapter")` or use `--provider my-adapter` for an installed adapter. `doctor` lists installed entry points without importing them.

A compatible adapter declares `id`, `version`, `contract_version="1"`, `input_types` (MIME types), and `capabilities` (for example `("text",)`). Its `validate(options)` returns a `ProviderCapability` from `pagewise_extract.models`, and its `extract(request)` returns a `ProviderResult`. The request carries source bytes, MIME type, SHA-256, requested capabilities and typed options. A PDF adapter supplies consecutive physical page references starting at page 1, with empty spans for known unresolved or failed pages. For an existing result, call `normalize_result()` with the source identity, provider ID and version to validate and normalize its text and references.

A caller can register a trusted command using `CommandProvider`. Supply a fixed executable and argument tuple, adapter ID and version, and accepted MIME types. The command receives one UTF-8 JSON object on stdin with `contract_version`, `source_type`, `source_sha256`, `content_base64`, and `requested_capabilities`. It returns one JSON object on stdout with `contract_version`, `status`, `text` and any `page_refs`, `warnings`, `errors` or `used_capabilities` it can substantiate. Diagnostics carry a code and message. Pagewise retains the codes and uses its own messages to avoid including source content.

Command execution uses the argument vector directly. The default per-command limits are 30 seconds, 16 MiB of stdout and 64 KiB of stderr. A failed command is terminated if it is still running and reaped. Use foreground commands that finish their pipe exchange before exit. Python and command adapters run with the caller's permissions.

[Published v0.3.0 API](https://github.com/ebmurha/pagewise-extractor/blob/v0.3.0/docs/API.md)
