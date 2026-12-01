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
                "docker": "exit 0\n",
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
            self.assertIn("[aio-mq diagnostics]", result.stdout)
            self.assertIn("AIO MQ diagnostics were incomplete", result.stderr)
            self.assertNotIn("cluster create", calls.read_text())


if __name__ == "__main__":
    unittest.main()
