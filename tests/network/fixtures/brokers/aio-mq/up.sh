#!/usr/bin/env bash
# Provision the Azure IoT Operations MQ broker for the live network suite.
#
# Unlike Mosquitto, MQ is a Kubernetes workload: it ships as a Helm chart whose operator
# reconciles Broker/BrokerListener CRs, so this stands up a throwaway k3d cluster rather
# than a container. Approach adapted from the Azure-NBC CI scripts.
#
# The chart supplies the operator and CRDs; the broker itself comes from broker.yaml.
#
# AIO MQ deployment workaround (still needed on 1.6.2):
#
# Reusing one TLS Secret for MQTT/TLS and WSS makes the operator render duplicate volume
# mounts at the same path. Kubernetes rejects the frontend StatefulSet, so use two Secret names
# containing the same certificate and key.
#
# On a chart upgrade, first try using one Secret for both secure ports. This workaround can be
# removed when a clean deployment reaches Running and the frontend StatefulSet contains only one
# mount for the shared Secret.
set -euo pipefail

cd "$(dirname "$0")"
# shellcheck source=../../lib.sh
source ../../lib.sh

# Dedicated name so this never deletes a cluster someone was using.
CLUSTER_NAME="${MQ_CLUSTER_NAME:-ms-mqtt-network-tests}"
# Released bits from MCR; the mqbuilds build registry rebuilds version tags in place.
MQ_CHART="${MQ_CHART:-oci://mcr.microsoft.com/azureiotoperations/helm/aio-broker}"
# Bump by hand: Dependabot covers the other brokers' compose images, but not a chart
# version in a shell variable pulled from an OCI registry.
# ../aio-mq-1.6.1 reuses this script with its own pinned chart version.
MQ_CHART_VERSION="${MQ_CHART_VERSION:-1.7.1}"
PORT="${MQTT_PORT:-1883}"
TLS_PORT="${MQTT_TLS_PORT:-8883}"
WS_PORT="${MQTT_WS_PORT:-8083}"
WSS_PORT="${MQTT_WSS_PORT:-8084}"
SAT_PORT="${MQTT_SAT_PORT:-1884}"

for tool in k3d kubectl helm timeout; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        echo "error: '$tool' is required to provision the AIO MQ broker" >&2
        exit 1
    fi
done

WORKDIR="$(mktemp -d)"

log() { echo "$(date +%T) [aio-mq] $*"; }

finish() {
    local status=$?
    trap - EXIT
    if [[ $status -ne 0 ]]; then
        log "Provisioning failed (exit $status); collecting diagnostics before teardown..."
        run_with_timeout 90s bash ./diagnostics.sh ||
            echo "error: AIO MQ diagnostics were incomplete" >&2
    fi
    rm -rf "$WORKDIR"
    exit "$status"
}
trap finish EXIT

log "Recreating k3d cluster '$CLUSTER_NAME'..."
run_with_timeout 60s k3d cluster delete "$CLUSTER_NAME"
run_with_timeout 180s k3d cluster create "$CLUSTER_NAME" \
    --timeout 120s \
    --port "${PORT}:1883@loadbalancer" \
    --port "${TLS_PORT}:8883@loadbalancer" \
    --port "${WS_PORT}:8083@loadbalancer" \
    --port "${WSS_PORT}:8084@loadbalancer" \
    --port "${SAT_PORT}:1884@loadbalancer"
run_with_timeout 150s kubectl wait --for=condition=Ready nodes --all --timeout=120s

log "Installing the aio-broker chart ($MQ_CHART_VERSION)..."
(cd "$WORKDIR" && run_with_timeout 120s helm pull "$MQ_CHART" --version "$MQ_CHART_VERSION" --untar)
run_with_timeout 330s helm install aio-broker "$WORKDIR/aio-broker" --wait --timeout 5m

log "Waiting for the MQ CRDs..."
run_with_timeout 75s kubectl wait --for=condition=Established \
    crd/brokers.mqttbroker.iotoperations.azure.com --timeout=60s

log "Creating the TLS Secrets..."
run_with_timeout 30s ../generate-certs.sh
kubectl --request-timeout=10s create secret tls network-server-tls \
    --cert=../certs/server.crt \
    --key=../certs/server.key
kubectl --request-timeout=10s create secret tls network-server-wss-tls \
    --cert=../certs/server.crt \
    --key=../certs/server.key

log "Applying the broker definition..."
if [[ "$MQ_CHART_VERSION" == 1.7.1 ]]; then
    log "Disabling the AIO 1.7.1 self-check for this test fixture."
    kubectl --request-timeout=10s apply -k .
else
    kubectl --request-timeout=10s apply -f broker.yaml
fi

log "Waiting for the broker to reach Running..."
deadline=$((SECONDS + 300))
status=""
while (( SECONDS < deadline )); do
    status="$(kubectl --request-timeout=10s get broker -o custom-columns=':status.runtimeStatus.status' --no-headers)"
    if [[ "$status" == *Running* ]]; then
        break
    fi
    sleep 10
done
if [[ "${status:-}" != *Running* ]]; then
    echo "error: broker did not reach Running (last status: ${status:-<none>})" >&2
    exit 1
fi

# Running only means the CR reconciled; listener readiness can lag behind it.
log "Waiting for 127.0.0.1:${PORT} to accept connections..."
wait_for_port 127.0.0.1 "$PORT"
wait_for_tls_port 127.0.0.1 "$TLS_PORT" ../certs/ca.crt
wait_for_port 127.0.0.1 "$WS_PORT"
wait_for_tls_port 127.0.0.1 "$WSS_PORT" ../certs/ca.crt
wait_for_port 127.0.0.1 "$SAT_PORT"

log "Minting a service account token for K8S-SAT..."
# The audience must match broker.yaml; 24h outlives a manual up.sh followed by local test runs.
token="$(kubectl --request-timeout=10s create token default --audience aio-internal --duration 24h)"
printf '%s' "$token" > ../certs/sat.token
log "Broker is ready."
