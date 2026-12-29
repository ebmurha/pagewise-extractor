# Contributing to Pagewise Extract

Install the project and run the unit tests from your checkout.

```sh
python -m pip install -e .
python -m unittest discover -s tests
pagewise-extract --help
```

The optional compatibility tests for the published PDF-to-Markdown behavior use PyMuPDF and NumPy. Use an isolated environment when installing these test dependencies.

Code lives in `src/pagewise_extract/`, providers under `src/pagewise_extract/providers/`, and public tests under `tests/`. Use synthetic fixtures for extraction tests.

Changes to distribution metadata or the console entry point should also be verified from an installed wheel outside the checkout. See the [packaging guide](docs/PACKAGING.md).
