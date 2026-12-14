#!/usr/bin/env bash
# The git hooks lefthook.yml names installed in the tree it is started in, over any hooks path set before.
#
# Usage: tools/gate/install-hooks.sh
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
git config --unset core.hooksPath || true
lefthook install
