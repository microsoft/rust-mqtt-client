# Development tooling

The client library is Rust. Python is used only for repository automation and
interop-test fixture tooling; library consumers do not need it.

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

`make test-infra` runs both the repository automation tests and the
[fixture regression tests](../tests/interop/fixtures/test_fixtures.py), without
provisioning a live broker. Fixture regressions require Linux and are explicitly
skipped on other hosts; the portable automation tests still run.

When changing the Python baseline, update the version file and validate both
the CI script tests and the fixture tooling. Agentic workflow sources must also
be recompiled using their documented, pinned gh-aw compiler after workflow
changes; never edit generated lock workflows manually.

## Live fixture failures

The [interop workflow](../.github/workflows/interop.yaml) bounds setup and each
fixture lifecycle phase separately, leaving time to upload logs and run post
actions before the job deadline. A failed operation stays failed; there are no
automatic reruns to turn intermittent failures green.
CI lifecycle steps execute the supervisor as their entry process, including
the complete logging pipeline, so step-level cancellation finishes reaping
before diagnostics or teardown can begin.
Successful startup explicitly hands long-lived fixtures to the teardown hooks.
Failure or cancellation before that handoff reaps the entire command tree.
Signal delivery is serialized with the handoff decision.

The shared [readiness probes](../tests/interop/fixtures/lib.sh) bound individual
TCP connects and TLS handshakes as well as the overall polling window.
Startup checks shared prerequisites before provisioning. The standard-library
[command supervisor](../tests/interop/fixtures/run_command.py) uses Linux
child-subreaper and process-descriptor APIs to own and reap complete command
trees, including nested diagnostics and descendants in other process groups.
By default it cleans up after every exit, preserves command failures and
caller signal handlers, and detects caller termination. Command results are
classified against the deadline before descendant cleanup uses its separate
grace period, so cleanup cannot turn an on-time success into a timeout.
Cancellation and caller termination remain authoritative through cleanup.
Interrupted readiness probes abort rather than retrying cancelled work; late
readiness is not accepted.
Exited descendants are reaped while the main command runs, so teardown does
not mistake a stopped process for a live one.
Startup defers cancellation across command launch and PID registration, then
stops and awaits the registered work before error cleanup.
Proxy PID publication uses the same cancellation guard; a publication failure
stops and reaps the new proxy before error cleanup.
Malformed proxy PID files are discarded with a warning and no signal;
unreadable metadata and invalid explicit process identifiers remain errors.
The startup failure handler defers later INT/TERM while finishing bounded cleanup.
Interrupted shell waits are retried until the registered supervisors exit, so
diagnostics cannot race ongoing shutdown.

Each broker supplies `up.sh`, `down.sh`, and `diagnostics.sh` hooks. The shared
[diagnostics entrypoint](../tests/interop/fixtures/diagnostics.sh) captures proxy
evidence and invokes the selected broker's hook with a deadline. Hooks reuse
the shared command collector and gather status and recent logs, not credentials.
Backend-specific commands belong beside their fixture implementation.
Teardown hooks use `exec` for their terminal command.

Startup failures collect diagnostics before cleanup; CI uses the same
entrypoint for test failures and as a fallback after startup failure, including
a startup step timeout. Collection deadlines include the forced-kill grace
period. Diagnostic or cleanup errors are reported without replacing the
original failure. Coverage failures collect through the same entrypoint before
teardown, with a workflow fallback if coverage is interrupted.
The `fixture-logs-<broker>-<attempt>` and `fixture-logs-coverage-<attempt>`
artifacts retain lifecycle commands and any diagnostic output.
To inspect running fixtures locally, invoke the
diagnostics entrypoint with the broker name before stopping them.

## Workflow dry runs

State-changing workflow validation uses **dry run** terminology: `dry_run` for
workflow inputs, `DRY_RUN` for environment variables, and `--dry-run` for Python
script options. A dry run executes checks and validates proposed actions without
changing durable repository or external-service state. Reports and validation
artifacts are still produced. PR validation must enforce this mode rather than
allow a caller to enable mutations. Workflows without state-changing actions do
not need a dry-run option.
