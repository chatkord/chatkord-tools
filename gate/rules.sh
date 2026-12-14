#!/usr/bin/env bash
# The gate's own rules answer their self-tests: what a pass records, which headings a comment may cite, what the lint
# table and the clippy settings hold equal, what the pins' watcher finds, what a commit message must say, the budget,
# and that a submodule is its pin.
set -euo pipefail
TOOLS="$(cd "$(dirname "$0")/.." && pwd)"
cd "$(git rev-parse --show-toplevel)"
# shellcheck source=../find-python.sh
. "$TOOLS/find-python.sh"
[[ -n "${PYTHON:-}" ]] || { echo "FAIL: no Python $PYTHON_FLOOR+" >&2; exit 1; }
$PYTHON -I "$TOOLS/gate/record.py" --self-test
$PYTHON -I "$TOOLS/gate/cited_headings.py" --self-test
$PYTHON -I "$TOOLS/gate/lints.py" --self-test
$PYTHON -I "$TOOLS/gate/clippy_configs.py" --self-test
$PYTHON -I "$TOOLS/gate/watch.py" --self-test
$PYTHON -I "$TOOLS/check_commit_msg.py" --self-test
$PYTHON -I "$TOOLS/cargo/budget.py" --self-test
bash "$TOOLS/stamp.sh" --self-test
bash "$TOOLS/gate/pinned.sh" --self-test
$PYTHON -I "$TOOLS/gate/pins.py" --self-test
