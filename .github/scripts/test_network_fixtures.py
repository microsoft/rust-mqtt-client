# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest


FIXTURES = Path(__file__).resolve().parents[2] / "tests/network/fixtures"


class FixtureDeadlineTests(unittest.TestCase):
    def test_tls_listener_that_never_handshakes_has_a_deadline(self):
        connected = threading.Event()
        release = threading.Event()
        with tempfile.TemporaryDirectory() as directory:
            certificate = Path(directory) / "ca.crt"
            result = subprocess.run(
                [
                    "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                    "-days", "1", "-subj", "/CN=localhost",
                    "-keyout", str(Path(directory) / "key.pem"),
                    "-out", str(certificate),
                ],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

            with socket.create_server(("127.0.0.1", 0)) as listener:
                listener.settimeout(3)

                def stall_handshake():
                    with listener.accept()[0]:
                        connected.set()
                        release.wait(10)

                server = threading.Thread(target=stall_handshake, daemon=True)
                server.start()
                started = time.monotonic()
                process = subprocess.Popen(
                    [
                        "bash", "-c",
                        'source "$1"; wait_for_tls_port 127.0.0.1 "$2" "$3" 1',
                        "_", str(FIXTURES / "lib.sh"),
                        str(listener.getsockname()[1]), str(certificate),
                    ],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                try:
                    self.assertTrue(connected.wait(3), "TLS probe never connected")
                    _, errors = process.communicate(timeout=6)
                    self.assertLess(time.monotonic() - started, 6)
                    self.assertNotEqual(process.returncode, 0)
                    self.assertIn("TLS handshake failed", errors)
                finally:
                    release.set()
                    process.communicate(timeout=6)
                    server.join(timeout=1)

    def test_deadline_kills_a_command_that_ignores_termination(self):
        result = subprocess.run(
            [
                "bash", "-c",
                'source "$1"; run_with_timeout 0.1s bash -c '
                "'trap \"\" TERM; exec sleep 30'",
                "_", str(FIXTURES / "lib.sh"),
            ],
            capture_output=True, text=True, timeout=8,
        )
        self.assertIn(result.returncode, (124, 137))
        self.assertIn("timed out", result.stderr)

    def test_deadline_preserves_command_failure(self):
        result = subprocess.run(
            [
                "bash", "-c",
                'source "$1"; run_with_timeout 2s bash -c "exit 23"',
                "_", str(FIXTURES / "lib.sh"),
            ],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 23)

    def test_cluster_deletion_failure_aborts_provisioning(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            fixture = directory / "fixtures/brokers/aio-mq"
            fixture.parent.mkdir(parents=True)
            shutil.copytree(FIXTURES / "brokers/aio-mq", fixture)
            shutil.copy2(FIXTURES / "lib.sh", directory / "fixtures/lib.sh")
            commands = directory / "bin"
            commands.mkdir()
            calls = directory / "calls"
            scripts = {
                "k3d": (
                    'echo "k3d $*" >>"$CALLS"\n'
                    'case "$1 $2" in\n'
                    '  "cluster delete") echo "cluster deletion failed" >&2; exit 23;;\n'
                    '  "cluster create") exit 97;;\n'
                    "esac\n"
                ),
                "kubectl": "exit 41\n",
                "helm": "exit 0\n",
            }
            for name, script in scripts.items():
                executable = commands / name
                executable.write_text("#!/usr/bin/env bash\n" + script)
                executable.chmod(0o755)
            result = subprocess.run(
                ["bash", str(fixture / "up.sh")],
                env={
                    **os.environ,
                    "PATH": f"{commands}:{os.environ['PATH']}",
                    "CALLS": str(calls),
                    "MQ_CLUSTER_NAME": "fixture-deletion-test",
                },
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
            self.assertIn("cluster deletion failed", result.stderr)
            self.assertNotIn("cluster create", calls.read_text())


class FixtureDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name)
        self.fixtures = self.directory / "fixtures"
        for source in FIXTURES.rglob("*.sh"):
            target = self.fixtures / source.relative_to(FIXTURES)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        self.commands = self.directory / "bin"
        self.commands.mkdir()
        self.calls = self.directory / "calls"
        self.calls.write_text("")
        (self.directory / "ms-mqtt-network-proxy.log").write_text(
            "shared proxy failure evidence\n"
        )
        self.write_script(
            self.commands / "docker",
            'printf "docker:%s:%s\\n" "$PWD" "$*" >>"$CALLS"\n'
            'echo "docker evidence: $*"\n'
            'if [[ "$*" == "compose ps --all" && "${FAIL_COMPOSE_PS:-0}" == 1 ]]; then\n'
            "    exit 41\n"
            "fi\n",
        )
        self.write_script(
            self.commands / "kubectl",
            'printf "kubectl:%s:%s\\n" "$PWD" "$*" >>"$CALLS"\n'
            'echo "kubectl evidence: $*"\n',
        )

    def write_script(self, path, body):
        path.write_text("#!/usr/bin/env bash\n" + body)
        path.chmod(0o755)

    def run_fixture(self, script, broker, **environment):
        return subprocess.run(
            ["bash", str(self.fixtures / script), broker],
            env={
                **os.environ,
                "PATH": f"{self.commands}:{os.environ['PATH']}",
                "TMPDIR": str(self.directory),
                "CALLS": str(self.calls),
                "MQ_CLUSTER_NAME": "fixture-diagnostics-test",
                **environment,
            },
            capture_output=True, text=True, timeout=10,
        )

    def test_all_brokers_include_shared_proxy_and_backend_diagnostics(self):
        for broker in ("mosquitto", "emqx", "hivemq-ce", "aio-mq", "aio-mq-1.6.1"):
            with self.subTest(broker=broker):
                self.calls.write_text("")
                result = self.run_fixture("diagnostics.sh", broker)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("shared proxy failure evidence", result.stdout)
                calls = self.calls.read_text()
                if broker.startswith("aio-mq"):
                    self.assertIn("--context=k3d-fixture-diagnostics-test", calls)
                    self.assertIn("get nodes,pods", calls)
                else:
                    self.assertIn(
                        f"docker:{self.fixtures / 'brokers' / broker}:compose ps --all",
                        calls,
                    )
                    self.assertIn("compose logs", calls)

    def test_failed_diagnostic_does_not_skip_other_evidence(self):
        result = self.run_fixture("diagnostics.sh", "mosquitto", FAIL_COMPOSE_PS="1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("shared proxy failure evidence", result.stdout)
        self.assertIn("compose logs", self.calls.read_text())
        self.assertIn("exit 41", result.stderr)

    def test_startup_failure_collects_before_cleanup_and_keeps_original_exit(self):
        broker = self.fixtures / "brokers/failing"
        broker.mkdir()
        self.write_script(broker / "up.sh", 'echo up >>"$CALLS"\nexit 23\n')
        self.write_script(
            broker / "diagnostics.sh",
            'echo diagnostics >>"$CALLS"\n'
            'echo "broker failure evidence"\n'
            "exit 41\n",
        )
        self.write_script(
            broker / "down.sh",
            'echo down >>"$CALLS"\n'
            'echo "cleanup failed" >&2\n'
            "exit 31\n",
        )
        result = self.run_fixture("up.sh", "failing")
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["up", "diagnostics", "down"])
        self.assertIn("shared proxy failure evidence", result.stdout)
        self.assertIn("broker failure evidence", result.stdout)
        self.assertIn("fixture diagnostics were incomplete", result.stderr)
        self.assertIn("cleanup failed", result.stderr)

    def test_shared_teardown_bounds_a_stalled_broker(self):
        broker = self.fixtures / "brokers/slow"
        broker.mkdir()
        self.write_script(broker / "down.sh", "sleep 2\n")
        self.write_script(
            self.commands / "timeout",
            'shift 2\nexec "$REAL_TIMEOUT" --kill-after=0.1s 0.1s "$@"\n',
        )
        started = time.monotonic()
        result = self.run_fixture(
            "down.sh", "slow", REAL_TIMEOUT=shutil.which("timeout"),
        )
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertIn("timed out", result.stderr)


if __name__ == "__main__":
    unittest.main()
