# Pagewise Extract

Pagewise Extract is a Python library and CLI for extracting native PDF text in memory, with physical page references and optional page grouping. Compatible providers can handle other document formats through the same result interface.

## Development installation

The `pagewise-extract` distribution is available for local development as `1.0.0.dev18`. Install it from your checkout.

```sh
python -m pip install -e .
pagewise-extract doctor
pagewise-extract extract document.pdf --format json
```

The base distribution installs PDFium and uses embedded text. Use `--pagewise` to include page text alongside the document text and its physical page references.

```python
from pagewise_extract import ExtractOptions, extract

result = extract("document.pdf", options=ExtractOptions(pagewise=True))
print(result.status)
print(result.text)
```

For local OCR on scanned PDF pages or JPEG and PNG images, install the optional extra and prepare the selected models. This example uses French.

```sh
python -m pip install -e ".[ocr]"
pagewise-extract models prepare --language fr
pagewise-extract extract scan.pdf --ocr auto --language fr --format json
```

See the [API and provider reference](docs/API.md), [packaging guide](docs/PACKAGING.md), and [contributing instructions](CONTRIBUTING.md).

## Published release

The published `pagewise-pdf-extractor` 0.3.0 package provides page-level Markdown files, OCR through Marker, optional Ollama fallback, and progress files. Install that version to use those interfaces.

```sh
python -m pip install pagewise-pdf-extractor==0.3.0
```

See the [v0.3.0 documentation](https://github.com/ebmurha/pagewise-extractor/tree/v0.3.0), [PyPI release](https://pypi.org/project/pagewise-pdf-extractor/0.3.0/), and [changelog](CHANGELOG.md).
