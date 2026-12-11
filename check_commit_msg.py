#!/usr/bin/env python3
"""A commit's subject is a Conventional Commit of at most 72 characters, and its body, when it has one, starts after a
blank line, keeps to 72 columns (a trailer in the last paragraph or a link, which cannot be wrapped, aside) and carries
no attribution: no Co-authored-by trailer, no AI sign-off and no "generated with/by" line naming one. git's own merge
subjects, and fixup or squash subjects an interactive rebase folds away, pass as they are.

Usage: check_commit_msg.py FILE (the message, as the commit-msg hook is given it) | --self-test
"""
import re
import sys

MOST = 72
TYPES = ("build", "chore", "ci", "docs", "feat", "fix", "perf", "refactor", "revert", "style", "test")
CONVENTIONAL = re.compile(rf"^(?P<type>{'|'.join(TYPES)})(?:\([\w./-]+\))?(?P<bang>!)?: \S")
# The Conventional Commits footer that marks a breaking change beside `!`.
BREAKING = re.compile(r"^BREAKING[ -]CHANGE: ", re.MULTILINE)
GIT_OWN = re.compile(r"^(?:Merge |fixup! |squash! |amend! )")
# A trailer is `Token: value`, and only git's trailer block, the last paragraph, holds them; a link is one word.
TRAILER = re.compile(r"^[A-Za-z][\w-]*: \S")
UNWRAPPABLE = re.compile(r"^(?:.*\bhttps?://\S+|\S+)$")
ATTRIBUTION_TRAILER = re.compile(r"^(?:co-authored-by:|signed-off-by: .*\b(?:claude|anthropic)\b)", re.IGNORECASE)
ATTRIBUTION_LINE = re.compile(r"\bgenerated (?:with|by)\b.*\b(?:claude|anthropic)\b", re.IGNORECASE)
SCISSORS = "# ------------------------ >8 ------------------------"


def body(message):
    """The lines after the subject, as git keeps them: comments and what follows the scissors line dropped."""
    kept = [line.rstrip() for line in message.split(SCISSORS)[0].splitlines() if not line.startswith("#")]
    return kept[1:]


def trailer_block(lines):
    """The indices of the trailer lines in the body's last paragraph, when that paragraph starts with one."""
    start = max((i + 1 for i, text in enumerate(lines) if not text), default=0)
    if start >= len(lines) or not TRAILER.match(lines[start]):
        return set()
    return {i for i in range(start, len(lines)) if TRAILER.match(lines[i])}


def subject(message):
    """The first line that is not a comment, as git keeps it."""
    for line in message.splitlines():
        if not line.startswith("#"):
            return line.rstrip()
    return ""


def kind(message):
    """The commit's type and whether it breaks, or None for a subject that is no Conventional Commit."""
    match = CONVENTIONAL.match(subject(message))
    if match is None:
        return None
    return match["type"], bool(match["bang"] or BREAKING.search(message))


def refusal(message):
    """Why the message is refused, or None."""
    line = subject(message)
    if GIT_OWN.match(line):
        return None
    if not CONVENTIONAL.match(line):
        return f"the subject is not a Conventional Commit ({', '.join(TYPES)}, an optional scope, then ': ')"
    if len(line) > MOST:
        return f"the subject is {len(line)} characters; at most {MOST}"
    lines = body(message)
    if lines and lines[0]:
        return "the subject is followed by a blank line, then the body"
    trailers = trailer_block(lines)
    for number, text in enumerate(lines, start=2):
        trailer = number - 2 in trailers
        if (trailer and ATTRIBUTION_TRAILER.match(text)) or ATTRIBUTION_LINE.search(text):
            return f"line {number} is an attribution; a commit carries none"
        if len(text) > MOST and not (trailer or UNWRAPPABLE.match(text)):
            return f"line {number} is {len(text)} columns; the body is wrapped at {MOST}"
    return None


def self_test():
    passes = [
        "fix(voice): a late reply refuses only its ask",
        "docs: known issues say whether they block v1",
        "feat!: a major",
        "build(deps): " + "x" * 59,  # 72
        "# a comment git strips\nfix: after it",
        "Merge branch 'develop'",
        "fixup! fix: something",
        "fix: a body\n\nWrapped lines, none long.\n\nProved-by: media::suite " + "t" * 80,
        "fix: a link\n\nSee https://example.invalid/" + "p" * 90,
        "fix: a scissors\n\nshort\n# ------------------------ >8 ------------------------\n" + "d" * 100,
        "fix: a comment\n\n# " + "c" * 100,
        "fix: trailers\n\nWhy.\n\nMeasured: " + "m" * 70 + "\n  wrapped\nProved-by: x " + "t" * 70,
        "fix: a tool named\n\nGenerated with protoc, as wire/README.md says.",
    ]
    refused = [
        "build(deps): " + "x" * 60,  # 73
        "Fix the thing",
        "fix:no space",
        "feature: not a type",
        "",
        "fix: no blank line\nbody starts at once",
        "fix: a long line\n\n" + "word " * 20,
        "fix: attributed\n\nWhy.\n\nCo-Authored-By: Ada <ada@example.invalid>",
        "fix: a footer mid-body\n\nNote: " + "word " * 20 + "\n\nProved-by: x y",
        "fix: a long trailer continued\n\nWhy.\n\nProved-by: x\n" + "word " * 20,
        "fix: generated\n\nWhy.\n\nGenerated with Claude Code",
        "fix: signed\n\nWhy.\n\nSigned-off-by: Claude <claude@example.invalid>",
    ]
    wrong = [m for m in passes if refusal(m)] + [m for m in refused if not refusal(m)]
    for message in wrong:
        print(f"check-commit-msg self-test: wrong answer for {message!r}", file=sys.stderr)
    if not wrong:
        print("check-commit-msg self-test: every shape is answered")
    return 1 if wrong else 0


def main(args):
    if args == ["--self-test"]:
        return self_test()
    if len(args) != 1:
        print(__doc__.strip().splitlines()[-1])
        return 2
    with open(args[0], encoding="utf-8") as file:
        why = refusal(file.read())
    if why:
        print(f"commit-msg: {why}.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
