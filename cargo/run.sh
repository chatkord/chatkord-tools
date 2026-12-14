#!/usr/bin/env bash
# Runs a command under the build's memory budget: `run.sh CMD...`.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
# shellcheck source=../find-python.sh
. "$here/../find-python.sh"
[[ -n "${PYTHON:-}" ]] || { echo "FAIL: no Python $PYTHON_FLOOR+" >&2; exit 1; }
# shellcheck disable=SC2086  # "py -3" is deliberately two words
exec $PYTHON -I "$here/budget.py" run -- "$@"
