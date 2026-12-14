#!/usr/bin/env bash
# Every workspace denies the shared lints and every clippy.toml is written from the shared one: cargo shares no table
# across workspaces, so each root restates the table chatkord-tools owns, and this holds the copies equal.
set -euo pipefail
TOOLS="$(cd "$(dirname "$0")/.." && pwd)"
cd "$(git rev-parse --show-toplevel)"
# shellcheck source=../find-python.sh
. "$TOOLS/find-python.sh"
[[ -n "${PYTHON:-}" ]] || { echo "FAIL: no Python $PYTHON_FLOOR+" >&2; exit 1; }
$PYTHON -I "$TOOLS/gate/lints.py" --self-test > /dev/null
$PYTHON -I "$TOOLS/gate/lints.py"
$PYTHON -I "$TOOLS/gate/clippy_configs.py" --self-test > /dev/null
$PYTHON -I "$TOOLS/gate/clippy_configs.py"
