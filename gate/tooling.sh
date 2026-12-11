#!/usr/bin/env bash
# The tooling is checked as code: every tracked shell script by shellcheck, every workflow and action by actionlint and
# zizmor (offline: its audits that ask GitHub are CI's), and the versions the tooling names agree (gate/versions.py).
# Each tool runs from the tree's own mise.toml; one that is missing fails, never passes.
set -euo pipefail
TOOLS="$(cd "$(dirname "$0")/.." && pwd)"
cd "$(git rev-parse --show-toplevel)"
# shellcheck source=../find-python.sh
. "$TOOLS/find-python.sh"
[[ -n "${PYTHON:-}" ]] || { echo "FAIL: no Python $PYTHON_FLOOR+" >&2; exit 1; }
for tool in shellcheck actionlint zizmor; do
  command -v "$tool" > /dev/null || { echo "FAIL: $tool is not installed (mise install)" >&2; exit 1; }
done
# Submodules' scripts are their own repository's to check.
mapfile -d '' scripts < <(git ls-files -z -- '*.sh' ':!:protocol/' ':!:tools/')
(( ${#scripts[@]} == 0 )) || shellcheck --external-sources --severity=warning "${scripts[@]}"
if [[ -d .github/workflows ]]; then
  actionlint
  # Low findings are advice (the `$/` form of a local reusable workflow is one); medium and above fail.
  zizmor --offline --no-progress --quiet --min-severity medium .github
fi
$PYTHON -I "$TOOLS/gate/versions.py"
