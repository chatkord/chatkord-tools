"""A gate's pass, recorded by the tree it ran on (build/gate/passed/<tree>): the system it ran on, what it left out by
choice, and the pass it stood on for the workspaces it did not reach. A pass is whole when it left nothing out by
choice and what it stood on is whole on the same system; what its system cannot run is said, never a gap.

A pass also records what it ran short of without leaving it out by choice (`notes`: the private terms not read, the lab
tests that said SKIPPED, the tests that passed only on a retry), which a push to main says beside it.

Usage: record.py begin                              (a gate run starts: the notes of an earlier run are dropped)
       record.py note TEXT...                       (a check says what it did not do)
       record.py nextest FILE                       (notes from a nextest run's output)
       record.py write TREE SYSTEM BASE [LEFT...]   (BASE is a tree, or - for none)
       record.py base SYSTEM                        (the nearest commit on HEAD's line whose tree passed whole here)
       record.py push                               (git's pre-push lines on stdin; refuses a tip for main that did not)
       record.py --self-test
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

PASSED = Path("build/gate/passed")
NOTES = Path("build/gate/notes")
SYSTEMS = ("linux", "windows")
CANNOT_RUN_FILE = Path("scripts/gate/cannot-run.toml")


def cannot_run(tree=Path(".")):
    """What a gate on each system cannot run, whatever it is asked, as `tree`'s scripts/gate/cannot-run.toml states
    it (`[systems]` with a `linux` and a `windows` list of sentences); nothing when the tree has none."""
    try:
        with (tree / CANNOT_RUN_FILE).open("rb") as file:
            stated = tomllib.load(file).get("systems", {})
    except FileNotFoundError:
        stated = {}
    return {system: list(stated.get(system, [])) for system in SYSTEMS}


ZERO = "0" * 40
# The refs a push must have a whole pass for: what reaches main is gated, and develop moves without it.
GATED = ("refs/heads/main",)


def read(tree, folder=PASSED):
    """The record of `tree`, None when there is none or it is not one this script wrote."""
    try:
        record = json.loads((folder / tree).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("system") in SYSTEMS else None


def whole(tree, records, system=None):
    """Whether `tree`'s pass is whole (on `system` when given): through its bases, nothing left out by choice."""
    seen = set()
    while tree not in seen:
        seen.add(tree)
        record = records(tree)
        if record is None or record.get("left_out") or (system and record["system"] != system):
            return False
        system = record["system"]
        if record.get("base") is None:
            return True
        tree = record["base"]
    return False


def without_git_env():
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


def git(*args):
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def begin(notes=NOTES):
    notes.unlink(missing_ok=True)


def note(text, notes=NOTES):
    notes.parent.mkdir(parents=True, exist_ok=True)
    with notes.open("a", encoding="utf-8", newline="\n") as file:
        file.write(" ".join(text.split()) + "\n")


def noted(notes=NOTES):
    """The notes this run made, each once, in the order made."""
    try:
        lines = notes.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    return list(dict.fromkeys(line for line in lines if line))


SKIPPED = re.compile(r"^\s*SKIPPED: ", re.MULTILINE)
RETRIED = re.compile(r"^\s*(?:TRY \d+ (?:PASS|FAIL)|FLAKY \d+/\d+)\b", re.MULTILINE)


def from_nextest(output):
    """What a nextest run's output says it did not prove: tests that said SKIPPED, and tests that needed a retry."""
    found = []
    if skipped := len(SKIPPED.findall(output)):
        found.append(f"{skipped} lab test report(s) said SKIPPED: the hardware was absent, so they proved nothing")
    if retried := len(RETRIED.findall(output)):
        found.append(f"{retried} test attempt(s) were retries: a test passed only on a later try")
    return found


def write(tree, system, base, left, notes=None):
    PASSED.mkdir(parents=True, exist_ok=True)
    record = {"system": system, "base": None if base == "-" else base, "left_out": left,
              "cannot_run": cannot_run()[system], "notes": noted() if notes is None else notes}
    (PASSED / tree).write_bytes((json.dumps(record) + "\n").encode())
    begin()


