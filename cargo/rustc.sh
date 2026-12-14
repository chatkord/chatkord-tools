#!/usr/bin/env bash
# Cargo's RUSTC_WRAPPER under the build budget (budget.py sets it): a rustc of the tree's heaviest crate waits until its
# run holds that crate's memory; every other runs at once, through the wrapper set before, if any.
set -euo pipefail
previous=""
for word in "$@"; do
  if [[ "$previous" == --crate-name && "$word" == "$CHATKORD_HEAVIEST_CRATE" ]]; then
    exec "$CHATKORD_BUDGET_PYTHON" -I "$(dirname "$0")/budget.py" heavy -- \
      ${CHATKORD_RUSTC_WRAPPER:+"$CHATKORD_RUSTC_WRAPPER"} "$@"
  fi
  previous="$word"
done
exec ${CHATKORD_RUSTC_WRAPPER:+"$CHATKORD_RUSTC_WRAPPER"} "$@"
