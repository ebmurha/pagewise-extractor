# Packaging

The development distribution is `pagewise-extract` at `1.0.0.dev5`. It installs the `pagewise_extract` package and `pagewise-extract` console command. The base install depends only on PDFium.

Build a local wheel from the repository root.

```sh
python -m pip install build
python -m build --wheel
```

In an isolated environment outside the checkout, install the wheel and check the command. Replace the example wheel path with your local artifact path.

```sh
python -m pip install path/to/pagewise_extract-1.0.0.dev5-py3-none-any.whl
pagewise-extract doctor
```

Install `"path/to/pagewise_extract-1.0.0.dev5-py3-none-any.whl[ocr]"` for local JPEG, PNG and PDF OCR. The extra selects CPU ONNX Runtime 1.23.2 on Python 3.10 and 1.32.0 on Python 3.11 and newer. Prepare the model separately with `pagewise-extract models prepare`.

Install the `preprocessing` extra for raster preparation with Pillow and NumPy. Install both extras as `[ocr,preprocessing]` to combine raster preparation with Pagewise OCR.

Install the `images` extra for PNG output from PDF image decoding, page renders, or crops. This extra adds Pillow. The base install supports original embedded JPEG output and Markdown serialization.

For the published `pagewise-pdf-extractor` distribution and its separate API and CLI, see the [v0.3.0 packaging guide](https://github.com/ebmurha/pagewise-extractor/blob/v0.3.0/docs/PACKAGING.md).
