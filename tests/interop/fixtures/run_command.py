#!/usr/bin/env python3
# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import argparse
import ctypes
import math
import os
from pathlib import Path
import select
import shlex
import signal
import subprocess
import sys
import time


def report_error(message):
    try:
        print(message, file=sys.stderr)
    except OSError:
        # A failed diagnostic stream must not replace the command's selected status.
        with open(os.devnull, "w") as sink:
            os.dup2(sink.fileno(), sys.stderr.fileno())


def seconds(value):
    try:
        duration = float(value.removesuffix("s"))
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a duration in seconds") from error
    if not math.isfinite(duration) or duration <= 0:
        raise argparse.ArgumentTypeError("duration must be finite and positive")
    return duration


def enable_subreaper():
    libc = ctypes.CDLL(None, use_errno=True)
    prctl = libc.prctl
    prctl.argtypes = [ctypes.c_int, *([ctypes.c_ulong] * 4)]
    prctl.restype = ctypes.c_int
    # Adopt orphaned descendants, including nested supervisors in other sessions.
    if prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def children():
    path = Path(f"/proc/self/task/{os.getpid()}/children")
    return [int(pid) for pid in path.read_text().split()]


def reap_children(process):
    while True:
        try:
            pid, status = os.waitpid(-1, os.WNOHANG)
        except ChildProcessError:
            return
        if pid == 0:
            return
        if process is not None and pid == process.pid:
            process.returncode = os.waitstatus_to_exitcode(status)


def terminate_children(process, grace, *, retained=None):
    deadline = time.monotonic() + grace
    signalled = set()
    while True:
        reap_children(process)
        remaining = [
            pid for pid in children()
            if retained is None or pid not in retained or select.select([retained[pid]], [], [], 0)[0]
        ]
        if not remaining:
            return
        for pid in remaining:
            force = time.monotonic() >= deadline
            if force or pid not in signalled:
                # Direct children cannot have their PIDs reused before we reap them.
                os.kill(pid, signal.SIGKILL if force else signal.SIGTERM)
                signalled.add(pid)
        time.sleep(0.01)


def run(command, duration, grace, parent_pid, owner_pid, handoff_on_success):
    interrupted = 0
    handed_off = False

    def cancel(signum, _frame):
        nonlocal interrupted
        # After the committed handoff, teardown owns the live fixtures.
        if not handed_off:
            interrupted = 128 + signum

    signal.signal(signal.SIGINT, cancel)
    signal.signal(signal.SIGTERM, cancel)
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    enable_subreaper()
    children()  # Check procfs before starting a command we must be able to clean up.
    if os.getppid() != parent_pid:
        report_error("error: command interrupted before startup")
        return 143
    try:
        parent_fd = os.pidfd_open(owner_pid)
    except ProcessLookupError:
        report_error("error: command interrupted before startup")
        return 143

    def caller_exited():
        return os.getppid() != parent_pid or bool(select.select([parent_fd], [], [], 0)[0])

    process = None
    deadline = time.monotonic() + duration if duration is not None else math.inf
    try:
        if interrupted or caller_exited():
            status = interrupted or 143
        else:
            try:
                process = subprocess.Popen(command, start_new_session=True)
            except FileNotFoundError as error:
                report_error(f"error: cannot execute command: {error}")
                return 127
            except PermissionError as error:
                report_error(f"error: cannot execute command: {error}")
                return 126
            while True:
                if interrupted or caller_exited():
                    status = interrupted or 143
                    break
                if time.monotonic() >= deadline:
                    status = 124
                    break
                reap_children(process)
                result = process.poll()
                if result is not None:
                    status = result if result >= 0 else 128 - result
                    if handoff_on_success and status == 0:
                        # Serialize cancellation delivery with the ownership transfer.
                        signals = {signal.SIGINT, signal.SIGTERM}
                        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, signals)
                        try:
                            for signum in signals & signal.sigpending():
                                interrupted = 128 + signum
                            if caller_exited():
                                interrupted = interrupted or 143
                            if not interrupted and time.monotonic() < deadline:
                                handed_off = True
                        finally:
                            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
                    break
                time.sleep(0.01)
    finally:
        deadline_expired = time.monotonic() >= deadline
        # Reaping is required even after success or an ordinary command failure.
        try:
            if handed_off:
                reap_children(process)
            else:
                terminate_children(process, grace)
                if caller_exited():
                    interrupted = interrupted or 143
        finally:
            os.close(parent_fd)

    if handed_off:
        return 0
    if interrupted:
        status = interrupted
    if status == 0 and deadline_expired:
        status = 124
    if status in (130, 143):
        report_error(f"error: command interrupted (exit {status}): {shlex.join(command)}")
    elif status == 124 and duration is not None:
        report_error(f"error: command timed out (limit {duration:g}s): {shlex.join(command)}")
    elif status:
        report_error(f"error: command failed (exit {status}): {shlex.join(command)}")
    return status


def main():
    parser = argparse.ArgumentParser(description="Run and reap a Linux fixture command tree.")
    parser.add_argument("--timeout", type=seconds)
    parser.add_argument("--kill-after", type=seconds, default=5.0)
    parser.add_argument("--parent-pid", type=int, required=True)
    parser.add_argument("--owner-pid", type=int)
    parser.add_argument("--handoff-on-success", action="store_true")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    owner_pid = args.owner_pid if args.owner_pid is not None else args.parent_pid
    if sys.platform != "linux" or not command or args.parent_pid <= 0 or owner_pid <= 0:
        parser.error("Linux, a command, and a positive parent PID are required")
    try:
        return run(
            command, args.timeout, args.kill_after, args.parent_pid, owner_pid,
            args.handoff_on_success,
        )
    except OSError as error:
        report_error(f"error: fixture command supervision failed: {error}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
