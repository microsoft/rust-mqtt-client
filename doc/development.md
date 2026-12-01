# Development tooling

The client library is Rust. Python is used only for repository automation and
the interop-test proxy fixture; library consumers do not need it.

## Python

[`.python-version`](../.python-version) pins the tooling to Python 3.12. We pin
the minor version, allowing patch updates without changing the project's Python
baseline. Every CI job that executes repository Python code explicitly runs
SHA-pinned `actions/setup-python` with this file, including the interop fixture
and coverage jobs. Jobs that only build or test Rust do not need Python setup.

For local development, [uv](https://docs.astral.sh/uv/getting-started/installation/)
reads the same pin. From the repository root, run:

```bash
uv python install
uv run --no-project python3 --version
uv run --no-project python3 -B -m unittest discover -s .github/scripts -p 'test_*.py'
uv run --no-project make check
uv run --no-project make test-infra
```

`--no-project` is intentional: these scripts use only Python's standard library,
so no Python package project or dependency installation is needed. The selected
interpreter is on `PATH` for the whole command, including child processes such
as Make's script tests and the interop-test proxy:

```bash
uv run --no-project make interop-test BROKER=mosquitto
```

Alternatively, activate a Python 3.12 environment before running the existing
`python3` and `make` commands. Do not replace Ubuntu's system Python or change
the global `python3` symlink.

When changing the Python baseline, update the version file and validate both
the CI script tests and the interop proxy. Agentic workflow sources must also
be recompiled using their documented, pinned gh-aw compiler after workflow
changes; never edit generated lock workflows manually.

## Workflow dry runs

State-changing workflow validation uses **dry run** terminology: `dry_run` for
workflow inputs, `DRY_RUN` for environment variables, and `--dry-run` for Python
script options. A dry run executes checks and validates proposed actions without
changing durable repository or external-service state. Reports and validation
artifacts are still produced. PR validation must enforce this mode rather than
allow a caller to enable mutations. Workflows without state-changing actions do
not need a dry-run option.
