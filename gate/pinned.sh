#!/usr/bin/env bash
# Every submodule of the tree it is started in (`protocol/`, `tools/`) is the commit that tree pins, unchanged: every
# check that runs their scripts or builds their crates reads them, so a missing, moved or edited checkout would gate
# something other than what is committed. A tree that takes none passes. Each is initialised by its path, never
# recursively: an app never reads the protocol's own `tools/`. An empty `tools/` cannot start this; mise says so.
#
# Usage: tools/gate/pinned.sh [--self-test]
set -euo pipefail

# git in the submodule at $2 of the tree $1, without what a hook exports for this repository (GIT_INDEX_FILE among them),
# as git's own submodule commands clear it.
in_submodule() {
  local tree=$1 path=$2; shift 2
  # shellcheck disable=SC2046 # the names, one word each
  (unset $(git rev-parse --local-env-vars); git -C "$tree/$path" "$@")
}

# The one sentence for the submodule at $2 of the tree $1, pinned at $3 (empty when it is that commit, unchanged).
fault_of() {
  local tree=$1 path=$2 pin=$3 head changes
  # An empty submodule has no .git of its own, and git there would answer for this repository.
  if [[ ! -e "$tree/$path/.git" ]] || ! head=$(in_submodule "$tree" "$path" rev-parse --verify --quiet HEAD); then
    echo "$path/ is empty: run git submodule update --init -- $path"
  elif [[ "$head" != "$pin" ]]; then
    echo "$path/ is at ${head:0:12}, not the pinned ${pin:0:12}: run git submodule update -- $path, or stage the new pin with git add $path"
  elif ! changes=$(in_submodule "$tree" "$path" status --porcelain); then
    echo "$path/ cannot be read by git: run git submodule update --init --force -- $path"
  elif [[ -n "$changes" ]]; then
    echo "$path/ has changes of its own: commit them in its repository, or discard them"
  fi
}

# The paths .gitmodules in the tree at $1 names, one a line; none when it has no .gitmodules.
named() {
  [[ -f "$1/.gitmodules" ]] || return 0
  git -C "$1" config -f .gitmodules --get-regexp '^submodule\..*\.path$' | awk '{ print $2 }'
}

# The first sentence for the tree at $1 (empty when every submodule it names is pinned at its commit, unchanged).
fault() {
  local tree=$1 pin path answer
  while read -r path; do
    [[ -n "$(git -C "$tree" ls-files --stage -- "$path" | awk '$1 == "160000"')" ]] ||
      { echo "$path/ is in .gitmodules but not pinned in the index: restore it with git checkout HEAD -- $path"; return; }
  done < <(named "$tree")
  while read -r pin path; do
    answer=$(fault_of "$tree" "$path" "$pin")
    [[ -z "$answer" ]] || { echo "$answer"; return; }
  done < <(git -C "$tree" ls-files --stage | awk '$1 == "160000" { print $2, $4 }')
}

self_test() {
  local scratch wrong=() answer name
  # shellcheck disable=SC2046 # the names, one word each
  unset $(git rev-parse --local-env-vars)
  scratch=$(mktemp -d)
  trap 'rm -rf "$scratch"' RETURN
  quiet() { "$@" > /dev/null 2>&1; }
  commit() { quiet git -C "$1" -c user.name=t -c user.email=t@example.invalid commit --allow-empty -m "$2"; }
  quiet git init "$scratch/tools-src" && commit "$scratch/tools-src" one
  echo one > "$scratch/tools-src/file" && quiet git -C "$scratch/tools-src" add file && commit "$scratch/tools-src" two
  quiet git init "$scratch/app"
  quiet git -C "$scratch/app" -c protocol.file.allow=always submodule add "$scratch/tools-src" tools
  quiet git -C "$scratch/app" -c protocol.file.allow=always submodule add "$scratch/tools-src" protocol
  commit "$scratch/app" pinned
  expect() { # NAME WANT: the answer starts with WANT ("" for none)
    answer=$(fault "$scratch/app")
    if [[ -z "$2" ]]; then [[ -z "$answer" ]] || wrong+=("$1"); else [[ "$answer" == "$2"* ]] || wrong+=("$1"); fi
  }
  expect "the pinned commits, unchanged" ""
  export GIT_INDEX_FILE=.git/index; expect "the pinned commits, from a hook" ""; unset GIT_INDEX_FILE
  echo two > "$scratch/app/tools/file"; expect "a change in tools/" "tools/ has changes"
  quiet git -C "$scratch/app/tools" checkout -- file
  quiet git -C "$scratch/app/protocol" checkout --detach HEAD~1; expect "another commit checked out in protocol/" "protocol/ is at"
  quiet git -C "$scratch/app" add protocol; expect "a new pin, staged" ""
  quiet git -C "$scratch/app" submodule deinit --force tools; expect "an empty tools/" "tools/ is empty"
  quiet git -C "$scratch/app" rm -f --cached tools protocol
  expect "a pin removed, still in .gitmodules" "tools/ is in .gitmodules"
  quiet git -C "$scratch/app" rm -f .gitmodules
  expect "a tree that takes no submodule" ""
  for name in "${wrong[@]}"; do echo "pinned self-test: wrong answer for $name"; done
  (( ${#wrong[@]} )) && return 1
  echo "pinned self-test: every shape is answered"
}

case "${1:-}" in
  --self-test) self_test ;;
  "") answer=$(fault "$(git rev-parse --show-toplevel)"); [[ -z "$answer" ]] || { echo "FAIL: $answer"; exit 1; } ;;
  *) echo "usage: pinned.sh [--self-test]"; exit 2 ;;
esac
