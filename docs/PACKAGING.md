# Packaging

The development distribution is `pagewise-extract` at `1.0.0.dev0`. It installs the `pagewise_extract` package and `pagewise-extract` console command. PDFium is its only runtime dependency.

Build a local wheel from the repository root.

```sh
python -m pip install build
python -m build --wheel
```

In an isolated environment outside the checkout, install the wheel and check the command. Replace the example wheel path with your local artifact path.

```sh
python -m pip install path/to/pagewise_extract-1.0.0.dev0-py3-none-any.whl
pagewise-extract doctor
```

For the published `pagewise-pdf-extractor` distribution and its separate API and CLI, see the [v0.3.0 packaging guide](https://github.com/ebmurha/pagewise-extractor/blob/v0.3.0/docs/PACKAGING.md).
