#!/usr/bin/env bash
set -uo pipefail

cd "$(dirname "$0")" || exit
# shellcheck source=../../lib.sh
source ../../lib.sh

CLUSTER_NAME="${MQ_CLUSTER_NAME:-ms-mqtt-network-tests}"
KUBECTL=(kubectl "--context=k3d-$CLUSTER_NAME" --request-timeout=5s)
status=0

collect_diagnostic docker ps --all --filter "label=k3d.cluster=$CLUSTER_NAME" || status=1
collect_diagnostic docker logs --tail=100 "k3d-$CLUSTER_NAME-server-0" || status=1
collect_diagnostic "${KUBECTL[@]}" get nodes,pods,statefulsets,deployments,services --all-namespaces --output=wide || status=1
collect_diagnostic "${KUBECTL[@]}" get brokers,brokerlisteners,brokerauthentications --output=yaml || status=1
collect_diagnostic "${KUBECTL[@]}" get events --all-namespaces --sort-by=.lastTimestamp || status=1
collect_diagnostic "${KUBECTL[@]}" logs aio-broker-frontend-0 --all-containers --tail=100 --prefix || status=1
collect_diagnostic "${KUBECTL[@]}" logs aio-broker-health-manager-0 --all-containers --tail=100 --prefix || status=1
collect_diagnostic "${KUBECTL[@]}" logs aio-broker-operator-0 --all-containers --tail=100 --prefix || status=1

exit "$status"
