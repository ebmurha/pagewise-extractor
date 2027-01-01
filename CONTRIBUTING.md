# Contributing to Pagewise Extract

Open a [GitHub issue](https://github.com/ebmurha/pagewise-extractor/issues) for reproducible bugs or feature requests. Include the version, platform, selected capability and a small synthetic input. Use the [security reporting route](SECURITY.md) for vulnerabilities.

```sh
python -m pip install -e .
python -m unittest discover -s tests
pagewise-extract --help
```

Use an isolated environment for optional dependencies and synthetic fixtures for extraction tests. For package or CLI changes, also test the [installed wheel](docs/PACKAGING.md) outside the checkout.

Code lives in `src/pagewise_extract/` and tests in `tests/`. Use the [provider contract](docs/API.md) to contribute a compatible adapter or publish it independently. Keep applicable upstream attribution and terms for contributions of third-party code, assets or models.

For collaboration, provider integrations or research inquiries, contact [admin@riseos.work](mailto:admin@riseos.work).
