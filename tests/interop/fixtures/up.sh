#!/usr/bin/env bash
# Starts the selected MQTT server and every shared fixture required by the interop suite.
set -euo pipefail

cd "$(dirname "$0")"
# shellcheck source=proxy.sh
source proxy.sh

ROLLBACK_ON_ERROR=1
if [[ "${1:-}" == "--no-rollback" ]]; then
    ROLLBACK_ON_ERROR=0
    shift
fi
SERVER="${1:-${BROKER:-mosquitto}}"
SERVER_DIR="brokers/$SERVER"

if [[ ! -x "$SERVER_DIR/up.sh" || ! -x "$SERVER_DIR/down.sh" ||
    ! -f "$SERVER_DIR/diagnostics.sh" ]]; then
    echo "error: MQTT server fixture '$SERVER' must provide up.sh, down.sh, and diagnostics.sh" >&2
    exit 1
fi

require_commands python3

interrupt_startup() {
    FIXTURE_CANCELLATION_STATUS="$1"
    if [[ $FIXTURE_COMMAND_LAUNCH_DEPTH -eq 0 ]]; then
        exit "$1"
    fi
}

cleanup_on_error() {
    local status=$?
    # Finish bounded cleanup after later signals without ignoring them in children.
    trap ':' INT TERM
    if [[ $status -ne 0 ]]; then
        cancel_fixture_commands
        if [[ $ROLLBACK_ON_ERROR -eq 1 ]]; then
            echo "error: fixture startup failed (exit $status); collecting diagnostics before teardown" >&2
            bash ./diagnostics.sh "$SERVER" ||
                echo "error: fixture diagnostics were incomplete" >&2
            ./down.sh "$SERVER" || echo "error: fixture cleanup failed" >&2
        fi
    fi
    exit "$status"
}
trap cleanup_on_error EXIT
trap 'interrupt_startup 130' INT
trap 'interrupt_startup 143' TERM

run_supervised --handoff-on-success -- "$SERVER_DIR/up.sh"
proxy_up

trap - EXIT
