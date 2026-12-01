# Development tooling

The client library is Rust. Python is used only for repository automation and
the network-test proxy fixture; library consumers do not need it.

## Python

[`.python-version`](../.python-version) pins the tooling to Python 3.12. We pin
the minor version, allowing patch updates without changing the project's Python
baseline. Every CI job that executes repository Python code explicitly runs
SHA-pinned `actions/setup-python` with this file, including the network fixture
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
as Make's script tests and the network-test proxy:

```bash
uv run --no-project make network-test BROKER=mosquitto
```

Alternatively, activate a Python 3.12 environment before running the existing
`python3` and `make` commands. Do not replace Ubuntu's system Python or change
the global `python3` symlink.

When changing the Python baseline, update the version file and validate both
the CI script tests and the network proxy. Agentic workflow sources must also
be recompiled using their documented, pinned gh-aw compiler after workflow
changes; never edit generated lock workflows manually.

## Live fixture failures

The [interop workflow](../.github/workflows/interop.yaml) separates fixture
startup, tests, and teardown, with phase deadlines that leave time to upload
logs before the job deadline. A failed operation stays failed; there are no
automatic reruns to turn intermittent failures green.

The shared [readiness probes](../tests/network/fixtures/lib.sh) bound individual
TCP connects and TLS handshakes as well as the overall polling window. Fixtures
require GNU `timeout` from coreutils, available on the Ubuntu CI runners.
AIO MQ also bounds k3d creation/deletion, Helm operations, and Kubernetes
requests. Cluster-deletion errors are not ignored.

On AIO MQ provisioning failure, bounded diagnostics run before error cleanup
deletes the cluster. Test failures collect the same diagnostics before teardown.
The `fixture-logs-<broker>-<attempt>` artifact contains startup, test, teardown,
and any diagnostic output, including the cluster's containers, Kubernetes
resources/events, and broker/operator logs. Certificates, private keys, and
service-account token files are not included. Individual diagnostic failures
are reported without replacing the original provisioning failure.
