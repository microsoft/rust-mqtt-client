#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
# shellcheck source=../../lib.sh
source ../../lib.sh

CLUSTER_NAME="${MQ_CLUSTER_NAME:-ms-mqtt-network-tests}"

# Deleting the cluster takes the broker, its operator, and the published port with it.
run_with_timeout 60s k3d cluster delete "$CLUSTER_NAME"
