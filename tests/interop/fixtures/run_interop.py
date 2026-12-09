#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import json
import os
from pathlib import Path
import select
import signal
import subprocess
import sys
import time

from run_command import enable_subreaper, reap_children, seconds, terminate_children


FIXTURES = Path(__file__).resolve().parent
ROOT = FIXTURES.parents[2]


class InteropSession:
    def __init__(self, arguments):
        self.args = arguments
        self.interrupted = 0
        self.fixtures_started = False
        self.output_error = None
        self.phases = []
        self.owner = None
        if os.getppid() == arguments.parent_pid:
            try:
                self.owner = os.pidfd_open(arguments.parent_pid)
            except ProcessLookupError:
                self.interrupted = 143
        if self.owner is None:
            self.interrupted = 143
            print("error: Interop caller exited before startup", file=sys.stderr)
        self.deadline = (
            time.monotonic() + arguments.timeout if arguments.mode == "coverage" else None
        )

    def cancellation(self):
        if not self.interrupted and (
            os.getppid() != self.args.parent_pid or select.select([self.owner], [], [], 0)[0]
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

    def phase(self, name, duration, command, *, handoff=False, cleanup=False, interruptible=True):
        if not cleanup:
            duration = self.remaining(duration)
        status = self.cancellation() if interruptible else 0
        self.announce(f"\n[interop:{name}] starting")
        if not status and duration <= 0:
            print(f"error: Interop workload deadline expired before {name}", file=sys.stderr)
            status = 124
        if not status:
            supervisor = [
                sys.executable, "-B", str(FIXTURES / "run_command.py"),
                "--parent-pid", str(os.getpid()), "--timeout", f"{duration}s",
                "--kill-after", "5s",
                *(["--handoff-on-success"] if handoff else []), "--",
                "bash", "-e", "-o", "pipefail", "-c",
                '"${@:2}" 2>&1 | tee --output-error=warn-nopipe -- "$1"',
                "_", str(self.args.log_dir / f"{name}.log"),
                *command,
            ]
            try:
                process = subprocess.Popen(supervisor, cwd=ROOT, start_new_session=True)
            except OSError as error:
                print(f"error: cannot start Interop {name}: {error}", file=sys.stderr)
                status = 1
            else:
                if name == "startup":
                    self.fixtures_started = True
                signalled = False
                while True:
                    reap_children(process)
                    result = process.poll()
                    if result is not None:
                        status = result if result >= 0 else 128 - result
                        break
                    if interruptible and self.cancellation() and not signalled:
                        process.terminate()
                        signalled = True
                    time.sleep(0.01)
            if interruptible:
                status = self.cancellation() or status
        self.phases.append({"phase": name, "exit_code": status})
        self.announce(f"[interop:{name}] finished (exit {status})")
        return status

    def run(self):
        enable_subreaper()
        signal.signal(signal.SIGINT, self.interrupt)
        signal.signal(signal.SIGTERM, self.interrupt)
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        status = 1
        cleanup_status = 0
        try:
            if self.args.mode == "coverage":
                status = self.phase("prepare", self.args.timeout, ["cargo", "llvm-cov", "clean", "--workspace"])
                if status:
                    return status
            status = self.phase(
                "startup", self.args.startup_timeout, [str(FIXTURES / "up.sh"), self.args.broker],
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
            try:
                if self.fixtures_started:
                    try:
                        if status and not self.cancellation():
                            diagnostic_status = self.phase(
                                "diagnostics", 120, ["bash", str(FIXTURES / "diagnostics.sh"), self.args.broker],
                                cleanup=True,
                            )
                            if diagnostic_status:
                                print("error: fixture diagnostics were incomplete", file=sys.stderr)
                    finally:
                        cleanup_status = self.phase(
                            "teardown", 120, [str(FIXTURES / "down.sh"), self.args.broker],
                            cleanup=True, interruptible=False,
                        )
                        if cleanup_status:
                            print("error: fixture teardown failed", file=sys.stderr)
            finally:
                terminate_children(None, 5)
        status = status or self.cancellation() or cleanup_status
        if not status and self.args.mode == "coverage":
            for name, options in (("coverage-report", ["--html"]), ("coverage-summary", ["--summary-only"])):
                status = self.phase(name, self.args.timeout, ["cargo", "llvm-cov", "report", *options])
                if status:
                    break
        return status

    def close(self):
        if self.owner is not None:
            os.close(self.owner)


def main():
    parser = argparse.ArgumentParser(description="Run an Interop test or coverage session with bounded cleanup.")
    parser.add_argument("--mode", required=True, choices=["test", "coverage"])
    parser.add_argument("--broker", required=True)
    parser.add_argument("--features", default="")
    parser.add_argument("--log-dir", required=True, type=Path)
    parser.add_argument("--startup-timeout", type=seconds, required=True)
    parser.add_argument("--timeout", type=seconds, required=True)
    parser.add_argument("--parent-pid", type=int, required=True)
    args = parser.parse_args()
    if args.parent_pid <= 0:
        parser.error("A positive caller PID is required")
    session = None
    status = 1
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
        for name in (
            "prepare.log", "startup.log", "test.log", "coverage.log", "diagnostics.log",
            "teardown.log", "coverage-report.log", "coverage-summary.log", "session.json",
        ):
            (args.log_dir / name).unlink(missing_ok=True)
        session = InteropSession(args)
        status = session.run()
        if session.output_error is not None:
            status = status or 1
            print(f"Interop console output failed: {session.output_error}", file=sys.stderr)
    except (OSError, ValueError) as error:
        print(f"Interop session failed: {error}", file=sys.stderr)
    finally:
        if session is not None:
            session.close()
            try:
                (args.log_dir / "session.json").write_text(json.dumps({
                    "broker": args.broker, "mode": args.mode, "exit_code": status,
                    "phases": session.phases,
                }, indent=2) + "\n")
                if os.environ.get("GITHUB_OUTPUT"):
                    infrastructure_failed = any(
                        phase["exit_code"] and phase["phase"] not in {
                            "test", "coverage", "coverage-report", "coverage-summary",
                        }
                        for phase in session.phases
                    ) or bool(status and not any(phase["exit_code"] for phase in session.phases))
                    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
                        output.write(f"infrastructure_failed={str(infrastructure_failed).lower()}\n")
            except OSError as error:
                print(f"Interop session evidence failed: {error}", file=sys.stderr)
                status = status or 1
    return status


if __name__ == "__main__":
    sys.exit(main())
