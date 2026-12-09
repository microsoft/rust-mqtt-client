#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

from run_command import children, enable_subreaper, reap_children, report_error, seconds, terminate_children


FIXTURES = Path(__file__).resolve().parent
ROOT = FIXTURES.parents[2]


class InteropSession:
    def __init__(self, arguments):
        self.args = arguments
        self.interrupted = 0
        self.fixtures_started = False
        self.output_error = None
        self.supervision_failed = False
        self.phases = []
        self.lock_file = None
        self.owner = None
        self.entry_owner = None
        if os.getppid() == arguments.parent_pid:
            try:
                self.owner = os.pidfd_open(arguments.parent_pid)
                if arguments.owner_pid != arguments.parent_pid:
                    self.entry_owner = os.pidfd_open(arguments.owner_pid)
            except ProcessLookupError:
                self.interrupted = 143
        if self.owner is None or self.interrupted:
            self.interrupted = 143
            report_error("error: Interop caller exited before startup")
        self.deadline = (
            time.monotonic() + arguments.timeout if arguments.mode == "coverage" else None
        )
        self.recovery_deadline = (
            time.monotonic() + arguments.timeout if arguments.mode == "cleanup" else None
        )

    def start_supervision(self):
        enable_subreaper()
        signal.signal(signal.SIGINT, self.interrupt)
        signal.signal(signal.SIGTERM, self.interrupt)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)

    def acquire_lock(self, wait, *, interruptible=True):
        import fcntl

        # Keep this inode: replacing it would let cleanup owners acquire different locks.
        lock_file = (self.args.log_dir / "session.lock").open("a")
        deadline = time.monotonic() + wait
        announced = False
        try:
            while True:
                try:
                    fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.lock_file = lock_file
                    return
                except BlockingIOError:
                    if interruptible and self.cancellation():
                        raise InterruptedError("Interop session cancelled while waiting for cleanup ownership")
                    if not wait:
                        raise BlockingIOError("Another Interop session owns this log directory")
                    if time.monotonic() >= deadline:
                        raise TimeoutError("Timed out waiting for the active Interop session to finish")
                    if not announced:
                        self.announce("[interop:cleanup] waiting for active session")
                        announced = True
                    time.sleep(0.01)
        except OSError:
            lock_file.close()
            raise

    def recover(self):
        outcome_path = self.args.log_dir / "session.json"
        if outcome_path.is_file():
            outcome = json.loads(outcome_path.read_text())
            if (
                not isinstance(outcome, dict) or outcome.get("broker") != self.args.broker
                or outcome.get("mode") not in {"test", "coverage"}
                or type(outcome.get("exit_code")) is not int
                or not isinstance(outcome.get("phases"), list)
            ):
                raise ValueError("Completed Interop outcome does not match this session")
            self.announce("[interop:cleanup] session completed; emergency teardown not needed")
            return self.cancellation(), False
        try:
            status = self.phase(
                "emergency-teardown", min(110, max(0, self.recovery_deadline - time.monotonic())),
                [str(FIXTURES / "down.sh"), self.args.broker], cleanup=True, interruptible=False,
            )
        finally:
            terminate_children(None, 5)
        return self.cancellation() or status, True

    def cancellation(self):
        owners = [owner for owner in (self.owner, self.entry_owner) if owner is not None]
        if not self.interrupted and (
            self.owner is None or os.getppid() != self.args.parent_pid
            or select.select(owners, [], [], 0)[0]
        ):
            self.interrupted = 143
        return self.interrupted

    def interrupt(self, signum, _frame):
        if not self.interrupted:
            self.interrupted = 128 + signum

    def remaining(self, duration):
        if self.deadline is not None:
            return min(duration, max(0, self.deadline - time.monotonic()))
        return duration

    def announce(self, message):
        if self.output_error is None:
            try:
                print(message, flush=True)
            except OSError as error:
                self.output_error = str(error)
                with open(os.devnull, "w") as sink:
                    os.dup2(sink.fileno(), sys.stdout.fileno())

    def phase(self, name, duration, command, *, handoff=False, cleanup=False, interruptible=True):
        if self.lock_file is None:
            raise ValueError("Interop cleanup ownership must be acquired before starting work")
        if not cleanup:
            duration = self.remaining(duration)
        status = self.cancellation() if interruptible else 0
        self.announce(f"\n[interop:{name}] starting")
        if not status and duration <= 0:
            report_error(f"error: Interop deadline expired before {name}")
            status = 124
        if not status:
            supervisor = [
                sys.executable, "-B", str(FIXTURES / "run_command.py"),
                "--parent-pid", str(os.getpid()), "--timeout", f"{duration}s",
                "--kill-after", "5s",
                *(["--handoff-on-success"] if handoff else []), "--",
                "bash", "-e", "-o", "pipefail", "-c",
                'set +e\n'
                '"${@:2}" 2>&1 | tee --output-error=warn-nopipe -- "$1"\n'
                'statuses=("${PIPESTATUS[@]}")\n'
                'if [[ ${statuses[0]} -ne 0 ]]; then exit "${statuses[0]}"; fi\n'
                'exit "${statuses[1]}"',
                "_", str(self.args.log_dir / f"{name}.log"),
                *command,
            ]
            with ExitStack() as retained_fds:
                reap_children(None)
                retained = {}
                for pid in children():
                    owner = os.pidfd_open(pid)
                    retained_fds.callback(os.close, owner)
                    retained[pid] = owner
                process = None
                handed_off = False
                try:
                    try:
                        # The phase supervisor retains ownership while reaping after a coordinator crash.
                        process = subprocess.Popen(
                            supervisor, cwd=ROOT, start_new_session=True, pass_fds=(self.lock_file.fileno(),),
                        )
                    except OSError as error:
                        report_error(f"error: cannot start Interop {name}: {error}")
                        self.supervision_failed = True
                        status = 1
                    else:
                        if name == "startup":
                            self.fixtures_started = True
                        signalled = False
                        while True:
                            reap_children(process)
                            result = process.poll()
                            if result is not None:
                                self.supervision_failed |= result < 0
                                status = result if result >= 0 else 128 - result
                                break
                            if interruptible and self.cancellation() and not signalled:
                                process.terminate()
                                signalled = True
                            time.sleep(0.01)
                    if interruptible:
                        status = self.cancellation() or status
                    handed_off = handoff and status == 0
                finally:
                    if not handed_off:
                        reap_children(process)
                        if any(pid not in retained for pid in children()):
                            self.supervision_failed = True
                            status = status or 1
                        terminate_children(process, 5, retained=retained)
        self.phases.append({"phase": name, "exit_code": status})
        self.announce(f"[interop:{name}] finished (exit {status})")
        return status

    def run(self):
        status = 1
        cleanup_status = 0
        try:
            if self.args.mode == "coverage":
                status = self.phase("prepare", self.args.timeout, ["cargo", "llvm-cov", "clean", "--workspace"])
                if status:
                    return status
            status = self.phase(
                "startup", self.args.startup_timeout,
                [str(FIXTURES / "up.sh"), "--no-rollback", self.args.broker],
                handoff=True,
            )
            if not status:
                features = (
                    "websockets,__integration,__interop"
                    if self.args.mode == "coverage"
                    else "__interop,websockets" + (f" {self.args.features}" if self.args.features else "")
                )
                command = (
                    ["cargo", "llvm-cov", "--no-report", "--features", features, "--tests"]
                    if self.args.mode == "coverage"
                    else ["cargo", "test", "--features", features, "--test", "interop"]
                )
                status = self.phase(self.args.mode, self.args.timeout, [
                    "env", f"MQTT_SERVER={self.args.broker}", *command,
                ])
        finally:
            cleanup_started = time.monotonic()
            try:
                if self.fixtures_started:
                    try:
                        if status and not self.cancellation():
                            diagnostic_status = self.phase(
                                "diagnostics", 120, ["bash", str(FIXTURES / "diagnostics.sh"), self.args.broker],
                                cleanup=True,
                            )
                            if diagnostic_status:
                                report_error("error: fixture diagnostics were incomplete")
                    finally:
                        cleanup_status = self.phase(
                            "teardown", 120, [str(FIXTURES / "down.sh"), self.args.broker],
                            cleanup=True, interruptible=False,
                        )
                        if cleanup_status:
                            report_error("error: fixture teardown failed")
            finally:
                terminate_children(None, 5)
                if self.deadline is not None:
                    self.deadline += time.monotonic() - cleanup_started
        status = status or self.cancellation() or cleanup_status
        if not status and self.args.mode == "coverage":
            for name, options in (("coverage-report", ["--html"]), ("coverage-summary", ["--summary-only"])):
                status = self.phase(name, self.args.timeout, ["cargo", "llvm-cov", "report", *options])
                if status:
                    break
        return status

    def close(self):
        try:
            for owner in (self.owner, self.entry_owner):
                if owner is not None:
                    os.close(owner)
        finally:
            if self.lock_file is not None:
                self.lock_file.close()


