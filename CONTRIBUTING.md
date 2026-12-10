# Contributing

We accept bug reports, fixes, documentation, new data sources and improved tool descriptions.

## How to contribute

1. **Open an issue first.** For a bug, give your biomedmcp version, the tool or command, a minimal example, and the expected and observed behavior. To propose a data source or feature, describe what it answers, the provider and its terms of use. Except for typo fixes, wait for a maintainer to agree on the approach before you open a pull request.
2. **Open a focused pull request.** Make one change per pull request, link its issue (`Closes #123`) and run the tests below first.
3. **Review and release.** Accepted changes are reviewed, tested and credited in a later public release. The hosted service and public releases may update at different times.

Contributions are licensed under the repository's [Apache-2.0 license](LICENSE). Keep credentials, patient data and sensitive research out of issues. Report security issues privately to [helpdesk@unibiointelligence.com](mailto:helpdesk@unibiointelligence.com), not in public issues.

## Development

Install Python 3.13+ and uv, then run:

```sh
uv sync --frozen
uv run --frozen pytest tests -q
./scripts/test-local.sh
```

Docker is required for the last command, which checks the container build and Redis integration. Use synthetic fixtures for repeatable tests; keep live provider checks separate.

For further detail, see [CI checks](docs/development/ci-governance.md), [live checks](docs/operations.md#qualification-and-live-observations), [runtime observations](docs/development/runtime-observations.md), [request limits](docs/operations.md#http-request-budgets), [retries](docs/operations.md#public-provider-retry-and-infrastructure-policy) and [release recovery](docs/development/release-recovery.md).

State for the local command-line interface (CLI) is stored under `$XDG_STATE_HOME/biomedmcp` (default `~/.local/state/biomedmcp`). Choose another private directory with `UBI_LOCAL_STATE_DIR` or `--state-dir`; use directory mode `0700` and file mode `0600`. Restart a query after cursor expiry or a state reset.

HTTP clients use localhost by default. For proxies or browser clients, set explicit `UBI_HTTP_ALLOWED_HOSTS` and `UBI_HTTP_ALLOWED_ORIGINS` values. Wildcards are not accepted, forwarded headers are not trusted, and these settings do not configure CORS. Provider keys belong in environment variables or secret storage.

## Add a source to your own install

Start from the public source tree and run your fork locally with `uv sync --frozen`.
The [public research profile](docs/public-research-profile.md) uses a separately
reviewed set of source operations for the hosted connector.

1. Add a Python module exporting a FastMCP server named `mcp`. Define typed,
   bounded read operations on it. Include an original record link and the
   upstream release or access date in returned records. A module inside
   `src/biomedmcp/` is included in the existing wheel package. For a separate
   bundled package, follow the existing entries in [pyproject.toml](pyproject.toml).
2. Give the source an ID and add its module path to
   [provider_registry.json](src/biomedmcp/provider_registry.json). Use
   `required_env` for settings needed to enable the source. Read credential
   values from the environment or local secret storage.
3. Add the source's actual license, evidence links and permitted data fields to
   [source_licenses.json](src/biomedmcp/source_licenses.json). Add the names of
   its source-specific operations to `ADVANCED` in
   [native/catalog.py](src/biomedmcp/native/catalog.py) so that `query_source`
   validates and calls those operations.
4. Run `uv run --frozen biomedmcp get_capabilities '{"source":"example-catalog"}'`
   with your source ID. Use the returned operation schema to test `query_source`
   with a known record and an invalid request. Exercise provider failure with
   a fixture so an unavailable source reports an error.

For a contribution to the shared distribution, update the generated catalogs
with `uv run --frozen python scripts/regenerate-governance.py` and run the
development checks above.