def chain_notes(tree, records):
    """The notes of `tree`'s pass and of every pass it stands on."""
    found, seen = [], set()
    while tree not in seen and (record := records(tree)) is not None:
        seen.add(tree)
        found += [n for n in record.get("notes", []) if n not in found]
        if record.get("base") is None:
            break
        tree = record["base"]
    return found


def base(system):
    # A repository with no commit yet has no pass to stand on.
    if subprocess.run(["git", "rev-parse", "--quiet", "--verify", "HEAD"], capture_output=True).returncode != 0:
        return ""
    for commit in git("rev-list", "--first-parent", "--max-count=100", "HEAD").split():
        if whole(git("rev-parse", f"{commit}^{{tree}}"), read, system):
            return commit
    return ""


def push(lines, records, tree_of):
    """The refusals for git's pre-push `lines` to a gated ref, and what each whole tip's system could not run."""
    refused, said = [], []
    for line in lines:
        fields = line.split()
        if len(fields) != 4 or fields[1] == ZERO or fields[2] not in GATED:
            continue
        ref, tree = fields[2], tree_of(fields[1])
        record = records(tree)
        if not whole(tree, records):
            left = "; left out: " + ", ".join(record["left_out"]) if record and record.get("left_out") else ""
            refused.append(f"{ref}: no whole gate pass for its tree (`mise run gate`){left}")
        else:
            said.append(f"{ref}: passed on {record['system']}; not run there: {', '.join(record['cannot_run'])}")
            said.extend(f"{ref}: the pass records: {text}" for text in chain_notes(tree, records))
    return refused, said