def main():
    parser = argparse.ArgumentParser(description="Run an Interop test or coverage session with bounded cleanup.")
    parser.add_argument("--mode", required=True, choices=["test", "coverage", "cleanup"])
    parser.add_argument("--broker", required=True)
    parser.add_argument("--features", default="")
    parser.add_argument("--log-dir", required=True, type=Path)
    parser.add_argument("--startup-timeout", type=seconds)
    parser.add_argument("--timeout", type=seconds)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--owner-pid", type=int)
    args = parser.parse_args()
    args.owner_pid = args.owner_pid if args.owner_pid is not None else args.parent_pid
    if args.parent_pid <= 0 or args.owner_pid <= 0:
        parser.error("A positive caller PID is required")
    if args.mode == "cleanup":
        args.timeout = args.timeout if args.timeout is not None else 270
    elif args.timeout is None or args.startup_timeout is None:
        parser.error("--startup-timeout and --timeout are required for test and coverage sessions")
    session = None
    status = 1
    completed = False
    publish_result = True
    destination = None
    try:
        if sys.platform != "linux":
            raise ValueError("Interop sessions require Linux process supervision")
        if (
            Path(args.broker).name != args.broker or args.broker in {".", ".."}
            or any(not (FIXTURES / "brokers" / args.broker / hook).is_file()
                   for hook in ("up.sh", "down.sh", "diagnostics.sh"))
        ):
            raise ValueError(f"Unknown MQTT server fixture: {args.broker!r}")
        args.log_dir = args.log_dir.resolve()
        args.log_dir.mkdir(parents=True, exist_ok=True)
        session = InteropSession(args)
        session.start_supervision()
        session.acquire_lock(
            min(150, args.timeout) if args.mode == "cleanup" else 0,
            interruptible=args.mode != "cleanup",
        )
        if args.mode == "cleanup":
            status, publish_result = session.recover()
        else:
            for name in (
                "prepare.log", "startup.log", "test.log", "coverage.log", "diagnostics.log",
                "teardown.log", "coverage-report.log", "coverage-summary.log", "session.json",
                ".session.json.tmp", "emergency-teardown.log", "emergency-cleanup.json",
                ".emergency-cleanup.json.tmp",
            ):
                (args.log_dir / name).unlink(missing_ok=True)
            status = session.run()
        completed = True
        if session.output_error is not None:
            status = status or 1
            report_error(f"Interop console output failed: {session.output_error}")
    except (OSError, ValueError) as error:
        if isinstance(error, TimeoutError):
            status = 124
        elif isinstance(error, InterruptedError):
            status = (session.cancellation() if session is not None else 0) or 143
        else:
            status = status or 1
        report_error(f"Interop session failed: {error}")
    finally:
        if session is not None:
            try:
                if completed:
                    if publish_result:
                        name = "emergency-cleanup.json" if args.mode == "cleanup" else "session.json"
                        destination = args.log_dir / name
                        temporary = destination.with_name(f".{name}.tmp")
                        temporary.write_text(json.dumps({
                            "broker": args.broker, "mode": args.mode, "exit_code": status,
                            "phases": session.phases,
                        }, indent=2) + "\n")
                        temporary.replace(destination)
                    if os.environ.get("GITHUB_OUTPUT"):
                        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
                            if args.mode == "cleanup":
                                output.write("logs_ready=true\n")
                            else:
                                infrastructure_failed = session.supervision_failed or any(
                                    phase["exit_code"] and phase["phase"] not in {
                                        "test", "coverage", "coverage-report", "coverage-summary",
                                    }
                                    for phase in session.phases
                                ) or bool(status and not any(phase["exit_code"] for phase in session.phases))
                                output.write(f"infrastructure_failed={str(infrastructure_failed).lower()}\n")
            except OSError as error:
                previous_status = status
                status = status or 1
                if destination is not None and previous_status != status:
                    # Do not leave a success certificate after publication failed.
                    try:
                        destination.unlink(missing_ok=True)
                    except OSError as invalidation_error:
                        report_error(f"Interop outcome invalidation failed: {invalidation_error}")
                report_error(f"Interop session evidence failed: {error}")
            finally:
                session.close()
    return status


if __name__ == "__main__":
    sys.exit(main())
