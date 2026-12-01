#!/usr/bin/env bash
# Command, diagnostics, and readiness helpers shared by interop fixtures.

FIXTURE_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FIXTURE_COMMAND_PIDS=()
FIXTURE_COMMAND_LAUNCH_DEPTH=0
FIXTURE_CANCELLATION_STATUS=0

require_commands() {
    local tool
    for tool in "$@"; do
        if ! command -v "$tool" >/dev/null 2>&1; then
            echo "error: '$tool' is required by the network fixtures" >&2
            return 1
        fi
    done
}

wait_for_fixture_command() {
    local pid="$1" status=0 interrupted=0
    # A trapped signal interrupts wait even when its handler does nothing.
    while :; do
        status=0
        wait "$pid" || status=$?
        if ! kill -0 "$pid" 2>/dev/null; then
            break
        fi
        case "$status" in
            130|143)
                interrupted=$status
                kill -TERM "$pid" 2>/dev/null || true
                ;;
        esac
    done

    if [[ $interrupted -ne 0 ]]; then
        status=$interrupted
    fi
    return "$status"
}

run_supervised() {
    require_commands python3 || return "$?"
    local status=0 pid="" interrupted=0 caller_pid="$BASHPID"
    if [[ $FIXTURE_CANCELLATION_STATUS -ne 0 ]]; then
        return "$FIXTURE_CANCELLATION_STATUS"
    fi

    # Startup signal handlers defer exiting until the new command is registered.
    FIXTURE_COMMAND_LAUNCH_DEPTH=$((FIXTURE_COMMAND_LAUNCH_DEPTH + 1))
    python3 "$FIXTURE_LIB_DIR/run_command.py" \
        --kill-after 5s --parent-pid "$caller_pid" --owner-pid "$$" "$@" <&0 &
    pid=$!
    FIXTURE_COMMAND_PIDS+=("$pid")
    FIXTURE_COMMAND_LAUNCH_DEPTH=$((FIXTURE_COMMAND_LAUNCH_DEPTH - 1))
    if [[ $FIXTURE_CANCELLATION_STATUS -ne 0 ]]; then
        interrupted=$FIXTURE_CANCELLATION_STATUS
        kill -TERM "$pid" 2>/dev/null || true
    fi
    wait_for_fixture_command "$pid" || status=$?
    if [[ $interrupted -ne 0 ]]; then
        status=$interrupted
    fi
    unset 'FIXTURE_COMMAND_PIDS[-1]'
    return "$status"
}

cancel_fixture_commands() {
    local command_pid
    for command_pid in "${FIXTURE_COMMAND_PIDS[@]}"; do
        kill -TERM "$command_pid" 2>/dev/null || true
    done
    for command_pid in "${FIXTURE_COMMAND_PIDS[@]}"; do
        wait_for_fixture_command "$command_pid" || true
    done
}

run_with_timeout() {
    local duration="$1"
    shift
    run_supervised --timeout "$duration" -- "$@"
}

wait_for_command() {
    local duration="$1" attempt="$2" interval="$3"
    shift 3
    run_with_timeout "$duration" bash -c '
        source "$1"; attempt="$2"; interval="$3"; shift 3
        while :; do
            if run_with_timeout "$attempt" "$@"; then
                exit 0
            else
                status=$?
                case "$status" in 130|143) exit "$status";; esac
            fi
            sleep "$interval"
        done
    ' _ "$FIXTURE_LIB_DIR/lib.sh" "$attempt" "$interval" "$@"
}

collect_diagnostic() {
    printf '\n[fixture diagnostics] %s\n' "$*"
    run_with_timeout 4s "$@"
}

# Blocks until something accepts TCP on the given port.
wait_for_port() {
    require_commands python3 || return "$?"
    local host="${1:-127.0.0.1}"
    local port="${2:-1883}"
    local attempts="${3:-60}"
    local status

    echo "Waiting for TCP on ${host}:${port}..." >&2
    if wait_for_command "$((attempts * 2))s" 2s 2 \
        bash -c 'exec 3<>"/dev/tcp/$1/$2"' _ "$host" "$port" 2>/dev/null; then
        return 0
    else
        status=$?
        if [[ $status -eq 130 || $status -eq 143 ]]; then
            return "$status"
        fi
    fi

    echo "error: nothing accepted a connection on ${host}:${port}" >&2
    return 1
}

# Blocks until a TLS listener completes a handshake with the test CA.
wait_for_tls_port() {
    require_commands python3 || return "$?"
    local host="$1"
    local port="$2"
    local ca_file="$3"
    local attempts="${4:-60}"
    local status

    echo "Waiting for TLS on ${host}:${port}..." >&2
    if wait_for_command "$((attempts * 2))s" 2s 2 openssl s_client \
            -connect "${host}:${port}" \
            -servername localhost \
            -CAfile "$ca_file" \
            -verify_return_error \
            </dev/null >/dev/null 2>&1; then
        return 0
    else
        status=$?
        if [[ $status -eq 130 || $status -eq 143 ]]; then
            return "$status"
        fi
    fi

    echo "error: TLS handshake failed on ${host}:${port}" >&2
    return 1
}
