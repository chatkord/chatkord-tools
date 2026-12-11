#!/usr/bin/env bash
# This repository's gate (`mise run gate`): the fast checks, and a pass on a clean tree recorded by its tree's id
# (gate/record.py), for a push to main.
set -euo pipefail
cd "$(dirname "$0")/.."
case "$(uname -s)" in MINGW* | MSYS*) system=windows ;; *) system=linux ;; esac
# shellcheck source=../find-python.sh
. find-python.sh
[[ -n "${PYTHON:-}" ]] || { echo "FAIL: no Python $PYTHON_FLOOR+" >&2; exit 1; }
clean_tree() { [[ -z "$(git status --porcelain)" ]] && git rev-parse 'HEAD^{tree}'; }
tree="$(clean_tree || true)"
$PYTHON -I gate/record.py begin
mise run gate:fast
if [[ -n "$tree" && "$(clean_tree || true)" == "$tree" ]]; then
  $PYTHON -I gate/record.py write "$tree" "$system" -
  echo "GATE: pass, tree $tree, recorded"
else
  echo "GATE: pass, but the tree was not clean or moved while it ran, so not recorded for a push"
fi
