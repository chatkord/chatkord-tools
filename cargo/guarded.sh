# shellcheck shell=bash
# Sourced at the top of a script, after `set -euo pipefail` and before any `cd`, as `. path/guarded.sh "$@"`: unless it
# already runs under the memory budget, runs the whole script again under it (budget.py), from where it was started.
if [[ -z "${CHATKORD_BUDGET:-}" ]]; then
  here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  # shellcheck source=../find-python.sh
  . "$here/../find-python.sh"
  [[ -n "${PYTHON:-}" ]] || { echo "FAIL: no Python $PYTHON_FLOOR+" >&2; exit 1; }
  # shellcheck disable=SC2086  # "py -3" is deliberately two words
  exec $PYTHON -I "$here/budget.py" run -- bash "$0" "$@"
fi
