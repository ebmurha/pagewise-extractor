# Packaging

The development distribution is `pagewise-extract` at `1.0.0.dev19`. It installs the `pagewise_extract` package and `pagewise-extract` console command. The base install depends only on PDFium.

Build a local wheel from the repository root.

```sh
python -m pip install build
python -m build --wheel
```

In an isolated environment outside the checkout, install the wheel and check the command. Replace the example wheel path with your local artifact path.

```sh
python -m pip install path/to/pagewise_extract-1.0.0.dev19-py3-none-any.whl
pagewise-extract doctor
```

Install `"path/to/pagewise_extract-1.0.0.dev19-py3-none-any.whl[ocr]"` for local JPEG, PNG and PDF OCR. The extra selects CPU ONNX Runtime 1.23.2 on Python 3.10 and 1.32.0 on Python 3.11 and newer. Prepare the model separately with `pagewise-extract models prepare`.

Install the `preprocessing` extra for raster preparation with Pillow and NumPy. Install both extras as `[ocr,preprocessing]` to combine raster preparation with Pagewise OCR.

Install the `images` extra for PNG output from PDF image decoding, page renders, or crops. This extra adds Pillow. The base install supports original embedded JPEG output and Markdown serialization.

### Caller-managed PyMuPDF

The optional legacy text route uses the caller's existing `pymupdf` installation. Select it with `--text-provider pymupdf`. Pagewise loads the library only when this route is selected and leaves installation and license compliance to the caller. PyMuPDF is available under AGPL or commercial terms. [PyMuPDF licensing](https://pymupdf.readthedocs.io/en/latest/about.html#license-and-copyright)

### Ollama vision

Install the `vision` extra for Pillow-based PNG encoding. Provide an existing Ollama server with cloud features disabled and an already installed local vision model. Pagewise checks the server version, model digest and vision capability before sending a page for generation. It uses the version, model listing, model details and generation APIs. [Disable Ollama cloud features](https://docs.ollama.com/faq#how-do-i-disable-ollamas-cloud-features)

```sh
pagewise-extract process scanned.pdf --text-provider pdfium --ocr-provider none --no-visual-tables --force-fallback --ollama-model deepseek-ocr:3b
```

The default endpoint is `http://127.0.0.1:11434`. Set `--ollama-endpoint` and `--ollama-allow-remote` to use a trusted remote HTTPS origin. For temporary testing with synthetic input on a private IPv4 LAN, add `--ollama-allow-insecure-lan` to explicitly allow plaintext HTTP. Plaintext LAN traffic has no transport encryption or server authentication. Credential-bearing URLs, redirects and proxy settings are excluded from the transport.

Set `--ollama-timeout-seconds` for the per-page budget. Pagewise compares the installed model digest before and after generation and discards the response if it detects a change. Ollama generation selects a model by name, so keep the tag stable for the duration of the run. If its digest changes, start a separate run before requesting more vision work.

### Docling CPU layout

Install the optional `docling` extra with CPU PyTorch wheels. For example, use `uv pip install --torch-backend cpu "path/to/pagewise_extract-1.0.0.dev19-py3-none-any.whl[docling]"` in a dedicated environment.

Prepare these files in a local directory and pass that directory as `provider_config.artifacts_path`. Pagewise verifies the files against the listed revisions before conversion.

- `docling-project--docling-layout-heron/` contains `config.json`, `preprocessor_config.json`, and `model.safetensors`. [Heron revision and license](https://huggingface.co/docling-project/docling-layout-heron/tree/8f39ad3c0b4c58e9c2d2c84a38465abf757272d8)
- For tables, `docling-project--docling-models/model_artifacts/tableformer/accurate/` contains `tm_config.json` and `tableformer_accurate.safetensors`. [TableFormer revision and terms](https://huggingface.co/docling-project/docling-models/tree/fc0f2d45e2218ea24bce5045f58a389aed16dc23/model_artifacts/tableformer/accurate)

The models are about 384 MB combined. The CPU runtime is installed separately. Extraction uses the prepared files locally and never prepares models automatically.

For the published `pagewise-pdf-extractor` distribution and its separate API and CLI, see the [v0.3.0 packaging guide](https://github.com/ebmurha/pagewise-extractor/blob/v0.3.0/docs/PACKAGING.md).


## Reuse an existing Marker installation

Install Pagewise's `preprocessing` extra in the Pagewise environment. Keep your existing Marker 1.10.2 and Surya 0.17.1 installation in its own environment so each installation keeps its PDFium dependencies. Pass the absolute path to its trusted `marker_single` executable and the prepared directory that contains the model manifests and files. Pagewise checks for the existing `GoNotoCurrent-Regular.ttf` in the Marker installation's `static/fonts` directory or at the root of the supplied model cache.

```sh
pagewise-extract process scanned.pdf --text-provider pdfium --ocr-provider marker --force-ocr --no-visual-tables --fallback-provider none --marker-executable /absolute/path/to/marker_single --marker-model-cache-dir /absolute/path/to/datalab/models --marker-accept-terms
```

On Windows, use the absolute path to `marker_single.exe`. Use `--validate-environment` with the same options to check package metadata and cache files without starting Marker. Use the acknowledgment flag only if your use of the existing model files complies with their accompanying terms. The adapter disables the selected runtime's model and font download endpoints. Pagewise installs no Marker dependencies or model files.

### Select or upgrade the Marker runtime

The [default compatibility profile](../src/pagewise_extract/providers/marker_profile.json) keeps the existing Marker 1.10.2 setup. For Marker 2.2.1 fast mode, start from the [Indra profile](../src/pagewise_extract/providers/marker_profile_indra.json). It selects Indra 1.3.1, Surya 0.24.1, and the runtime's own PDFium 5.10.1. Use the prepared model files from the selected [Indra snapshot and terms](https://huggingface.co/datalab-to/indra-ocr/tree/a04fa100e778192aa54d040a983983c6d3ee4ce5) and the existing GoNoto render font. Supply the absolute path to the profile with `--marker-profile`, or set `ExtractionConfig.marker_profile_path`.

To upgrade independently, copy either JSON profile and edit the package versions to match your Marker environment. Adjust the CLI flags, child environment settings, and cache requirements where upstream has changed them. `cache_revisions` lists relative folders with a Surya manifest. `cache_files` maps relative paths to expected file sizes for a prepared snapshot. Use profiles and installations you trust. Run `--validate-environment`, then check one scanned page offline through the installed Pagewise command and confirm the resulting Markdown.

Pagewise records the selected profile's SHA-256 in progress. Start a separate run after changing the profile so a resumed run uses the same runtime contract for every page. A Marker release that changes the expected Markdown format or cache validation mechanism may need an adapter update.
