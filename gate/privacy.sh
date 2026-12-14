#!/usr/bin/env bash
# The privacy guard over the tree and its self-test, and the commit-message check's self-test.
set -euo pipefail
TOOLS="$(cd "$(dirname "$0")/.." && pwd)"
cd "$(git rev-parse --show-toplevel)"
bash "$TOOLS/privacy/run.sh"
bash "$TOOLS/privacy/run.sh" --self-test
# shellcheck source=../find-python.sh
. "$TOOLS/find-python.sh"
[[ -n "${PYTHON:-}" ]] || { echo "FAIL: no Python $PYTHON_FLOOR+" >&2; exit 1; }
$PYTHON -I "$TOOLS/check_commit_msg.py" --self-test
