#!/usr/bin/env bash
# The pre-push hook: git's lines on stdin. Every commit the push sends is read by the privacy guard (its message, file
# names and contents), and a push to main is refused unless its tip passed the gate whole.
set -euo pipefail
TOOLS="$(cd "$(dirname "$0")/.." && pwd)"
cd "$(git rev-parse --show-toplevel)"
# shellcheck source=../find-python.sh
. "$TOOLS/find-python.sh"
[[ -n "${PYTHON:-}" ]] || { echo "FAIL: no Python $PYTHON_FLOOR+" >&2; exit 1; }
lines="$(cat)"
bash "$TOOLS/privacy/run.sh" --pushed <<< "$lines"
$PYTHON -I "$TOOLS/gate/record.py" push <<< "$lines"
