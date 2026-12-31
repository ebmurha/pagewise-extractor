# Packaging

The development distribution is `pagewise-extract` at `1.0.0.dev13`. It installs the `pagewise_extract` package and `pagewise-extract` console command. The base install depends only on PDFium.

Build a local wheel from the repository root.

```sh
python -m pip install build
python -m build --wheel
```

In an isolated environment outside the checkout, install the wheel and check the command. Replace the example wheel path with your local artifact path.

```sh
python -m pip install path/to/pagewise_extract-1.0.0.dev13-py3-none-any.whl
pagewise-extract doctor
```

Install `"path/to/pagewise_extract-1.0.0.dev13-py3-none-any.whl[ocr]"` for local JPEG, PNG and PDF OCR. The extra selects CPU ONNX Runtime 1.23.2 on Python 3.10 and 1.32.0 on Python 3.11 and newer. Prepare the model separately with `pagewise-extract models prepare`.

Install the `preprocessing` extra for raster preparation with Pillow and NumPy. Install both extras as `[ocr,preprocessing]` to combine raster preparation with Pagewise OCR.

Install the `images` extra for PNG output from PDF image decoding, page renders, or crops. This extra adds Pillow. The base install supports original embedded JPEG output and Markdown serialization.

### Docling CPU layout

Install the optional `docling` extra with CPU PyTorch wheels. For example, use `uv pip install --torch-backend cpu "path/to/pagewise_extract-1.0.0.dev13-py3-none-any.whl[docling]"` in a dedicated environment.

Prepare these files in a local directory and pass that directory as `provider_config.artifacts_path`. Pagewise verifies the files against the listed revisions before conversion.

- `docling-project--docling-layout-heron/` contains `config.json`, `preprocessor_config.json`, and `model.safetensors`. [Heron revision and license](https://huggingface.co/docling-project/docling-layout-heron/tree/8f39ad3c0b4c58e9c2d2c84a38465abf757272d8)
- For tables, `docling-project--docling-models/model_artifacts/tableformer/accurate/` contains `tm_config.json` and `tableformer_accurate.safetensors`. [TableFormer revision and terms](https://huggingface.co/docling-project/docling-models/tree/fc0f2d45e2218ea24bce5045f58a389aed16dc23/model_artifacts/tableformer/accurate)

The models are about 384 MB combined. The CPU runtime is installed separately. Extraction uses the prepared files locally and never prepares models automatically.

For the published `pagewise-pdf-extractor` distribution and its separate API and CLI, see the [v0.3.0 packaging guide](https://github.com/ebmurha/pagewise-extractor/blob/v0.3.0/docs/PACKAGING.md).


## Isolated Marker runtime

Marker 2.2.1 requires a PDFium version through its `pdftext` dependency that conflicts with Pagewise's PDFium pin. The adapter inspects a caller-managed virtual environment at `<marker-model-cache-dir>/runtime` for `marker-pdf==2.2.1`, `indra-ocr==1.2.0` and `surya-ocr==0.24.0`. It checks package metadata without starting the interpreter. Marker execution remains disabled even when the runtime is present and `--marker-accept-terms` is supplied.

Live use requires qualification with a verified local model snapshot and font. The adapter reserves `indra/` and `fonts/GoNotoCurrent-Regular.ttf` under the supplied cache root for those assets. Review the [Marker model license](https://github.com/datalab-to/marker/blob/master/MODEL_LICENSE) and [Indra model license](https://github.com/datalab-to/indra/blob/main/MODEL_LICENSE) for eligibility, use, attribution and output terms. Pagewise does not install the separate runtime or download model files.
