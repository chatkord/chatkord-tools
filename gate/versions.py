"""The tooling's versions agree where they are named twice: the floor of mise (`min_version` in mise.toml) is the mise a
builder image installs (`MISE_VERSION` in a Containerfile), a tool a tree pins that chatkord-tools pins too (cargo-deny,
lychee, gitleaks, lefthook, shellcheck, ...) is the version chatkord-tools pins, and cargo-deny is never a second one a
workflow's action brings. Prints a line a file and what it should say, and exits 1, when they disagree.

Usage: versions.py [ROOT] | --self-test
"""
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

CARGO_DENY = "aqua:EmbarkStudios/cargo-deny"
# What brings a tool's own version beside the one mise.toml pins.
DENY_ACTION = re.compile(r"uses:\s*EmbarkStudios/cargo-deny-action@")
MISE_VERSION = re.compile(r"^(?:ARG|ENV)\s+MISE_VERSION=(\S+)", re.MULTILINE)


def tracked(root, *patterns):
    names = subprocess.run(["git", "ls-files", "-z", "--", *patterns], cwd=root, check=True, capture_output=True, text=True).stdout
    return [name for name in names.split("\0") if name and (root / name).is_file()]


def mise_file(root):
    path = root / "mise.toml"
    return tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def pinned(config):
    """Each tool of a mise.toml and the version it pins, a table's `version` read as the version."""
    return {name: str(value.get("version") if isinstance(value, dict) else value) for name, value in config.get("tools", {}).items()}


def problems(root, own=None):
    """What disagrees under `root`, one sentence each; `own` is chatkord-tools' tree, whose pins the others follow."""
    found = []
    config = mise_file(root)
    floor = config.get("min_version")
    if own is not None and own != root:
        theirs, ours = pinned(config), pinned(mise_file(own))
        found += [f"mise.toml: {name} {version}, chatkord-tools pins {ours[name]}" for name, version in theirs.items()
                  if name in ours and version != ours[name]]
        if floor != mise_file(own).get("min_version"):
            found.append(f"mise.toml: min_version {floor}, chatkord-tools has {mise_file(own).get('min_version')}")
    for name in tracked(root, "*Containerfile", "*Dockerfile", "*.Containerfile"):
        for version in MISE_VERSION.findall((root / name).read_text(encoding="utf-8")):
            if floor is not None and version != floor:
                found.append(f"{name}: installs mise {version}, mise.toml's floor is {floor}")
    for name in tracked(root, ".github/workflows/*.yml", ".github/actions/*/action.yml"):
        if DENY_ACTION.search((root / name).read_text(encoding="utf-8")):
            found.append(f"{name}: runs cargo-deny through its action, which brings a version of its own; run the one mise.toml pins")
    return found


def self_test():
    with tempfile.TemporaryDirectory() as scratch:
        root = Path(scratch)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / "mise.toml").write_text('min_version = "2026.10.25"\n[tools]\n"%s" = "0.20.2"\n' % CARGO_DENY, encoding="utf-8")
        (root / ".github/workflows").mkdir(parents=True)
        (root / "builder.Containerfile").write_text("ARG MISE_VERSION=2026.10.25\n", encoding="utf-8")
        (root / ".github/workflows/a.yml").write_text("steps:\n  - uses: actions/checkout@" + "0" * 40 + "\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        cases = {"the same mise and no second cargo-deny agree": problems(root) == []}
        (root / "builder.Containerfile").write_text("ARG MISE_VERSION=2026.9.1\n", encoding="utf-8")
        cases["an image on another mise than the floor is named"] = len(problems(root)) == 1
        (root / "builder.Containerfile").write_text("ARG MISE_VERSION=2026.10.25\n", encoding="utf-8")
        (root / ".github/workflows/a.yml").write_text("steps:\n  - uses: EmbarkStudios/cargo-deny-action@" + "0" * 40 + " # v2\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        cases["cargo-deny brought by an action is named"] = len(problems(root)) == 1
        other = Path(scratch) / "other"
        other.mkdir()
        (other / "mise.toml").write_text('min_version = "2026.10.25"\n[tools]\n"%s" = "0.20.2"\n"x" = { version = "1" }\n' % CARGO_DENY, encoding="utf-8")
        (root / ".github/workflows/a.yml").write_text("steps: []\n", encoding="utf-8")
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        cases["a tool on the version chatkord-tools pins agrees"] = problems(root, other) == []
        (root / "mise.toml").write_text('min_version = "2026.10.25"\n[tools]\n"%s" = "0.19.0"\n' % CARGO_DENY, encoding="utf-8")
        cases["a tool on another version than chatkord-tools' is named"] = len(problems(root, other)) == 1
    wrong = [name for name, right in cases.items() if not right]
    for name in wrong:
        print(f"versions self-test: wrong answer for {name}", file=sys.stderr)
    if not wrong:
        print("versions self-test: every shape is answered")
    return 1 if wrong else 0


def main(args):
    match args:
        case ["--self-test"]:
            return self_test()
        case []:
            root = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, text=True).stdout.strip())
        case [path]:
            root = Path(path)
        case _:
            print(__doc__)
            return 2
    found = problems(root, Path(__file__).resolve().parents[1])
    for line in found:
        print(f"FAIL: {line}", file=sys.stderr)
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
