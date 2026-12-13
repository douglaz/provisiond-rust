#!/usr/bin/env bash
started=${EPOCHREALTIME/,/.}
set -euo pipefail
cd "$(dirname "$0")/.."

if (( $# != 0 )); then
    echo "usage: bash tools/blocking.sh" >&2
    exit 2
fi
exec python3 tools/blocking.py outer "$started"
