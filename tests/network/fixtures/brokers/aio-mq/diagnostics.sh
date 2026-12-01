#!/usr/bin/env bash
set -uo pipefail

cd "$(dirname "$0")"
# shellcheck source=../../lib.sh
source ../../lib.sh

CLUSTER_NAME="${MQ_CLUSTER_NAME:-ms-mqtt-network-tests}"
KUBECTL=(kubectl "--context=k3d-$CLUSTER_NAME" --request-timeout=5s)
status=0

collect() {
    printf '\n[aio-mq diagnostics] %s\n' "$*"
    if ! run_with_timeout 8s "$@"; then
        status=1
    fi
}

collect docker ps --all --filter "label=k3d.cluster=$CLUSTER_NAME"
collect docker logs --tail=100 "k3d-$CLUSTER_NAME-server-0"
collect "${KUBECTL[@]}" get nodes,pods --output=wide
collect "${KUBECTL[@]}" get broker broker --output=yaml
collect "${KUBECTL[@]}" get events --sort-by=.lastTimestamp
collect "${KUBECTL[@]}" logs aio-broker-frontend-0 --all-containers --tail=100 --prefix
collect "${KUBECTL[@]}" logs aio-broker-operator-0 --all-containers --tail=100 --prefix

exit "$status"
