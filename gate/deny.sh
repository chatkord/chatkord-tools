#!/usr/bin/env bash
# Every workspace's dependencies (each tracked Cargo.lock's directory) against deny.toml: banned crates, licences and
# sources, from the locks alone. The advisories need the network and are audit.yml's (weekly and on every lock change).
# PREPARE, when given, is a script of the tree run first: what makes a lock cargo-deny reads (the client's engine crates).
#
# Usage: tools/gate/deny.sh [PREPARE]
set -euo pipefail
# shellcheck source=../cargo/guarded.sh
. "$(dirname "$0")/../cargo/guarded.sh" "$@"
cd "$(git rev-parse --show-toplevel)"
[[ -z "${1:-}" ]] || bash "$1" > /dev/null
for lock in $(git ls-files -- '*Cargo.lock'); do
  dir=$(dirname "$lock")
  # cargo-deny reads offline, so the locked crates are fetched first: a machine that never built a workspace has none.
  cargo fetch --locked --quiet --manifest-path "$dir/Cargo.toml"
  cargo deny --log-level error --manifest-path "$dir/Cargo.toml" --offline check bans licenses sources
done
