#!/usr/bin/env bash
# Lifecycle helpers for the authenticated HTTP/HTTPS CONNECT proxy fixture.

FIXTURES_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib.sh
source "$FIXTURES_DIR/lib.sh"

PROXY_PID_FILE="${TMPDIR:-/tmp}/ms-mqtt-network-proxy.pid"
PROXY_LOG_FILE="${TMPDIR:-/tmp}/ms-mqtt-network-proxy.log"

proxy_up() {
    proxy_down
    : >"$PROXY_LOG_FILE"
    local pid status=0
    # Publish teardown ownership before honoring deferred startup cancellation.
    FIXTURE_COMMAND_LAUNCH_DEPTH=$((FIXTURE_COMMAND_LAUNCH_DEPTH + 1))
    python3 "$FIXTURES_DIR/proxy.py" \
        --http-port "${MQTT_HTTP_PROXY_PORT:-3128}" \
        --https-port "${MQTT_HTTPS_PROXY_PORT:-3129}" \
        --certificate "$FIXTURES_DIR/brokers/certs/server.crt" \
        --private-key "$FIXTURES_DIR/brokers/certs/server.key" \
        >>"$PROXY_LOG_FILE" 2>&1 &
    pid=$!
    printf '%s\n' "$pid" >"$PROXY_PID_FILE" || status=$?
    if [[ $status -ne 0 ]]; then
        echo "error: proxy PID registration failed; stopping the new proxy" >&2
        proxy_down "$pid" || echo "error: proxy rollback cleanup was incomplete" >&2
        wait_for_fixture_command "$pid" || true
    fi
    FIXTURE_COMMAND_LAUNCH_DEPTH=$((FIXTURE_COMMAND_LAUNCH_DEPTH - 1))
    if [[ $FIXTURE_CANCELLATION_STATUS -ne 0 ]]; then
        return "$FIXTURE_CANCELLATION_STATUS"
    fi
    if [[ $status -ne 0 ]]; then
        return "$status"
    fi
    wait_for_port 127.0.0.1 "${MQTT_HTTP_PROXY_PORT:-3128}"
    if ! wait_for_tls_port \
        127.0.0.1 \
        "${MQTT_HTTPS_PROXY_PORT:-3129}" \
        "$FIXTURES_DIR/brokers/certs/ca.crt"; then
        cat "$PROXY_LOG_FILE" >&2
        return 1
    fi
}

proxy_diagnostics() {
    local status=0
    printf '\n[proxy diagnostics]\n'
    if [[ -f "$PROXY_PID_FILE" ]]; then
        collect_diagnostic cat "$PROXY_PID_FILE" || status=1
    else
        echo "Proxy PID file has not been created."
    fi
    if [[ -f "$PROXY_LOG_FILE" ]]; then
        collect_diagnostic tail --lines=100 "$PROXY_LOG_FILE" || status=1
    else
        echo "Proxy log has not been created."
    fi
    return "$status"
}

proxy_down() {
    local pid="${1:-}" from_file=0
    if [[ $# -eq 0 ]]; then
        if [[ ! -f "$PROXY_PID_FILE" ]]; then
            return 0
        fi
        from_file=1
        if ! pid="$(cat "$PROXY_PID_FILE")"; then
            echo "error: could not read proxy PID file" >&2
            return 1
        fi
    fi
    if [[ ! "$pid" =~ ^[1-9][0-9]*$ ]]; then
        if [[ $from_file -eq 1 ]]; then
            echo "warning: discarding invalid proxy PID file without signaling" >&2
            rm -f "$PROXY_PID_FILE"
            return
        fi
        echo "error: proxy PID must be a positive process identifier" >&2
        return 1
    fi
    kill "$pid" >/dev/null 2>&1 || true
    for _ in {1..50}; do
        if ! kill -0 "$pid" 2>/dev/null; then
            rm -f "$PROXY_PID_FILE"
            return
        fi
        sleep 0.1
    done
    kill -KILL "$pid" >/dev/null 2>&1 || true
    rm -f "$PROXY_PID_FILE"
}
