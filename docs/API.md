# Document API

```python
from pagewise_extract import ExtractOptions, extract

result = extract("document.pdf", options=ExtractOptions(pagewise=True))
data = result.to_dict()
```

`extract(source, *, options=None, providers=None, logger=None)` accepts a local path, bytes, or a readable seekable binary stream. Streams are read from the start and returned to their original position. The caller owns the stream. A SHA-256 digest identifies the exact bytes read. The default input ceiling is 64 MiB and the default PDF page limit is 1,000. Use `ExtractOptions` to adjust these bounds and the minimum text length used as a quality signal.

The default provider is `pdfium` and the available OCR policy is `never`. PDFium uses one document handle. Native extraction checks a 120-second budget between pages, so an individual native call can exceed it. The spacing heuristic uses PDFium character geometry where available. Table structure and reading order need separate validation. A short credible passage can be accepted. A verified blank page can appear alongside successfully extracted pages. A page number alone or an image without usable text requires another extraction capability.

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

## Providers

Install an adapter that declares a no-argument factory in the `pagewise_extract.providers` entry-point group, or pass an adapter object in the `providers` mapping keyed by its ID. Select it with `ExtractOptions(provider="my-adapter")` or use `--provider my-adapter` for an installed adapter. `doctor` lists installed entry points without importing them.

A compatible adapter declares `id`, `version`, `contract_version="1"`, `input_types` (MIME types), and `capabilities` (for example `("text",)`). Its `validate(options)` returns a `ProviderCapability` from `pagewise_extract.models`, and its `extract(request)` returns a `ProviderResult`. The request carries source bytes, MIME type, SHA-256, requested capabilities and typed options. A PDF adapter supplies consecutive physical page references starting at page 1, with empty spans for known unresolved or failed pages. For an existing result, call `normalize_result()` with the source identity, provider ID and version to validate and normalize its text and references.

A caller can register a trusted command using `CommandProvider`. Supply a fixed executable and argument tuple, adapter ID and version, and accepted MIME types. The command receives one UTF-8 JSON object on stdin with `contract_version`, `source_type`, `source_sha256`, `content_base64`, and `requested_capabilities`. It returns one JSON object on stdout with `contract_version`, `status`, `text` and any `page_refs`, `warnings`, `errors` or `used_capabilities` it can substantiate. Diagnostics carry a code and message. Pagewise retains the codes and uses its own messages to avoid including source content.

Command execution uses the argument vector directly. The default per-command limits are 30 seconds, 16 MiB of stdout and 64 KiB of stderr. A failed command is terminated if it is still running and reaped. Use foreground commands that finish their pipe exchange before exit. Python and command adapters run with the caller's permissions.

[Published v0.3.0 API](https://github.com/ebmurha/pagewise-extractor/blob/v0.3.0/docs/API.md)