def self_test():
    full = {"system": "linux", "base": None, "left_out": [], "cannot_run": []}
    records = {
        "full": full,
        "chained": {**full, "base": "full"},
        "on-a-gap": {**full, "base": "gap"},
        "gap": {**full, "left_out": ["profile ci"]},
        "on-nothing": {**full, "base": "missing"},
        "on-windows": {**full, "system": "windows", "base": "full"},
        "loop-a": {**full, "base": "loop-b"},
        "loop-b": {**full, "base": "loop-a"},
    }
    cases = {
        "a full pass is whole": whole("full", records.get),
        "one standing on a full pass is whole": whole("chained", records.get),
        "one standing on a gap is not": not whole("on-a-gap", records.get),
        "one left out by choice is not": not whole("gap", records.get),
        "one standing on no record is not": not whole("on-nothing", records.get),
        "one standing on another system's pass is not": not whole("on-windows", records.get),
        "a loop of bases is not": not whole("loop-a", records.get),
        "another system's pass is no base here": not whole("full", records.get, "windows"),
        "no record is not": not whole("none", records.get),
    }
    trees = {"1" * 40: "chained", "2" * 40: "gap", "3" * 40: "none"}.get
    refused, said = push([f"refs/heads/main {'1' * 40} refs/heads/main {ZERO}"], records.get, trees)
    cases["a push of main whose tip passed whole goes, and says where"] = not refused and len(said) == 1
    refused, said = push([f"refs/heads/main {'2' * 40} refs/heads/main {ZERO}"], records.get, trees)
    cases["a push of main whose tip did not pass whole is refused"] = (
        len(refused) == 1 and refused[0].startswith("refs/heads/main") and "profile ci" in refused[0] and not said)
    refused, said = push([f"HEAD {'3' * 40} refs/heads/main {ZERO}"], records.get, trees)
    cases["a push to main from any local ref is checked"] = len(refused) == 1
    refused, said = push([f"refs/heads/develop {'3' * 40} refs/heads/develop {ZERO}", f"refs/heads/main {'3' * 40} refs/heads/topic {ZERO}",
                          f"(delete) {ZERO} refs/heads/main {'3' * 40}"], records.get, trees)
    cases["a push of develop or another branch, or a deletion, asks for no pass"] = not refused and not said
    cases["a nextest run's SKIPPED lines and retries are named"] = len(from_nextest(
        "        SKIPPED: no encoder\n  SKIPPED: no gpu\n     FLAKY 2/3 [ 0.2s] media a::b\n  TRY 2 PASS x\nPASS [ 1s] y\n")) == 2
    cases["a run with neither says nothing"] = from_nextest("        PASS [ 0.1s] a::b\n  a SKIPPED word mid-line\n") == []
    noted_records = {
        "tip": {**full, "base": "under", "notes": ["private terms not read"]},
        "under": {**full, "notes": ["1 lab test report(s) said SKIPPED"]},
    }
    cases["a pass says what it and the pass it stands on did not prove"] = chain_notes("tip", noted_records.get) == [
        "private terms not read", "1 lab test report(s) said SKIPPED"]
    refused, said = push([f"refs/heads/main {'4' * 40} refs/heads/main {ZERO}"], noted_records.get, {"4" * 40: "tip"}.get)
    cases["a push of main says each note of the pass beside it"] = not refused and any("private terms not read" in line for line in said)
    with tempfile.TemporaryDirectory() as scratch:
        mine = Path(scratch) / "build" / "gate" / "notes"
        note("private  terms\nnot read", mine)
        note("private terms not read", mine)
        cases["a note is one line and said once"] = noted(mine) == ["private terms not read"]
        begin(mine)
        cases["a new run drops the notes of the last"] = noted(mine) == []
    with tempfile.TemporaryDirectory() as scratch:
        (Path(scratch) / CANNOT_RUN_FILE).parent.mkdir(parents=True)
        (Path(scratch) / CANNOT_RUN_FILE).write_text('[systems]\nlinux = ["a"]\n', encoding="utf-8")
        cases["a tree's file says what each system cannot run"] = cannot_run(Path(scratch)) == {"linux": ["a"], "windows": []}
        cases["a tree without one says nothing"] = cannot_run(Path(scratch) / "none") == {"linux": [], "windows": []}
        fresh, here, hooked = Path(scratch) / "fresh", Path.cwd(), Path(scratch) / "hooked"
        saved = {k: os.environ.pop(k) for k in [k for k in os.environ if k.startswith("GIT_")]}
        os.environ["GIT_DIR"] = str(Path(scratch) / "hook-git-dir")  # what a hook hands its children
        subprocess.run(["git", "init", "--quiet", str(hooked)], check=True, env=without_git_env())
        cases["a scratch repository ignores the git environment a hook sets"] = (
            (hooked / ".git").is_dir() and not (Path(scratch) / "hook-git-dir").exists())
        del os.environ["GIT_DIR"]
        subprocess.run(["git", "init", "--quiet", str(fresh)], check=True)
        os.chdir(fresh)
        try:
            cases["a repository with no commit yet has no base"] = base("linux") == ""
        except subprocess.CalledProcessError:
            cases["a repository with no commit yet has no base"] = False
        finally:
            os.chdir(here)
            os.environ.update(saved)
    wrong = [name for name, right in cases.items() if not right]
    for name in wrong:
        print(f"record self-test: wrong answer for {name}", file=sys.stderr)
    if not wrong:
        print("record self-test: every shape is answered")
    return 1 if wrong else 0


def main(args):
    sys.stdout.reconfigure(newline="\n")
    match args:
        case ["--self-test"]:
            return self_test()
        case ["begin"]:
            begin()
        case ["note", *text] if text:
            note(" ".join(text))
        case ["nextest", file]:
            for text in from_nextest(Path(file).read_text(encoding="utf-8", errors="replace")):
                note(text)
        case ["write", tree, system, base_tree, *left] if system in SYSTEMS:
            write(tree, system, base_tree, left)
        case ["base", system] if system in SYSTEMS:
            print(base(system))
        case ["push"]:
            refused, said = push(sys.stdin.read().splitlines(), read, lambda sha: git("rev-parse", f"{sha}^{{tree}}"))
            for line in said:
                print(f"gate: {line}")
            for line in refused:
                print(f"FAIL: {line}", file=sys.stderr)
            return 1 if refused else 0
        case _:
            print(__doc__)
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
