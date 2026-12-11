# shellcheck shell=bash
# The one digest of a recipe, which every repository's recipes, builder images and fetched tools write beside what
# they made and compare: the SHA-256 of one line per file, its digest and its name (as `sha256sum --text` prints it),
# in the order given, then one line per extra word. A renamed file, a byte moved across a file's end, or another word
# is another digest. Sourced; `bash stamp.sh --self-test` answers for it.
#
#   recipe_digest FILE... [-- WORD...]   (FILEs relative to the directory it is called in)
#   digest_stream                        (the same digest of standard input)

digest_stream() { sha256sum --text | cut -d' ' -f1; }

recipe_digest() {
  local files=() words=() in_words=0 arg
  for arg in "$@"; do
    if (( ! in_words )) && [[ "$arg" == -- ]]; then in_words=1
    elif (( in_words )); then words+=("$arg")
    else files+=("$arg"); fi
  done
  { if (( ${#files[@]} )); then sha256sum --text "${files[@]}"; fi
    if (( ${#words[@]} )); then printf 'word %s\n' "${words[@]}"; fi; } | digest_stream
}

stamp_self_test() {
  local scratch fail=0 want
  scratch="$(mktemp -d)"
  trap 'rm -rf "$scratch"' RETURN
  check() { if [[ "$2" != "$3" ]]; then echo "stamp self-test: wrong answer for $1" >&2; fail=1; fi; }
  differs() { check "$1" "$([[ "$2" != "$want" ]] && echo differs || echo same)" differs; }
  cd "$scratch" || return 1
  printf 'ab' > a; printf 'c\n' > b
  want="$(recipe_digest a b -- w)"
  check "the same files and words are one digest" "$(recipe_digest a b -- w)" "$want"
  check "a digest is whole" "${#want}" 64
  differs "another order is another digest" "$(recipe_digest b a -- w)"
  differs "another word is another digest" "$(recipe_digest a b -- v)"
  printf 'a' > a; printf 'bc\n' > b
  differs "a byte moved across a file's end is another digest" "$(recipe_digest a b -- w)"
  printf 'ab' > a; printf 'c\n' > b; mv b renamed
  differs "a renamed file is another digest" "$(recipe_digest a renamed -- w)"
  cd - > /dev/null || return 1
  return "$fail"
}

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  set -euo pipefail
  case "${1:-}" in
    --self-test) stamp_self_test && echo "stamp self-test: a recipe's digest reads each file's name and bytes" ;;
    *) echo "usage: stamp.sh --self-test (sourced: recipe_digest, digest_stream)" >&2; exit 2 ;;
  esac
fi
