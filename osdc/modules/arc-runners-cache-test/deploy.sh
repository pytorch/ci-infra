#!/usr/bin/env bash
set -euo pipefail
#
# Test-only ARC runners for the live actions-cache tests — delegates to upstream deploy with local definitions.
# Called by: just deploy-module <cluster> arc-runners-cache-test

MODULE_DIR="$(cd "$(dirname "$0")" && pwd)"
UPSTREAM_ROOT="${OSDC_UPSTREAM:-$(cd "$MODULE_DIR/../.." && pwd)}"

export ARC_RUNNERS_DEFS_DIR="$MODULE_DIR/defs"
export ARC_RUNNERS_OUTPUT_DIR="$MODULE_DIR/generated"
export ARC_RUNNERS_MODULE_NAME="arc-runners-cache-test"
exec "$UPSTREAM_ROOT/modules/arc-runners/deploy.sh" "$@"
