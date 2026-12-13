#!/usr/bin/env bash
set -euo pipefail
export PROVISIOND_BLOCKING_REQUESTED="${PROVISIOND_BLOCKING_REQUESTED:-$EPOCHREALTIME}"
cd "$(dirname "$0")/.."

if (( $# != 0 )); then
    echo "usage: bash tools/warm.sh" >&2
    exit 2
fi
exec python3 tools/blocking.py warm
