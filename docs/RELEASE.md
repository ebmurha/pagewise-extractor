# Release and migration guide

Pagewise Extract 1.0.0 uses the distribution and CLI name `pagewise-extract` and the Python import `pagewise_extract`. The published `pagewise-pdf-extractor==0.3.0` retains its original import and CLI. Its [release notes](releases/v0.3.0.md) and [v0.3.0 source tag](https://github.com/ebmurha/pagewise-extractor/tree/v0.3.0) remain available.

## Install 1.0.0

Use Python 3.11 or newer with the base package and every extra. Python 3.12 is recommended.

Use a [local wheel or checkout](PACKAGING.md) to evaluate a candidate. Once 1.0.0 is published, pin the version in your environment:

```sh
python -m pip install "pagewise-extract==1.0.0"
```

For local OCR, install `"pagewise-extract[ocr]==1.0.0"` and use the existing compatible prepared cache or [prepare models explicitly](../README.md#local-ocr). The core package reads PDF text without downloading model data. Use an environment lockfile to reproduce dependencies as well as the Pagewise version.

## Upgrade and rollback

1. Keep the original environment, inputs, output directories and `progress.json` for the legacy release. Install 1.0.0 into a separate environment when migrating an existing application. The distributions have distinct imports and console commands, but their optional provider dependency requirements can differ.
2. Change imports from `pagewise_pdf_extractor` to `pagewise_extract` and commands from `pagewise-pdf-extractor` to `pagewise-extract`. For an in-memory result, use `extract()` with `ExtractOptions` or `pagewise-extract extract`. Consumers should use physical `page_refs` and handle partial or held results. Use `--pagewise` only when you want grouped page text.
3. For persistent outputs use `process_pdf()` or `pagewise-extract process` with a fresh output root. Apply your profile and compare status, provenance and page artifacts using representative inputs. A checkpoint from 0.3.0 cannot be resumed by 1.0.0. Start a new run and keep the older outputs available.
4. To roll back, return to the original environment, commands, configuration and output root. If recreating the old environment, install `pagewise-pdf-extractor==0.3.0` using its original lockfile and provider versions. Uninstall `pagewise-extract` from the 1.0.0 environment when you no longer need it.

See the [public API](API.md), [configuration and profiles](CONFIGURATION.md), and [integration guide](INTEGRATION.md).

## Maintainer release workflow

1. Complete the release review and obtain authorization. Merge the release PR using a method that preserves the reviewed commit. Confirm the resulting `main` tree matches the reviewed tree and that CI and CodeQL passed on the reviewed candidate. Verify the new PyPI project name, canonical documentation and image URLs before publication.
2. Protect the stable tag and restrict the GitHub `pypi` and `ghcr` environments to `main` with owner-controlled approvals. Register the PyPI pending Trusted Publisher for `pagewise-extract` with GitHub owner `ebmurha`, repository `pagewise-extractor`, workflow `publish.yml` and environment `pypi`. Confirm repository access to the GHCR package.
3. Create `v1.0.0` on the authorized `main` commit. Manually dispatch `publish.yml` from `main` with this tag, the full reviewed commit and tree SHAs, and publishing disabled. Download the run's `verified-release` artifact. Review the package metadata, wheel and source contents against the approved candidate. Inspect both images' inventories and Trivy reports in `security/`. The report for each image scans the archive used for publication, and `SHA256SUMS` covers those archives and their reports. Disposition actionable findings before approval. Validate the hashes, then record the successful run ID and SHA-256 of its `SHA256SUMS` file.
4. After approval, dispatch the same workflow and source with publishing enabled, the approved dry-run ID, and the approved manifest SHA-256. PyPI and GHCR use the verified dry-run artifacts. Container tags are `1.0.0` and `1.0.0-ocr` under `ghcr.io/ebmurha/pagewise-extract`. Record the resulting registry digests. If only one destination publishes successfully, check what is already available before retrying.
5. Verify the published artifacts, installed CLI/API and package description. Activate live package badges only after the registry and download sources resolve. PyPI descriptions are part of the uploaded artifact, so schedule any later description or badge change for a future release.

## Release notes

- [1.0.0](releases/v1.0.0.md)
- [0.3.0](releases/v0.3.0.md)
- [0.2.0](releases/v0.2.0.md)
- [0.1.1](releases/v0.1.1.md)
- [0.1.0](releases/v0.1.0.md)
- [Changelog](../CHANGELOG.md)
