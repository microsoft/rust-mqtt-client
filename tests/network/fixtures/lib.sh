#!/usr/bin/env bash
# Command, diagnostics, and readiness helpers shared by network fixtures.

run_with_timeout() {
    local duration="$1"
    shift
    local status=0
    timeout --kill-after=5s "$duration" "$@" || status=$?
    if [[ $status -eq 124 || $status -eq 137 ]]; then
        echo "error: command timed out or was killed (limit $duration): $*" >&2
    elif [[ $status -ne 0 ]]; then
        echo "error: command failed (exit $status): $*" >&2
    fi
    return "$status"
}

collect_diagnostic() {
    printf '\n[fixture diagnostics] %s\n' "$*"
    run_with_timeout 8s "$@"
}

# Blocks until something accepts TCP on the given port.
wait_for_port() {
    local host="${1:-127.0.0.1}"
    local port="${2:-1883}"
    local attempts="${3:-60}"
    local deadline=$((SECONDS + attempts * 2))

    echo "Waiting for TCP on ${host}:${port}..." >&2
    while (( SECONDS < deadline )); do
        if run_with_timeout 2s bash -c 'exec 3<>"/dev/tcp/$1/$2"' \
            _ "$host" "$port" 2>/dev/null; then
            return 0
        fi
        if (( SECONDS >= deadline )); then
            break
        fi
        sleep 2
    done

    echo "error: nothing accepted a connection on ${host}:${port}" >&2
    return 1
}

# Blocks until a TLS listener completes a handshake with the test CA.
wait_for_tls_port() {
    local host="$1"
    local port="$2"
    local ca_file="$3"
    local attempts="${4:-60}"
    local deadline=$((SECONDS + attempts * 2))

    echo "Waiting for TLS on ${host}:${port}..." >&2
    while (( SECONDS < deadline )); do
        if run_with_timeout 2s openssl s_client \
            -connect "${host}:${port}" \
            -servername localhost \
            -CAfile "$ca_file" \
            -verify_return_error \
            </dev/null >/dev/null 2>&1; then
            return 0
        fi
        if (( SECONDS >= deadline )); then
            break
        fi
        sleep 2
    done

    echo "error: TLS handshake failed on ${host}:${port}" >&2
    return 1
}
