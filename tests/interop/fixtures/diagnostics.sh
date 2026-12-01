#!/usr/bin/env bash
set -uo pipefail

cd "$(dirname "$0")" || exit
# shellcheck source=proxy.sh
source proxy.sh

SERVER="${1:-${BROKER:-mosquitto}}"
SERVER_DIR="brokers/$SERVER"

if [[ ! -f "$SERVER_DIR/diagnostics.sh" ]]; then
    echo "error: MQTT server fixture '$SERVER' has no diagnostics hook" >&2
    exit 1
fi

printf '[fixture diagnostics] broker=%s\n' "$SERVER"
status=0
proxy_diagnostics || status=1
run_with_timeout 90s bash "$SERVER_DIR/diagnostics.sh" || status=1
exit "$status"
