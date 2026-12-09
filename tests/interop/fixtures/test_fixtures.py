# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest


if sys.platform != "linux":
    raise unittest.SkipTest("Fixture regressions require Linux process supervision")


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

    def test_cleanup_grace_preserves_on_time_command_success(self):
        started = time.monotonic()
        result = subprocess.run(
            [
                "python3", str(RUNNER), "--timeout", "1s", "--kill-after", "1.5s",
                "--parent-pid", str(os.getpid()), "--", "bash", "-c",
                'trap "" TERM; sleep 3 &',
            ],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertGreater(time.monotonic() - started, 1.5)

    def test_owner_exit_during_cleanup_is_still_cancellation(self):
        code = (
            "import importlib.util\nimport os\nimport select\nimport signal\nimport sys\n"
            "spec = importlib.util.spec_from_file_location('fixture_runner', sys.argv[1])\n"
            "runner = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(runner)\n"
            "owner = int(sys.argv[2])\n"
            "cleanup = runner.terminate_children\n"
            "def terminate_children(process, grace):\n"
            "    fd = os.pidfd_open(owner)\n"
            "    try:\n"
            "        os.kill(owner, signal.SIGTERM)\n"
            "        assert select.select([fd], [], [], 2)[0], 'Test owner did not exit'\n"
            "    finally:\n"
            "        os.close(fd)\n"
            "    cleanup(process, grace)\n"
            "runner.terminate_children = terminate_children\n"
            "sys.exit(runner.run(['true'], 10, 0.1, os.getppid(), owner, False))\n"
        )
        owner = subprocess.Popen(["sleep", "30"])
        try:
            result = subprocess.run(
                ["python3", "-B", "-c", code, str(RUNNER), str(owner.pid)],
                capture_output=True, text=True, timeout=5,
            )
            self.assertEqual(result.returncode, 143, result.stderr)
            self.assertIn("interrupted", result.stderr)
        finally:
            owner.terminate()
            owner.wait(timeout=5)

    def test_running_command_reaps_the_stopped_proxy_promptly(self):
        with tempfile.TemporaryDirectory() as directory:
            started = time.monotonic()
            result = subprocess.run(
                [
                    "bash", "-c", 'source "$1"; shift; run_with_timeout 10s "$@"',
                    "_", str(FIXTURES / "lib.sh"),
                    "bash", "-c",
                    'source "$1"; bash -c \'sleep 30 >/dev/null 2>&1 & echo "$!" >"$1"\' '
                    '_ "$PROXY_PID_FILE"; proxy_down',
                    "_", str(FIXTURES / "proxy.sh"),
                ],
                env={**os.environ, "TMPDIR": directory},
                capture_output=True, text=True, timeout=8,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertLess(time.monotonic() - started, 2)

    def test_handoff_serializes_cancellation(self):
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            wrapper = directory / "trace.py"
            wrapper.write_text(
                "import linecache\nimport os\nfrom pathlib import Path\n"
                "import runpy\nimport signal\nimport sys\n"
                f"original = {str(RUNNER)!r}\n"
                "def trace(frame, event, arg):\n"
                "    if event == 'line' and frame.f_code.co_filename == original:\n"
                "        line = linecache.getline(original, frame.f_lineno).strip()\n"
                "        before = 'handoff_on_success and status == 0' in line\n"
                "        pending = line == 'for signum in signals & signal.sigpending():'\n"
                "        commit = line == 'handed_off = True'\n"
                "        if (os.environ['POINT'] == 'before' and before) or (os.environ['POINT'] == 'pending' and pending) or (os.environ['POINT'] == 'commit' and commit):\n"
                "            sys.settrace(None)\n"
                "            os.kill(os.getpid(), int(os.environ['INTERRUPTION']))\n"
                "            Path(os.environ['OBSERVATION']).write_text(str(frame.f_locals['interrupted']))\n"
                "    return trace\n"
                "sys.settrace(trace)\n"
                "runpy.run_path(original, run_name='__main__')\n"
            )
            active = directory / "active.pid"
            observation = directory / "observation"
            for point, interruption in (
                ("before", signal.SIGINT), ("before", signal.SIGTERM),
                ("pending", signal.SIGINT), ("pending", signal.SIGTERM),
                ("commit", signal.SIGINT), ("commit", signal.SIGTERM),
            ):
                with self.subTest(point=point, signal=interruption):
                    active.unlink(missing_ok=True)
                    observation.unlink(missing_ok=True)
                    child_fd = None
                    try:
                        result = subprocess.run(
                            [
                                "python3", str(wrapper), "--timeout", "10s",
                                "--kill-after", "0.1s", "--parent-pid", str(os.getpid()),
                                "--handoff-on-success", "--", "bash", "-c",
                                'sleep 30 >/dev/null 2>&1 & echo "$!" >"$1"',
                                "_", str(active),
                            ],
                            env={
                                **os.environ, "POINT": point,
                                "INTERRUPTION": str(int(interruption)),
                                "OBSERVATION": str(observation),
                            },
                            capture_output=True, text=True, timeout=5,
                        )
                        recorded = int(observation.read_text())
                        try:
                            child_fd = os.pidfd_open(int(active.read_text()))
                        except ProcessLookupError:
                            pass
                        if point == "before":
                            self.assertNotEqual(recorded, 0)
                        if point != "commit" or recorded or result.returncode:
                            self.assertEqual(result.returncode, 128 + interruption, result.stderr)
                            self.assertIsNone(child_fd, "Recorded cancellation left a child alive")
                        else:
                            self.assertEqual(result.returncode, 0, result.stderr)
                            self.assertIsNotNone(child_fd, "Successful handoff killed its fixture")
                    finally:
                        if child_fd is not None:
                            try:
                                signal.pidfd_send_signal(child_fd, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                            os.close(child_fd)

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
        self.fixtures = self.directory / "workspace/tests/interop/fixtures"
        for source in FIXTURES.rglob("*.sh"):
            target = self.fixtures / source.relative_to(FIXTURES)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
        shutil.copy2(RUNNER, self.fixtures / "run_command.py")
        shutil.copy2(FIXTURES / "run_interop.py", self.fixtures / "run_interop.py")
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

    def session_command(self, mode="test", *, broker="slow", features="", timeout="360s", startup_timeout="720s"):
        workspace = self.directory / "workspace"
        runner_temp = self.directory / "runner"
        command = [
            sys.executable, "-B", str(self.fixtures / "run_interop.py"),
            "--mode", mode, "--broker", broker, "--features", features,
            "--startup-timeout", startup_timeout, "--timeout", timeout,
            "--parent-pid", str(os.getpid()),
            "--log-dir", str(runner_temp / "fixture-logs"),
        ]
        options = {
            "cwd": workspace,
            "env": {
                **os.environ,
                "PATH": f"{self.commands}:{os.environ['PATH']}",
                "TMPDIR": str(self.directory),
                "RUNNER_TEMP": str(runner_temp),
                "CALLS": str(self.calls),
                "GITHUB_OUTPUT": str(self.directory / "outputs"),
            },
        }
        return command, options

    def prepare_session(self):
        broker = self.fixtures / "brokers/slow"
        broker.mkdir(exist_ok=True)
        for hook in ("up.sh", "down.sh", "diagnostics.sh"):
            self.write_script(broker / hook, "exit 0\n")
        for script, phase in (("up.sh", "startup"), ("down.sh", "teardown"), ("diagnostics.sh", "diagnostics")):
            prefix = 'if [[ "${1:-}" == "--no-rollback" ]]; then shift; fi\n' if script == "up.sh" else ""
            self.write_script(self.fixtures / script, prefix + f'echo "{phase}:$1" >>"$CALLS"\n')
        self.write_script(self.commands / "cargo", 'echo "cargo:$MQTT_SERVER:$*" >>"$CALLS"\n')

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
                    self.assertIn("--all-namespaces", calls)
                    self.assertIn("logs aio-broker-health-manager-0", calls)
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
        self.scale_runner(duration=1, only=(90,))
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
        bootstrap = self.directory / "race.sh"
        bootstrap.write_text(r'''
export RACE_OWNER_PID="${RACE_OWNER_PID:-$$}"
if [[ "$$" == "$RACE_OWNER_PID" && "$RACE_STAGE" == registering ]]; then
    set -T
    trap '
        if [[ "$BASH_COMMAND" == "pid=\$!" && ! -e "$RACE_MARKER" ]]; then
            while [[ ! -s "$ACTIVE_PID" ]]; do sleep 0.01; done
            : >"$RACE_MARKER"
            kill -s "$RACE_SIGNAL" "$$"
        fi
    ' DEBUG
fi
''')
        marker = self.directory / "race.marker"
        waiting = self.directory / "cleanup-wait"
        library = self.fixtures / "lib.sh"
        # Mark the real cleanup wait without changing its signal handling.
        library.write_text(library.read_text().replace(
            'wait_for_fixture_command "$command_pid" || true',
            ': >"$CLEANUP_WAIT_MARKER"\n        wait_for_fixture_command "$command_pid" || true',
        ))
        for stage, interruption in (
            ("running", signal.SIGINT), ("running", signal.SIGTERM),
            ("registering", signal.SIGINT), ("registering", signal.SIGTERM),
            ("cleanup", signal.SIGINT), ("cleanup", signal.SIGTERM),
        ):
            with self.subTest(stage=stage, signal=interruption):
                active.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
                waiting.unlink(missing_ok=True)
                self.calls.write_text("")
                process = subprocess.Popen(
                    ["bash", str(self.fixtures / "up.sh"), "slow"],
                    env={
                        **os.environ,
                        "TMPDIR": str(self.directory),
                        "CALLS": str(self.calls),
                        "ACTIVE_PID": str(active),
                        "BASH_ENV": str(bootstrap),
                        "RACE_STAGE": stage,
                        "RACE_SIGNAL": interruption.name.removeprefix("SIG"),
                        "RACE_MARKER": str(marker),
                        "CLEANUP_WAIT_MARKER": str(waiting),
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
                    if stage == "running":
                        os.kill(process.pid, interruption)
                    elif stage == "cleanup":
                        os.kill(process.pid, signal.SIGTERM)
                        deadline = time.monotonic() + 3
                        while True:
                            self.assertLess(time.monotonic(), deadline, "Cleanup wait never blocked")
                            if waiting.exists():
                                state = Path(f"/proc/{process.pid}/stat").read_text().split(") ", 1)[1].split()[0]
                                if state == "S":
                                    break
                            time.sleep(0.01)
                        os.kill(process.pid, interruption)
                    output, errors = process.communicate(timeout=8)
                    self.assertNotEqual(process.returncode, 0, errors)
                    self.assertNotIn("survived", output)
                    self.assertEqual(self.calls.read_text().splitlines(), ["up", "diagnostics", "down"])
                    if stage == "registering":
                        self.assertTrue(marker.exists(), "Registration boundary was not exercised")
                finally:
                    for group in (child_group, process.pid):
                        if group is not None:
                            try:
                                os.killpg(group, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                    process.communicate(timeout=5)

    def test_startup_cleanup_defers_later_cancellation(self):
        broker = self.fixtures / "brokers/slow"
        broker.mkdir()
        self.write_script(broker / "up.sh", "exit 0\n")
        self.write_script(broker / "down.sh", 'echo down >>"$CALLS"\n')
        self.write_script(
            broker / "diagnostics.sh",
            'echo collecting >"$COLLECTING"\nsleep 1\n',
        )
        proxy = self.fixtures / "proxy.sh"
        proxy.write_text(
            proxy.read_text() + "\n"
            "proxy_up() {\n"
            '    sleep 30 >/dev/null 2>&1 &\n'
            '    echo "$!" >"$PROXY_PID_FILE"\n'
            "    return 23\n"
            "}\n"
        )
        collecting = self.directory / "collecting"
        pid_file = self.directory / "ms-mqtt-network-proxy.pid"
        for interruption in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=interruption):
                collecting.unlink(missing_ok=True)
                pid_file.unlink(missing_ok=True)
                self.calls.write_text("")
                _, options = self.session_command()
                options["env"].update(CALLS=str(self.calls), COLLECTING=str(collecting))
                process = subprocess.Popen(
                    ["bash", str(self.fixtures / "up.sh"), "slow"], **options,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                proxy_fd = None
                try:
                    deadline = time.monotonic() + 3
                    while not collecting.exists():
                        self.assertLess(time.monotonic(), deadline, "Cleanup never started")
                        time.sleep(0.01)
                    proxy_fd = os.pidfd_open(int(pid_file.read_text()))
                    os.kill(process.pid, interruption)
                    output, errors = process.communicate(timeout=8)
                    self.assertTrue(select.select([proxy_fd], [], [], 0)[0], "Proxy survived cancellation during cleanup")
                    self.assertEqual(process.returncode, 23, output + errors)
                    self.assertIn("down", self.calls.read_text())
                finally:
                    if proxy_fd is not None:
                        try:
                            signal.pidfd_send_signal(proxy_fd, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        os.close(proxy_fd)
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=8)

    def test_proxy_registration_cannot_leave_an_untracked_process(self):
        broker = self.fixtures / "brokers/slow"
        broker.mkdir()
        for hook in ("up.sh", "down.sh", "diagnostics.sh"):
            self.write_script(broker / hook, "exit 0\n")
        (self.fixtures / "proxy.py").write_text(
            "import os\nfrom pathlib import Path\nimport time\n"
            "Path(os.environ['ACTIVE_PID']).write_text(str(os.getpid()))\n"
            "time.sleep(30)\n"
        )
        library = self.fixtures / "lib.sh"
        library.write_text(
            library.read_text() + "\n"
            "wait_for_port() { :; }\nwait_for_tls_port() { :; }\n"
        )
        bootstrap = self.directory / "proxy-race.sh"
        bootstrap.write_text(r'''
export RACE_OWNER_PID="${RACE_OWNER_PID:-$$}"
if [[ "$$" == "$RACE_OWNER_PID" ]]; then
    set -T
    trap '
        if [[ "${FUNCNAME[0]:-}" == proxy_up &&
              ( "$BASH_COMMAND" == "pid=\$!" || "$BASH_COMMAND" == *PROXY_PID_FILE* ) &&
              ! -e "$RACE_MARKER" ]]; then
            while [[ ! -s "$ACTIVE_PID" ]]; do sleep 0.01; done
            : >"$RACE_MARKER"
            if [[ "$FAIL_PID_WRITE" == 1 ]]; then
                mkdir "$PROXY_PID_FILE"
            else
                kill -s "$RACE_SIGNAL" "$$"
            fi
        fi
    ' DEBUG
fi
''')
        active = self.directory / "proxy-worker.pid"
        marker = self.directory / "proxy-race.marker"
        for interruption, fail_write in (
            (signal.SIGINT, False), (signal.SIGTERM, False), (signal.SIGTERM, True),
        ):
            with self.subTest(signal=interruption, fail_write=fail_write):
                active.unlink(missing_ok=True)
                marker.unlink(missing_ok=True)
                worker_fd = None
                try:
                    result = self.run_fixture(
                        "up.sh", "slow",
                        ACTIVE_PID=str(active), BASH_ENV=str(bootstrap),
                        RACE_MARKER=str(marker),
                        RACE_SIGNAL=interruption.name.removeprefix("SIG"),
                        FAIL_PID_WRITE="1" if fail_write else "0",
                    )
                    self.assertTrue(marker.exists(), "Proxy registration window was not exercised")
                    try:
                        worker_fd = os.pidfd_open(int(active.read_text()))
                    except ProcessLookupError:
                        pass
                    self.assertEqual(result.returncode, 1 if fail_write else 128 + interruption, result.stdout + result.stderr)
                    self.assertIsNone(worker_fd, "Proxy escaped failed PID registration")
                finally:
                    if worker_fd is None and active.exists():
                        try:
                            worker_fd = os.pidfd_open(int(active.read_text()))
                        except ProcessLookupError:
                            pass
                    if worker_fd is not None:
                        try:
                            signal.pidfd_send_signal(worker_fd, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        os.close(worker_fd)

    def test_proxy_rejects_invalid_explicit_identifiers(self):
        for pid in ("", "0", "-1", "invalid"):
            with self.subTest(pid=pid):
                result = subprocess.run(
                    [
                        "bash", "-c",
                        'source "$1"; kill() { echo unsafe-signal; return 1; }; proxy_down "$2"',
                        "_", str(self.fixtures / "proxy.sh"), pid,
                    ],
                    env={**os.environ, "TMPDIR": str(self.directory)},
                    capture_output=True, text=True, timeout=2,
                )
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("unsafe-signal", result.stdout)
                self.assertIn("positive process identifier", result.stderr)

    def test_proxy_recovers_malformed_metadata_but_preserves_unreadable_files(self):
        pid_file = self.directory / "ms-mqtt-network-proxy.pid"
        for value in ("", "0\n", "-1\n", "invalid\n"):
            with self.subTest(value=value):
                pid_file.write_text(value)
                result = subprocess.run(
                    [
                        "bash", "-c",
                        'set -e; source "$1"; kill() { echo unsafe-signal; return 1; }; '
                        'proxy_down; proxy_down; echo recovered',
                        "_", str(self.fixtures / "proxy.sh"),
                    ],
                    env={**os.environ, "TMPDIR": str(self.directory)},
                    capture_output=True, text=True, timeout=2,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("recovered", result.stdout)
                self.assertNotIn("unsafe-signal", result.stdout)
                self.assertIn("discarding invalid proxy PID file", result.stderr)
                self.assertFalse(pid_file.exists())
        pid_file.write_text("12345\n")
        result = subprocess.run(
            [
                "bash", "-c",
                'set -e; source "$1"; cat() { echo "injected read failure" >&2; return 23; }; '
                'kill() { echo unsafe-signal; return 1; }; proxy_down',
                "_", str(self.fixtures / "proxy.sh"),
            ],
            env={**os.environ, "TMPDIR": str(self.directory)},
            capture_output=True, text=True, timeout=2,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("injected read failure", result.stderr)
        self.assertNotIn("unsafe-signal", result.stdout)
        self.assertEqual(pid_file.read_text(), "12345\n")

    def test_session_cancellation_reaps_work_before_teardown(self):
        worker = 'trap "" INT TERM\necho $$ >"$ACTIVE_PID"\necho worker-ready\nexec sleep 30\n'
        active = self.directory / "step-worker.pid"
        for phase, mode, interruption in (
            ("startup", "test", signal.SIGINT), ("startup", "test", signal.SIGTERM),
            ("test", "test", signal.SIGINT), ("test", "test", signal.SIGTERM),
            ("coverage", "coverage", signal.SIGTERM),
        ):
            with self.subTest(phase=phase, signal=interruption):
                self.prepare_session()
                self.calls.write_text("")
                active.unlink(missing_ok=True)
                self.write_script(
                    self.fixtures / "down.sh",
                    'if kill -0 "$(<"$ACTIVE_PID")" 2>/dev/null; then echo survived; exit 97; fi\n'
                    'echo teardown >>"$CALLS"\n',
                )
                if phase == "startup":
                    self.write_script(self.fixtures / "up.sh", worker)
                else:
                    self.write_script(
                        self.commands / "cargo",
                        ('if [[ "$*" != *"--no-report"* ]]; then exit 0; fi\n' if mode == "coverage" else "")
                        + worker,
                    )
                command, options = self.session_command(mode)
                options["env"]["ACTIVE_PID"] = str(active)
                process = subprocess.Popen(
                    command, **options,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    start_new_session=True,
                )
                child_group = None
                try:
                    deadline = time.monotonic() + 3
                    while not active.exists() or not active.read_text().strip():
                        if process.poll() is not None:
                            output, errors = process.communicate(timeout=1)
                            self.fail(output + errors)
                        self.assertLess(time.monotonic(), deadline, "Step worker never started")
                        time.sleep(0.01)
                    child_pid = int(active.read_text())
                    child_group = os.getpgid(child_pid)
                    os.kill(process.pid, interruption)
                    output, errors = process.communicate(timeout=8)
                    self.assertEqual(process.returncode, 128 + interruption, output + errors)
                    self.assertNotIn("survived", output)
                    self.assertIn("teardown", self.calls.read_text().splitlines())
                    self.assertNotIn("diagnostics", self.calls.read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(child_pid, 0)
                finally:
                    for group in (child_group, process.pid):
                        if group is not None:
                            try:
                                os.killpg(group, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
                    process.communicate(timeout=5)

    def test_session_preserves_test_failure_and_logs(self):
        self.prepare_session()
        self.write_script(self.commands / "cargo", 'echo "intentional test failure"\nexit 23\n')
        command, options = self.session_command()
        result = subprocess.run(
            command, **options,
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assertIn("intentional test failure", (self.directory / "runner/fixture-logs/test.log").read_text())
        self.assertEqual(self.calls.read_text().splitlines(), [
            "startup:slow", "diagnostics:slow", "teardown:slow",
        ])
        self.assertIn("infrastructure_failed=false", (self.directory / "outputs").read_text())

    def test_make_targets_preserve_broker_features_and_coverage_commands(self):
        self.prepare_session()
        command, options = self.session_command()
        shutil.copy2(FIXTURES.parents[2] / "Makefile", options["cwd"] / "Makefile")
        for target in ("interop-test", "interop-coverage"):
            with self.subTest(target=target):
                self.calls.write_text("")
                result = subprocess.run(
                    ["make", target, "BROKER=slow", "FEATURES=feature_one,feature_two",
                     "INTEROP_START_TIMEOUT=2s", "INTEROP_TIMEOUT=5s",
                     f"INTEROP_LOG_DIR={self.directory / 'logs with spaces'}"],
                    **options, capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                calls = self.calls.read_text().splitlines()
                self.assertIn("startup:slow", calls)
                self.assertIn("teardown:slow", calls)
                if target == "interop-test":
                    self.assertIn(
                        "cargo:slow:test --features __interop,websockets feature_one,feature_two --test interop",
                        calls,
                    )
                else:
                    self.assertIn(
                        "cargo:slow:llvm-cov --no-report --features websockets,__integration,__interop --tests",
                        calls,
                    )
                    self.assertIn("cargo::llvm-cov report --html", calls)
                    self.assertIn("cargo::llvm-cov report --summary-only", calls)
                evidence = json.loads((self.directory / "logs with spaces/session.json").read_text())
                self.assertEqual(evidence["exit_code"], 0)
                self.assertEqual(evidence["broker"], "slow")

    def test_session_cleanup_failure_cannot_turn_into_success(self):
        self.prepare_session()
        self.write_script(self.fixtures / "down.sh", 'echo failed-cleanup\nexit 31\n')
        command, options = self.session_command()
        result = subprocess.run(command, **options, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 31, result.stdout + result.stderr)
        self.assertIn("fixture teardown failed", result.stderr)
        self.assertIn("infrastructure_failed=true", (self.directory / "outputs").read_text())

    def test_closed_console_output_does_not_skip_teardown(self):
        for test_status in (0, 23):
            with self.subTest(test_status=test_status):
                self.prepare_session()
                self.calls.write_text("")
                self.write_script(self.commands / "cargo", f"exit {test_status}\n")
                command, options = self.session_command()
                process = subprocess.Popen(command, **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                process.stdout.close()
                process.stdout = None
                _, errors = process.communicate(timeout=8)
                self.assertEqual(process.returncode, test_status or 1)
                self.assertIn("Interop console output failed", errors)
                self.assertIn("teardown:slow", self.calls.read_text())
                evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
                self.assertEqual(evidence["exit_code"], process.returncode)

    def test_session_owns_startup_failure_rollback_outside_the_startup_deadline(self):
        broker = self.fixtures / "brokers/slow"
        broker.mkdir()
        for hook, body in (
            ("up.sh", 'echo startup >>"$CALLS"\nexit 23\n'),
            ("diagnostics.sh", 'echo diagnostics >>"$CALLS"\nsleep 0.7\n'),
            ("down.sh", 'echo teardown >>"$CALLS"\n'),
        ):
            self.write_script(broker / hook, body)
        command, options = self.session_command(startup_timeout="0.5s")
        result = subprocess.run(command, **options, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 23, result.stdout + result.stderr)
        self.assertEqual(self.calls.read_text().splitlines(), ["startup", "diagnostics", "teardown"])

    def test_coverage_cleanup_does_not_consume_the_workload_deadline(self):
        self.prepare_session()
        self.write_script(self.fixtures / "down.sh", 'sleep 2.2\necho teardown >>"$CALLS"\n')
        command, options = self.session_command("coverage", timeout="2s")
        started = time.monotonic()
        result = subprocess.run(command, **options, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertGreater(time.monotonic() - started, 2.2)
        evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
        self.assertEqual(evidence["phases"][-2:], [
            {"phase": "coverage-report", "exit_code": 0},
            {"phase": "coverage-summary", "exit_code": 0},
        ])

    def test_publication_failure_cannot_leave_a_success_outcome(self):
        for test_status in (0, 23):
            with self.subTest(test_status=test_status):
                self.prepare_session()
                self.calls.write_text("")
                self.write_script(self.commands / "cargo", f"exit {test_status}\n")
                command, options = self.session_command()
                options["env"]["GITHUB_OUTPUT"] = str(self.directory)
                result = subprocess.run(command, **options, capture_output=True, text=True, timeout=8)
                self.assertEqual(result.returncode, test_status or 1, result.stdout + result.stderr)
                self.assertIn("Interop session evidence failed", result.stderr)
                self.assertIn("teardown:slow", self.calls.read_text())
                outcome = self.directory / "runner/fixture-logs/session.json"
                if test_status:
                    self.assertEqual(json.loads(outcome.read_text())["exit_code"], test_status)
                else:
                    self.assertFalse(outcome.exists())

    def test_phase_log_failure_preserves_the_workload_failure(self):
        log_dir = self.directory / "runner/fixture-logs"
        for test_status in (0, 23):
            with self.subTest(test_status=test_status):
                collision = log_dir / "test.log"
                if collision.is_dir():
                    collision.rmdir()
                self.prepare_session()
                self.calls.write_text("")
                self.write_script(self.fixtures / "up.sh", 'mkdir "$SESSION_LOG_DIR/test.log"\n')
                self.write_script(self.commands / "cargo", f"echo workload-output\nexit {test_status}\n")
                command, options = self.session_command()
                options["env"]["SESSION_LOG_DIR"] = str(log_dir)
                result = subprocess.run(command, **options, capture_output=True, text=True, timeout=8)
                self.assertEqual(result.returncode, test_status or 1, result.stdout + result.stderr)
                self.assertIn("workload-output", result.stdout)
                self.assertIn("teardown:slow", self.calls.read_text())
                evidence = json.loads((log_dir / "session.json").read_text())
                self.assertEqual(evidence["exit_code"], result.returncode)

    def test_closed_stderr_does_not_replace_the_workload_exit(self):
        for close_stdout in (False, True):
            with self.subTest(close_stdout=close_stdout):
                self.prepare_session()
                self.calls.write_text("")
                self.write_script(self.commands / "cargo", "exit 23\n")
                command, options = self.session_command()
                process = subprocess.Popen(command, **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                process.stderr.close()
                process.stderr = None
                if close_stdout:
                    process.stdout.close()
                    process.stdout = None
                process.communicate(timeout=8)
                self.assertEqual(process.returncode, 23)
                self.assertIn("teardown:slow", self.calls.read_text())
                evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
                self.assertEqual(evidence["exit_code"], 23)

    def test_make_coverage_uses_its_shared_budget_for_startup(self):
        self.prepare_session()
        self.write_script(self.fixtures / "up.sh", 'sleep 0.3\necho startup >>"$CALLS"\n')
        _, options = self.session_command()
        shutil.copy2(FIXTURES.parents[2] / "Makefile", options["cwd"] / "Makefile")
        result = subprocess.run(
            ["make", "interop-coverage", "BROKER=slow",
             "INTEROP_START_TIMEOUT=0.1s", "INTEROP_TIMEOUT=3s",
             f"INTEROP_LOG_DIR={self.directory / 'runner/fixture-logs'}"],
            **options, capture_output=True, text=True, timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
        self.assertEqual(evidence["exit_code"], 0)
        self.assertTrue(all(phase["exit_code"] == 0 for phase in evidence["phases"]))

    def test_emergency_cleanup_waits_and_rechecks_the_completed_session(self):
        self.prepare_session()
        ready = self.directory / "teardown-ready"
        release = self.directory / "release-teardown"
        self.write_script(self.commands / "cargo", "exit 23\n")
        self.write_script(
            self.fixtures / "down.sh",
            'echo teardown-start >>"$CALLS"\n: >"$TEARDOWN_READY"\n'
            'while [[ ! -f "$RELEASE_TEARDOWN" ]]; do sleep 0.01; done\n'
            'echo teardown-end >>"$CALLS"\n',
        )
        _, options = self.session_command()
        options["env"].update(TEARDOWN_READY=str(ready), RELEASE_TEARDOWN=str(release))
        shutil.copy2(FIXTURES.parents[2] / "Makefile", options["cwd"] / "Makefile")
        entry = subprocess.Popen(
            [sys.executable, "-B", str(self.fixtures / "run_command.py"),
             "--parent-pid", str(os.getpid()), "--kill-after", "150s", "--",
             "make", "interop-test", "BROKER=slow",
             f"INTEROP_LOG_DIR={self.directory / 'runner/fixture-logs'}"],
            **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        recovery = None
        try:
            deadline = time.monotonic() + 3
            while not ready.exists():
                self.assertLess(time.monotonic(), deadline, "Teardown never started")
                time.sleep(0.01)
            entry.kill()
            entry.wait(timeout=3)
            command, recovery_options = self.session_command("cleanup", timeout="0.2s")
            timed_out = subprocess.run(command, **recovery_options, capture_output=True, text=True, timeout=5)
            self.assertEqual(timed_out.returncode, 124, timed_out.stdout + timed_out.stderr)
            self.assertEqual(self.calls.read_text().splitlines().count("teardown-start"), 1)
            self.assertFalse((self.directory / "runner/fixture-logs/session.json").exists())
            self.assertFalse((self.directory / "outputs").exists())

            command, recovery_options = self.session_command("cleanup", timeout="8s")
            recovery = subprocess.Popen(
                command, **recovery_options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            self.assertTrue(select.select([recovery.stdout], [], [], 3)[0], "Recovery did not wait for ownership")
            self.assertIn("waiting for active session", recovery.stdout.readline())
            release.touch()
            output, errors = recovery.communicate(timeout=10)
            self.assertEqual(recovery.returncode, 0, output + errors)
            entry.communicate(timeout=8)
            self.assertEqual(self.calls.read_text().splitlines().count("teardown-start"), 1)
            self.assertEqual(self.calls.read_text().splitlines().count("teardown-end"), 1)
            evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
            self.assertEqual(evidence["exit_code"], 23)
            self.assertIn("logs_ready=true", (self.directory / "outputs").read_text())
            self.assertFalse((self.directory / "runner/fixture-logs/emergency-teardown.log").exists())
        finally:
            release.touch()
            for process in (recovery, entry):
                if process is not None:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=10)

    def test_emergency_cleanup_waits_for_phase_reaping_after_coordinator_death(self):
        first = self.directory / "first-teardown"
        active = self.directory / "teardown.pid"
        for interruption in (None, signal.SIGINT):
            with self.subTest(signal=interruption):
                self.prepare_session()
                first.unlink(missing_ok=True)
                active.unlink(missing_ok=True)
                self.calls.write_text("")
                self.write_script(self.commands / "cargo", "exit 23\n")
                self.write_script(
                    self.fixtures / "down.sh",
                    'if [[ -f "$FIRST_TEARDOWN" ]]; then\n'
                    '    if kill -0 "$(<"$ACTIVE_PID")" 2>/dev/null; then echo overlap; exit 97; fi\n'
                    '    echo recovered >>"$CALLS"\n'
                    '    exit 0\n'
                    'fi\n'
                    ': >"$FIRST_TEARDOWN"\ntrap "" TERM\necho $$ >"$ACTIVE_PID"\nexec sleep 30\n',
                )
                command, options = self.session_command()
                options["env"].update(FIRST_TEARDOWN=str(first), ACTIVE_PID=str(active))
                coordinator = subprocess.Popen(
                    command, **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                recovery = None
                try:
                    deadline = time.monotonic() + 3
                    while not active.exists() or not active.read_text().strip():
                        self.assertLess(time.monotonic(), deadline, "Teardown worker never started")
                        time.sleep(0.01)
                    worker = int(active.read_text())
                    coordinator.kill()
                    coordinator.wait(timeout=3)
                    command, recovery_options = self.session_command("cleanup", timeout="10s")
                    recovery_options["env"].update(FIRST_TEARDOWN=str(first), ACTIVE_PID=str(active))
                    recovery = subprocess.Popen(
                        command, **recovery_options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    )
                    self.assertTrue(select.select([recovery.stdout], [], [], 3)[0], "Recovery did not wait for reaping")
                    self.assertIn("waiting for active session", recovery.stdout.readline())
                    if interruption is not None:
                        os.kill(recovery.pid, interruption)
                    output, errors = recovery.communicate(timeout=12)
                    expected = 0 if interruption is None else 128 + interruption
                    self.assertEqual(recovery.returncode, expected, output + errors)
                    self.assertNotIn("overlap", output)
                    coordinator.communicate(timeout=8)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(worker, 0)
                    self.assertEqual(self.calls.read_text().splitlines().count("recovered"), 1)
                    evidence = json.loads((self.directory / "runner/fixture-logs/emergency-cleanup.json").read_text())
                    self.assertEqual(evidence["exit_code"], expected)
                    self.assertFalse((self.directory / "runner/fixture-logs/session.json").exists())
                finally:
                    for process in (recovery, coordinator):
                        if process is not None:
                            if process.poll() is None:
                                process.kill()
                            process.communicate(timeout=10)

    def test_entry_supervisor_death_cancels_make_owned_work(self):
        self.prepare_session()
        active = self.directory / "work.pid"
        make_pid = self.directory / "make.pid"
        real_make = shutil.which("make")
        if real_make is None:
            self.fail("Make is required for the session ownership regression")
        self.write_script(
            self.commands / "make",
            'echo $$ >"$MAKE_PID_FILE"\nexec "$REAL_MAKE" "$@"\n',
        )
        self.write_script(self.commands / "cargo", 'echo $$ >"$ACTIVE_PID"\nexec sleep 30\n')
        _, options = self.session_command()
        options["env"].update(ACTIVE_PID=str(active), MAKE_PID_FILE=str(make_pid), REAL_MAKE=real_make)
        shutil.copy2(FIXTURES.parents[2] / "Makefile", options["cwd"] / "Makefile")
        entry = subprocess.Popen(
            ["bash", "-c", 'exec "$@" INTEROP_OWNER_PID="$$"', "_",
             sys.executable, "-B", str(self.fixtures / "run_command.py"),
             "--parent-pid", str(os.getpid()), "--kill-after", "150s", "--",
             "make", "interop-test", "BROKER=slow",
             f"INTEROP_LOG_DIR={self.directory / 'runner/fixture-logs'}"],
            **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        make_owner = None
        try:
            deadline = time.monotonic() + 3
            while not active.exists() or not active.read_text().strip():
                self.assertLess(time.monotonic(), deadline, "Workload never started")
                time.sleep(0.01)
            make_owner = os.pidfd_open(int(make_pid.read_text()))
            worker = int(active.read_text())
            entry.kill()
            entry.wait(timeout=3)
            outcome = self.directory / "runner/fixture-logs/session.json"
            deadline = time.monotonic() + 3
            while not outcome.exists():
                self.assertLess(time.monotonic(), deadline, "Session ignored entry-supervisor death")
                time.sleep(0.01)
            evidence = json.loads(outcome.read_text())
            self.assertEqual(evidence["exit_code"], 143)
            self.assertIn("teardown:slow", self.calls.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(worker, 0)
        finally:
            if make_owner is not None:
                try:
                    signal.pidfd_send_signal(make_owner, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                os.close(make_owner)
            if entry.poll() is None:
                entry.kill()
            entry.communicate(timeout=8)

    def test_phase_supervisor_death_reaps_work_without_killing_live_fixtures(self):
        self.prepare_session()
        active = self.directory / "work.pid"
        supervisor_pid = self.directory / "phase.pid"
        fixture_pid = self.directory / "fixture.pid"
        self.write_script(
            self.fixtures / "up.sh",
            'sleep 30 >/dev/null 2>&1 &\necho "$!" >"$FIXTURE_PID"\n',
        )
        cargo = self.commands / "cargo"
        cargo.write_text(
            f"#!{sys.executable}\n"
            "import os,signal,time\nfrom pathlib import Path\n"
            "shell = os.getppid()\n"
            "supervisor = Path(f'/proc/{shell}/stat').read_text().split(') ', 1)[1].split()[1]\n"
            "Path(os.environ['PHASE_PID']).write_text(supervisor)\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "Path(os.environ['ACTIVE_PID']).write_text(str(os.getpid()))\n"
            "time.sleep(30)\n"
        )
        cargo.chmod(0o755)
        for script, phase in (("diagnostics.sh", "diagnostics"), ("down.sh", "teardown")):
            self.write_script(
                self.fixtures / script,
                'if kill -0 "$(<"$ACTIVE_PID")" 2>/dev/null; then echo overlap; exit 97; fi\n'
                'kill -0 "$(<"$FIXTURE_PID")" || exit 98\n'
                + ('kill -TERM "$(<"$FIXTURE_PID")"\n' if phase == "teardown" else "")
                + f'echo {phase} >>"$CALLS"\n',
            )
        command, options = self.session_command()
        options["env"].update(
            ACTIVE_PID=str(active), PHASE_PID=str(supervisor_pid), FIXTURE_PID=str(fixture_pid),
        )
        coordinator = subprocess.Popen(
            command, **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        owners = []
        try:
            deadline = time.monotonic() + 3
            while not active.exists() or not active.read_text().strip():
                self.assertLess(time.monotonic(), deadline, "Workload never started")
                time.sleep(0.01)
            phase_pid = int(supervisor_pid.read_text())
            self.assertNotEqual(phase_pid, coordinator.pid)
            self.assertIn(b"run_command.py", Path(f"/proc/{phase_pid}/cmdline").read_bytes())
            for path in (active, fixture_pid, supervisor_pid):
                owners.append(os.pidfd_open(int(path.read_text())))
            signal.pidfd_send_signal(owners[-1], signal.SIGKILL)
            output, errors = coordinator.communicate(timeout=10)
            self.assertEqual(coordinator.returncode, 137, output + errors)
            self.assertNotIn("overlap", output)
            self.assertEqual(self.calls.read_text().splitlines(), ["diagnostics", "teardown"])
            for path in (active, fixture_pid):
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(path.read_text()), 0)
            self.assertIn("infrastructure_failed=true", (self.directory / "outputs").read_text())
        finally:
            for owner in owners:
                try:
                    signal.pidfd_send_signal(owner, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                os.close(owner)
            if coordinator.poll() is None:
                coordinator.kill()
            coordinator.communicate(timeout=10)

    def test_emergency_teardown_preserves_cancellation_after_finishing(self):
        self.prepare_session()
        ready = self.directory / "cleanup-started"
        self.write_script(
            self.fixtures / "down.sh",
            ': >"$CLEANUP_READY"\nsleep 0.2\necho cleanup-finished >>"$CALLS"\n',
        )
        for interruption in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=interruption):
                ready.unlink(missing_ok=True)
                self.calls.write_text("")
                command, options = self.session_command("cleanup", timeout="3s")
                options["env"]["CLEANUP_READY"] = str(ready)
                process = subprocess.Popen(command, **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 3
                    while not ready.exists():
                        self.assertLess(time.monotonic(), deadline, "Emergency teardown never started")
                        time.sleep(0.01)
                    os.kill(process.pid, interruption)
                    output, errors = process.communicate(timeout=8)
                    self.assertEqual(process.returncode, 128 + interruption, output + errors)
                    self.assertEqual(self.calls.read_text().splitlines(), ["cleanup-finished"])
                    evidence = json.loads((self.directory / "runner/fixture-logs/emergency-cleanup.json").read_text())
                    self.assertEqual(evidence["exit_code"], process.returncode)
                    self.assertEqual(evidence["phases"], [{"phase": "emergency-teardown", "exit_code": 0}])
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=8)

    def test_make_cancellation_finishes_session_cleanup(self):
        self.prepare_session()
        active = self.directory / "active.pid"
        self.write_script(self.commands / "cargo", 'echo $$ >"$ACTIVE_PID"\nexec sleep 30\n')
        _, options = self.session_command()
        options["env"]["ACTIVE_PID"] = str(active)
        shutil.copy2(FIXTURES.parents[2] / "Makefile", options["cwd"] / "Makefile")
        for interruption in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(signal=interruption):
                active.unlink(missing_ok=True)
                self.calls.write_text("")
                process = subprocess.Popen(
                    ["make", "interop-test", "BROKER=slow",
                     f"INTEROP_LOG_DIR={self.directory / 'runner/fixture-logs'}"],
                    **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 3
                    while not active.exists():
                        self.assertLess(time.monotonic(), deadline, "Worker never started")
                        time.sleep(0.01)
                    if interruption == signal.SIGINT:
                        os.killpg(process.pid, interruption)
                    else:
                        os.kill(process.pid, interruption)
                    output, errors = process.communicate(timeout=10)
                    self.assertNotEqual(process.returncode, 0, output + errors)
                    self.assertIn("teardown:slow", self.calls.read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int(active.read_text()), 0)
                    evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
                    self.assertIn(evidence["exit_code"], (130, 143))
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=8)

    def test_supervised_make_relays_pid_directed_cancellation_promptly(self):
        self.prepare_session()
        active = self.directory / "active.pid"
        self.write_script(self.commands / "cargo", 'echo $$ >"$ACTIVE_PID"\nexec sleep 30\n')
        _, options = self.session_command()
        options["env"]["ACTIVE_PID"] = str(active)
        shutil.copy2(FIXTURES.parents[2] / "Makefile", options["cwd"] / "Makefile")
        for target in ("interop-test", "interop-coverage"):
            with self.subTest(target=target):
                active.unlink(missing_ok=True)
                self.calls.write_text("")
                if target == "interop-coverage":
                    self.write_script(
                        self.commands / "cargo",
                        'if [[ "$*" != *"--no-report"* ]]; then exit 0; fi\n'
                        'echo $$ >"$ACTIVE_PID"\nexec sleep 30\n',
                    )
                process = subprocess.Popen(
                    [sys.executable, "-B", str(self.fixtures / "run_command.py"),
                     "--parent-pid", str(os.getpid()), "--kill-after", "150s", "--",
                     "make", target, "BROKER=slow",
                     f"INTEROP_LOG_DIR={self.directory / 'runner/fixture-logs'}"],
                    **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    start_new_session=True,
                )
                try:
                    deadline = time.monotonic() + 3
                    while not active.exists():
                        self.assertLess(time.monotonic(), deadline, "Worker never started")
                        time.sleep(0.01)
                    interrupted = time.monotonic()
                    os.kill(process.pid, signal.SIGINT)
                    output, errors = process.communicate(timeout=8)
                    self.assertEqual(process.returncode, 130, output + errors)
                    self.assertLess(time.monotonic() - interrupted, 4)
                    self.assertIn("teardown:slow", self.calls.read_text())
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int(active.read_text()), 0)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=8)

    def test_cancellation_stops_optional_diagnostics_before_protected_teardown(self):
        self.prepare_session()
        active = self.directory / "diagnostic.pid"
        self.write_script(self.commands / "cargo", "exit 23\n")
        self.write_script(self.fixtures / "diagnostics.sh", 'echo $$ >"$ACTIVE_PID"\nexec sleep 30\n')
        self.write_script(
            self.fixtures / "down.sh",
            'if kill -0 "$(<"$ACTIVE_PID")" 2>/dev/null; then echo survived; exit 97; fi\n'
            'sleep 0.2\necho teardown >>"$CALLS"\n',
        )
        _, options = self.session_command()
        options["env"]["ACTIVE_PID"] = str(active)
        shutil.copy2(FIXTURES.parents[2] / "Makefile", options["cwd"] / "Makefile")
        process = subprocess.Popen(
            [sys.executable, "-B", str(self.fixtures / "run_command.py"),
             "--parent-pid", str(os.getpid()), "--kill-after", "3s", "--",
             "make", "interop-test", "BROKER=slow",
             f"INTEROP_LOG_DIR={self.directory / 'runner/fixture-logs'}"],
            **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True,
        )
        try:
            deadline = time.monotonic() + 3
            while not active.exists():
                self.assertLess(time.monotonic(), deadline, "Diagnostics never started")
                time.sleep(0.01)
            os.kill(process.pid, signal.SIGINT)
            output, errors = process.communicate(timeout=8)
            self.assertEqual(process.returncode, 130, output + errors)
            self.assertNotIn("survived", output)
            self.assertIn("teardown", self.calls.read_text().splitlines())
            evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
            self.assertEqual(evidence["exit_code"], 23)
            self.assertEqual(evidence["phases"][-2:], [
                {"phase": "diagnostics", "exit_code": 143},
                {"phase": "teardown", "exit_code": 0},
            ])
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=8)

    def test_session_deadlines_stop_work_before_diagnostics_and_cleanup(self):
        for mode, phase in (("test", "test"), ("test", "startup"), ("coverage", "prepare")):
            with self.subTest(mode=mode, phase=phase):
                self.prepare_session()
                self.calls.write_text("")
                target = self.fixtures / "up.sh" if phase == "startup" else self.commands / "cargo"
                self.write_script(target, "exec sleep 30\n")
                command, options = self.session_command(mode, timeout="0.1s", startup_timeout="0.1s")
                started = time.monotonic()
                result = subprocess.run(command, **options, capture_output=True, text=True, timeout=8)
                self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
                self.assertLess(time.monotonic() - started, 4)
                if phase != "prepare":
                    self.assertEqual(
                        self.calls.read_text().splitlines()[-2:], ["diagnostics:slow", "teardown:slow"],
                    )
                else:
                    self.assertEqual(self.calls.read_text(), "")

    def test_session_coverage_deadline_is_shared_across_startup_and_tests(self):
        self.prepare_session()
        self.write_script(self.fixtures / "up.sh", "sleep 0.3\n")
        self.write_script(
            self.commands / "cargo",
            'if [[ "$*" == *"--no-report"* ]]; then echo coverage >>"$CALLS"; sleep 1; fi\n',
        )
        command, options = self.session_command("coverage", timeout="0.6s")
        result = subprocess.run(command, **options, capture_output=True, text=True, timeout=8)
        self.assertEqual(result.returncode, 124, result.stdout + result.stderr)
        evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
        self.assertEqual(evidence["phases"][-3:], [
            {"phase": "coverage", "exit_code": 124},
            {"phase": "diagnostics", "exit_code": 0},
            {"phase": "teardown", "exit_code": 0},
        ])

    def test_session_defers_repeated_cancellation_until_cleanup_finishes(self):
        self.prepare_session()
        collecting = self.directory / "collecting"
        self.write_script(
            self.fixtures / "down.sh",
            'echo started >"$COLLECTING"\nsleep 1\necho finished >>"$COLLECTING"\n',
        )
        for test_status in (0, 23):
            with self.subTest(test_status=test_status):
                collecting.unlink(missing_ok=True)
                self.write_script(self.commands / "cargo", f"exit {test_status}\n")
                command, options = self.session_command()
                options["env"]["COLLECTING"] = str(collecting)
                process = subprocess.Popen(command, **options, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    deadline = time.monotonic() + 3
                    while not collecting.exists():
                        self.assertLess(time.monotonic(), deadline, "Cleanup never started")
                        time.sleep(0.01)
                    os.kill(process.pid, signal.SIGINT)
                    os.kill(process.pid, signal.SIGTERM)
                    output, errors = process.communicate(timeout=8)
                    self.assertIn(
                        process.returncode, {test_status} if test_status else {130, 143}, output + errors,
                    )
                    self.assertEqual(collecting.read_text().splitlines(), ["started", "finished"])
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.communicate(timeout=8)

    def test_session_cleans_up_when_its_caller_disappears(self):
        self.prepare_session()
        active = self.directory / "active.pid"
        self.write_script(self.commands / "cargo", 'echo $$ >"$ACTIVE_PID"\nexec sleep 30\n')
        command, options = self.session_command()
        options["env"]["ACTIVE_PID"] = str(active)
        parent = (
            "import os,subprocess,sys,time\nfrom pathlib import Path\n"
            "command = sys.argv[1:]\n"
            "command[command.index('--parent-pid') + 1] = str(os.getpid())\n"
            "subprocess.Popen(command)\n"
            "deadline = time.monotonic() + 3\n"
            "while not Path(os.environ['ACTIVE_PID']).exists():\n"
            "    assert time.monotonic() < deadline, 'Worker never started'\n"
            "    time.sleep(0.01)\n"
        )
        result = subprocess.run(
            [sys.executable, "-B", "-c", parent, *command], **options,
            capture_output=True, text=True, timeout=8,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("teardown:slow", self.calls.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(int(active.read_text()), 0)
        evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
        self.assertEqual(evidence["exit_code"], 143)

    def test_session_does_not_start_after_its_original_caller_exits(self):
        self.prepare_session()
        command, options = self.session_command()
        ready = self.directory / "ready"
        release = self.directory / "release"
        gate = (
            "import os,sys,time\nfrom pathlib import Path\n"
            "Path(os.environ['READY']).touch()\n"
            "while not Path(os.environ['RELEASE']).exists(): time.sleep(0.01)\n"
            "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
        )
        options["env"].update(READY=str(ready), RELEASE=str(release), GATE=gate)
        launcher = (
            "import os,subprocess,sys,time\nfrom pathlib import Path\n"
            "command = sys.argv[1:]\n"
            "command[command.index('--parent-pid') + 1] = str(os.getpid())\n"
            "subprocess.Popen([sys.executable, '-B', '-c', os.environ['GATE'], *command[1:]])\n"
            "deadline = time.monotonic() + 3\n"
            "while not Path(os.environ['READY']).exists():\n"
            "    assert time.monotonic() < deadline, 'Session gate never started'\n"
            "    time.sleep(0.01)\n"
        )
        process = subprocess.Popen(
            [sys.executable, "-B", "-c", launcher, *command], **options,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(process.wait(timeout=5), 0)
            release.touch()
            output, errors = process.communicate(timeout=8)
            self.assertIn("caller exited before startup", errors, output + errors)
            self.assertEqual(self.calls.read_text(), "")
            evidence = json.loads((self.directory / "runner/fixture-logs/session.json").read_text())
            self.assertEqual(evidence["exit_code"], 143)
        finally:
            release.touch()
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=8)

    def test_session_rejects_unknown_brokers_before_starting_anything(self):
        self.prepare_session()
        for broker in ("missing", "../slow", "."):
            with self.subTest(broker=broker):
                command, options = self.session_command(broker=broker)
                result = subprocess.run(command, **options, capture_output=True, text=True, timeout=8)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Unknown MQTT server fixture", result.stderr)
                self.assertEqual(self.calls.read_text(), "")

    def test_coverage_failure_collects_before_teardown_and_retains_logs(self):
        self.prepare_session()
        self.write_script(self.fixtures / "up.sh", 'echo startup >>"$CALLS"\n')
        self.write_script(self.fixtures / "down.sh", 'echo teardown >>"$CALLS"\n')
        self.write_script(
            self.fixtures / "diagnostics.sh",
            'echo diagnostic >>"$CALLS"\necho diagnostic-evidence\nexit "$DIAGNOSTIC_STATUS"\n',
        )
        self.write_script(
            self.commands / "cargo",
            'if [[ "$*" == *"--no-report"* ]]; then\n'
            '    echo test >>"$CALLS"\necho coverage-output\nexit "$TEST_STATUS"\n'
            "fi\n",
        )
        command, options = self.session_command("coverage")
        log = self.directory / "runner/fixture-logs/coverage.log"
        for status, diagnostic_status in ((23, 0), (23, 41), (0, 0)):
            with self.subTest(test_status=status, diagnostic_status=diagnostic_status):
                self.calls.write_text("")
                log.unlink(missing_ok=True)
                options["env"].update(
                    CALLS=str(self.calls), TEST_STATUS=str(status),
                    DIAGNOSTIC_STATUS=str(diagnostic_status),
                )
                result = subprocess.run(
                    command, **options, capture_output=True, text=True, timeout=5,
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                expected = ["startup", "test", "diagnostic", "teardown"] if status else ["startup", "test", "teardown"]
                self.assertEqual(self.calls.read_text().splitlines(), expected)
                self.assertIn("coverage-output", log.read_text())
                outputs = dict(line.split("=", 1) for line in (self.directory / "outputs").read_text().splitlines())
                self.assertEqual(outputs["infrastructure_failed"], str(bool(diagnostic_status)).lower())
                if status:
                    self.assertIn(
                        "diagnostic-evidence",
                        (self.directory / "runner/fixture-logs/diagnostics.log").read_text(),
                    )

    def test_session_startup_hands_off_the_proxy_until_teardown(self):
        pid_file = self.directory / "ms-mqtt-network-proxy.pid"
        active = self.directory / "active.pid"
        broker = self.fixtures / "brokers/slow"
        broker.mkdir()
        self.write_script(
            broker / "up.sh",
            'sleep 30 >>"$RUNNER_TEMP/persistent.log" 2>&1 &\n'
            'echo "$!" >"$TMPDIR/ms-mqtt-network-proxy.pid"\n'
            'echo "$!" >"$ACTIVE_PID"\n'
            'echo fixtures-ready\nexit "$STARTUP_STATUS"\n',
        )
        self.write_script(broker / "down.sh", "exit 0\n")
        self.write_script(broker / "diagnostics.sh", "exit 0\n")
        proxy = self.fixtures / "proxy.sh"
        proxy.write_text(proxy.read_text() + "\nproxy_up() { :; }\n")
        self.write_script(
            self.commands / "cargo",
            'kill -0 "$(<"$TMPDIR/ms-mqtt-network-proxy.pid")"\necho proxy-live\n',
        )
        for status in (0, 23):
            with self.subTest(status=status):
                proxy_pid = None
                try:
                    command, options = self.session_command()
                    options["env"]["STARTUP_STATUS"] = str(status)
                    options["env"]["ACTIVE_PID"] = str(active)
                    started = subprocess.run(command, **options, capture_output=True, text=True, timeout=5)
                    self.assertEqual(started.returncode, status, started.stdout + started.stderr)
                    proxy_pid = int(active.read_text())
                    if not status:
                        self.assertIn("proxy-live", started.stdout)
                    with self.assertRaises(ProcessLookupError):
                        os.kill(proxy_pid, 0)
                    self.assertFalse(pid_file.exists())
                finally:
                    if proxy_pid is not None:
                        try:
                            os.kill(proxy_pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass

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
        self.assertEqual(len(calls), 8, result.stdout + result.stderr)
        self.assertIn("logs aio-broker-operator-0", calls[-1])

    def test_cluster_dns_is_ready_before_installing_controllers(self):
        self.prepare_broker_startup()
        self.write_script(
            self.commands / "kubectl",
            'printf "kubectl:%s\\n" "$*" >>"$CALLS"\n'
            'if [[ "$*" == *"deployment/coredns"* ]]; then\n'
            '    if [[ "$DNS_READY" == 1 ]]; then : >"$DNS_READY_FILE"; else exit 1; fi\n'
            "fi\n"
            "echo test-token\n",
        )
        self.write_script(
            self.commands / "helm",
            'printf "helm:%s\\n" "$*" >>"$CALLS"\n'
            'if [[ ! -f "$DNS_READY_FILE" ]]; then\n'
            '    echo "controller installation started before cluster DNS" >&2\n'
            "    exit 97\n"
            "fi\n",
        )
        ready = self.directory / "dns-ready"
        for available, status in (("1", 0), ("0", 124)):
            with self.subTest(dns_available=available):
                self.calls.write_text("")
                ready.unlink(missing_ok=True)
                if available == "0":
                    self.scale_runner(duration=1, only=(120,))
                result = self.run_fixture(
                    "brokers/aio-mq/up.sh", "aio-mq",
                    DNS_READY=available, DNS_READY_FILE=str(ready),
                )
                self.assertEqual(result.returncode, status, result.stdout + result.stderr)
                calls = self.calls.read_text()
                if available == "1":
                    self.assertIn("helm:pull", calls)
                else:
                    self.assertNotIn("helm:", calls)
                    self.assertNotIn("Broker is ready.", result.stdout)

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
