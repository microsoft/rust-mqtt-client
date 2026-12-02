# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest


FIXTURES = Path(__file__).resolve().parent
RUNNER = FIXTURES / "run_command.py"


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

    def test_completed_commands_reap_background_descendants(self):
        for status in (0, 23):
            with self.subTest(status=status):
                started = time.monotonic()
                result = subprocess.run(
                    [
                        "bash", "-c",
                        'source "$1"; run_with_timeout 1s bash -c "$2"',
                        "_", str(FIXTURES / "lib.sh"), f"sleep 2 & exit {status}",
                    ],
                    capture_output=True, text=True, timeout=4,
                )
                self.assertEqual(result.returncode, status, result.stderr)
                self.assertLess(time.monotonic() - started, 1.5)

    def test_interruption_stops_timed_process_group_without_continuing(self):
        for group_signal, interruption, caller_trap in (
            (True, signal.SIGINT, False), (True, signal.SIGTERM, False),
            (False, signal.SIGINT, False), (False, signal.SIGTERM, False),
            (False, signal.SIGTERM, True),
        ):
            with self.subTest(group=group_signal, signal=interruption, trap=caller_trap), tempfile.TemporaryDirectory() as directory:
                child_pid = Path(directory) / "child.pid"
                handler = "trap 'echo caller-trap' TERM; " if caller_trap else ""
                process = subprocess.Popen(
                    [
                        "bash", "-c",
                        handler + 'set -e; source "$1"; run_with_timeout 30s bash -c '
                        "'trap \"\" INT TERM; echo $$ >\"$CHILD_PID\"; exec sleep 30'; "
                        "echo continued",
                        "_", str(FIXTURES / "lib.sh"),
                    ],
                    env={**os.environ, "CHILD_PID": str(child_pid)},
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    start_new_session=True,
                )
                child_group = None
                try:
                    deadline = time.monotonic() + 3
                    while not child_pid.exists() or not child_pid.read_text().strip():
                        self.assertLess(time.monotonic(), deadline, "Command never started")
                        time.sleep(0.01)
                    child_group = os.getpgid(int(child_pid.read_text()))
                    self.assertNotEqual(child_group, process.pid)
                    send_signal = os.killpg if group_signal else os.kill
                    send_signal(process.pid, interruption)
                    output, errors = process.communicate(timeout=8)
                    self.assertIn(process.returncode, (128 + interruption, -interruption), errors)
                    self.assertNotIn("continued", output)
                    self.assertIn("interrupted", errors)
                    if caller_trap:
                        self.assertIn("caller-trap", output)
                finally:
                    for group in (child_group, process.pid):
                        if group is not None:
                            try:
                                os.killpg(group, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                    process.communicate(timeout=5)

    def test_cluster_deletion_failure_aborts_provisioning(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            fixture = directory / "fixtures/brokers/aio-mq"
            fixture.parent.mkdir(parents=True)
            shutil.copytree(FIXTURES / "brokers/aio-mq", fixture)
            shutil.copy2(FIXTURES / "lib.sh", directory / "fixtures/lib.sh")
            shutil.copy2(RUNNER, directory / "fixtures/run_command.py")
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
        shutil.copy2(RUNNER, self.fixtures / "run_command.py")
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

    def scale_runner(self, *, factor=1, duration=None, grace=None, only=()):
        (self.fixtures / "run_command.py").write_text(
            "import os\nimport sys\n"
            "args = sys.argv[1:]\n"
            "if '--timeout' in args:\n"
            "    index = args.index('--timeout') + 1\n"
            "    value = float(args[index].removesuffix('s'))\n"
            f"    if not {only!r} or value in {only!r}:\n"
            f"        args[index] = str({duration!r} if {duration!r} is not None else value / {factor!r}) + 's'\n"
            "index = args.index('--kill-after') + 1\n"
            "value = float(args[index].removesuffix('s'))\n"
            f"args[index] = str({grace!r} if {grace!r} is not None else value / {factor!r}) + 's'\n"
            f"os.execv(sys.executable, [sys.executable, {str(RUNNER)!r}, *args])\n"
        )

    def prepare_broker_startup(self):
        for command in ("k3d", "helm"):
            self.write_script(self.commands / command, "exit 0\n")
        self.write_script(
            self.fixtures / "brokers/generate-certs.sh",
            'mkdir -p "$(dirname "$0")/certs"\n',
        )
        (self.fixtures / "lib.sh").write_text(
            (FIXTURES / "lib.sh").read_text() + "\n"
            "wait_for_port() { :; }\n"
            "wait_for_tls_port() { :; }\n"
        )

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

    def test_missing_python_fails_before_any_broker_is_started(self):
        commands = self.directory / "without-python"
        commands.mkdir()
        for command in ("bash", "dirname"):
            (commands / command).symlink_to(shutil.which(command))
        for broker in ("mosquitto", "emqx", "hivemq-ce", "aio-mq", "aio-mq-1.6.1"):
            with self.subTest(broker=broker):
                result = self.run_fixture("up.sh", broker, PATH=str(commands))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("'python3' is required", result.stderr)
                self.assertEqual(self.calls.read_text(), "")

    def test_failed_diagnostic_does_not_skip_other_evidence(self):
        result = self.run_fixture("diagnostics.sh", "mosquitto", FAIL_COMPOSE_PS="1")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("shared proxy failure evidence", result.stdout)
        self.assertIn("compose logs", self.calls.read_text())
        self.assertIn("exit 41", result.stderr)

    def test_nested_diagnostics_finish_before_the_outer_call_returns(self):
        broker = self.fixtures / "brokers/slow"
        broker.mkdir()
        self.write_script(
            broker / "diagnostics.sh",
            'cd "$(dirname "$0")"\nsource ../../lib.sh\n'
            "collect_diagnostic bash -c "
            "'trap \"\" TERM; echo $$ >\"$ACTIVE_PID\"; exec sleep 2'\n",
        )
        self.scale_runner(duration=1, only=(75,))
        self.write_script(
            self.fixtures / "check-nested.sh",
            'cd "$(dirname "$0")"\n'
            'status=0; bash ./diagnostics.sh "$1" || status=$?\n'
            'if kill -0 "$(<"$ACTIVE_PID")" 2>/dev/null; then echo survived; fi\n'
            'exit "$status"\n',
        )
        result = self.run_fixture(
            "check-nested.sh", "slow",
            ACTIVE_PID=str(self.directory / "active.pid"),
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertNotIn("survived", result.stdout)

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

    def test_startup_cancellation_stops_provisioning_before_error_cleanup(self):
        broker = self.fixtures / "brokers/slow"
        broker.mkdir()
        self.write_script(
            broker / "up.sh",
            'echo up >>"$CALLS"\ntrap "" INT TERM\n'
            'echo $$ >"$ACTIVE_PID"\nexec sleep 30\n',
        )
        self.write_script(
            broker / "diagnostics.sh",
            'echo diagnostics >>"$CALLS"\n'
            'if kill -0 "$(<"$ACTIVE_PID")" 2>/dev/null; then echo survived; fi\n',
        )
        self.write_script(broker / "down.sh", 'echo down >>"$CALLS"\n')
        active = self.directory / "active.pid"
        for interruption in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=interruption):
                active.unlink(missing_ok=True)
                self.calls.write_text("")
                process = subprocess.Popen(
                    ["bash", str(self.fixtures / "up.sh"), "slow"],
                    env={
                        **os.environ,
                        "TMPDIR": str(self.directory),
                        "CALLS": str(self.calls),
                        "ACTIVE_PID": str(active),
                    },
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    start_new_session=True,
                )
                child_group = None
                try:
                    deadline = time.monotonic() + 3
                    while not active.exists() or not active.read_text().strip():
                        self.assertLess(time.monotonic(), deadline, "Broker never started")
                        time.sleep(0.01)
                    child_group = os.getpgid(int(active.read_text()))
                    os.kill(process.pid, interruption)
                    output, errors = process.communicate(timeout=8)
                    self.assertNotEqual(process.returncode, 0, errors)
                    self.assertNotIn("survived", output)
                    self.assertEqual(self.calls.read_text().splitlines(), ["up", "diagnostics", "down"])
                finally:
                    for group in (child_group, process.pid):
                        if group is not None:
                            try:
                                os.killpg(group, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                    process.communicate(timeout=5)

    def test_shared_teardown_kills_term_resistant_backend_and_closes_output(self):
        for command in ("docker", "k3d"):
            self.write_script(self.commands / command, 'trap "" TERM\nexec sleep 2\n')
        self.scale_runner(duration=0.1, grace=0.1)
        for broker in ("mosquitto", "aio-mq", "aio-mq-1.6.1"):
            with self.subTest(broker=broker):
                started = time.monotonic()
                result = self.run_fixture(
                    "down.sh", broker,
                )
                self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
                self.assertLess(time.monotonic() - started, 1.5)
                self.assertIn("timed out", result.stderr)

    def test_diagnostics_attempt_every_command_when_commands_ignore_term(self):
        for command in ("docker", "kubectl"):
            self.write_script(
                self.commands / command,
                'echo "$*" >>"$CALLS"\ntrap "" TERM\nexec sleep 2\n',
            )
        self.scale_runner(factor=10)
        result = self.run_fixture(
            "diagnostics.sh", "aio-mq",
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertEqual(len(calls), 7, result.stdout + result.stderr)
        self.assertIn("logs aio-broker-operator-0", calls[-1])

    def test_readiness_does_not_retry_cancellation(self):
        self.prepare_broker_startup()
        self.write_script(
            self.commands / "kubectl",
            'if [[ ( "$STAGE" == resource && "$*" == *" nodes --all"* ) ||\n'
            '      ( "$STAGE" == broker && ( "$*" == *" get broker -o "* || "$*" == *"runtimeStatus.status"* ) ) ]]; then\n'
            '    echo poll >>"$CALLS"\n'
            '    if [[ ! -f "$CALLS.poll" ]]; then\n'
            '        : >"$CALLS.poll"\nexit "$CANCEL_STATUS"\n'
            "    fi\n"
            "fi\n"
            'if [[ "$*" == *" get broker -o "* ]]; then echo Running; fi\n',
        )
        clock = self.directory / "clock.sh"
        clock.write_text("sleep() { :; }\n")
        for stage, status in (("resource", 130), ("resource", 143), ("broker", 130), ("broker", 143)):
            with self.subTest(stage=stage, status=status):
                self.calls.write_text("")
                self.calls.with_suffix(".poll").unlink(missing_ok=True)
                result = self.run_fixture(
                    "brokers/aio-mq/up.sh", "aio-mq",
                    BASH_ENV=str(clock),
                    STAGE=stage, CANCEL_STATUS=str(status),
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                self.assertEqual(self.calls.read_text().splitlines(), ["poll"])
                self.assertNotIn("Broker is ready.", result.stdout)

    def test_readiness_rejects_success_after_the_deadline(self):
        self.prepare_broker_startup()
        self.scale_runner(duration=1, only=(300,))
        self.write_script(
            self.commands / "kubectl",
            'if [[ "$*" == *" get broker -o "* || "$*" == *"runtimeStatus.status"* ]]; then\n'
            "    sleep 1.2\necho Running\n"
            "fi\n",
        )
        result = self.run_fixture(
            "brokers/aio-mq/up.sh", "aio-mq",
        )
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertNotIn("Broker is ready.", result.stdout)

    def test_readiness_deadline_also_bounds_retry_sleep(self):
        self.prepare_broker_startup()
        self.scale_runner(duration=1, only=(300,))
        self.write_script(
            self.commands / "kubectl",
            'if [[ "$*" == *"runtimeStatus.status"* ]]; then\n'
            '    echo poll >>"$CALLS"\nexit 1\n'
            "fi\n",
        )
        started = time.monotonic()
        result = self.run_fixture("brokers/aio-mq/up.sh", "aio-mq")
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self.calls.read_text().splitlines(), ["poll"])

    def test_kubernetes_readiness_retries_lookup_errors_with_one_deadline(self):
        self.prepare_broker_startup()
        self.write_script(
            self.commands / "kubectl",
            'if [[ ( "$FAIL_RESOURCE" == crd && "$*" == *"crd/brokers.mqttbroker.iotoperations.azure.com"* ) ||\n'
            '      ( "$FAIL_RESOURCE" == nodes && "$*" == *" nodes --all"* ) ||\n'
            '      ( "$FAIL_RESOURCE" == broker && "$*" == *"runtimeStatus.status"* ) ]]; then\n'
            '    echo poll >>"$CALLS"\n'
            '    if [[ "${FAIL_ALL_POLLS:-0}" == 1 || ! -f "$CALLS.poll" ]]; then\n'
            '        : >"$CALLS.poll"\n'
            '        echo "injected Kubernetes lookup error" >&2\n'
            "        exit 1\n"
            "    fi\n"
            'elif [[ "$*" == *" get broker -o "* ]]; then\n'
            "    echo Running\n"
            "fi\n",
        )
        self.scale_runner(duration=1, only=(60, 120, 300))
        clock = self.directory / "clock.sh"
        clock.write_text("sleep() { :; }\n")
        for resource, always_fail in (
            ("crd", "0"), ("crd", "1"), ("nodes", "0"), ("nodes", "1"),
            ("broker", "0"), ("broker", "1"),
        ):
            with self.subTest(resource=resource, always_fail=always_fail):
                self.calls.write_text("")
                self.calls.with_suffix(".poll").unlink(missing_ok=True)
                result = self.run_fixture(
                    "brokers/aio-mq/up.sh", "aio-mq",
                    BASH_ENV=str(clock),
                    FAIL_ALL_POLLS=always_fail,
                    FAIL_RESOURCE=resource,
                )
                self.assertIn("injected Kubernetes lookup error", result.stderr)
                self.assertGreater(len(self.calls.read_text().splitlines()), 1)
                if always_fail == "1":
                    self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
                    self.assertIn("timed out", result.stderr)
                    self.assertNotIn("Broker is ready.", result.stdout)
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("Broker is ready.", result.stdout)


if __name__ == "__main__":
    unittest.main()
