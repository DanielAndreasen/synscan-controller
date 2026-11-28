# synscan-controller

Controller for Sky-Watcher SynScan mounts (EQMOD protocol over the SynScan
WiFi adapter).

## Development

Managed with [uv](https://docs.astral.sh/uv/). Requires Python 3.14 (uv
auto-installs it per `requires-python`).

```sh
uv sync                          # create .venv + install dev deps
uv run pytest -q -n auto         # run the test suite (pytest-xdist)
uv run synscan-controller --help # CLI smoke check
uv tool run ruff check           # lint
uv tool run ty check             # typecheck
```

Layout: src layout (`src/synscan_controller/`), tests in `tests/`. CI
(`.github/workflows/ci.yml`) runs the same commands on push and PR.
