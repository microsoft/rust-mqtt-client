#!/usr/bin/env bash
set -euo pipefail

exec bash "$(dirname "$0")/../aio-mq/diagnostics.sh"
