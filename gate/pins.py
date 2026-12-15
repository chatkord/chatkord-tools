"""Every pin is named once, in chatkord-tools' pins.toml, and everywhere else only as it says: an action's commit, an
image's digest, a tool's version, the mise a builder carries. `check` fails for each consumer in the tree that names a
pin another way, or one the registry lacks; `write` makes the consumers say what the registry says. The watcher reads
the same file (`list`), so a pin has one owner and no second copy to forget.

Usage: pins.py check [ROOT] | write [ROOT] | list KIND | --self-test
"""
import re
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from pathlib import Path

REGISTRY = Path(__file__).resolve().parents[1] / "pins.toml"
# Other repositories' files, read by their own gate.
SKIP = ("tools/", "protocol/")
USES = re.compile(r"(?m)^(\s*(?:-\s*)?uses:\s*)([\w.-]+/[\w.-]+)((?:/[\w./-]+)?)@([0-9a-f]{40})([ \t]*#[ \t]*\S+)?")
IMAGE = re.compile(r"((?:docker\.io|ghcr\.io)/[\w./-]+:[\w.-]+)@sha256:([0-9a-f]{64})")
MISE_ARG = re.compile(r"(?m)^(ARG MISE_VERSION=)(\S+)$|^(ARG MISE_SHA256=)(\S+)$")
MIN_VERSION = re.compile(r'(?m)^(min_version\s*=\s*")([^"]+)(")')
MISE_ACTION = "jdx/mise-action"
MISE_INPUT = re.compile(r'^(\s*version:[ \t]*)(["\']?)([^"\'\s#]*)(["\']?)')
SQLITE_VERSION = re.compile(r"^3\.\d+\.\d+$")
SQLITE_SOURCE = re.compile(r"sqlite-autoconf-(\d+)")
SQLITE_ASSIGN = re.compile(r"(?mi)^(\s*(?:export\s+)?sqlite_version\s*[=:]\s*[\"']?)(\d+\.\d+\.\d+)")
SQLITE_SHA3 = re.compile(r"(?i)\bsqlite\b[^\n]*?\b([0-9a-f]{64})\b")
TOOL = re.compile(r'(?m)^(\s*)"([\w:./-]+)"(\s*=\s*)(?:"([^"]+)"|\{[^}\n]*?\bversion\s*=\s*"([^"]+)")')


@dataclass(frozen=True)
class Finding:
    path: str
    line: int
    what: str
    start: int
    end: int
    want: str | None  # None: the registry has no such pin

    def __str__(self):
        return f"{self.path}:{self.line}: {self.what}"


def source_number(version):
    """The number sqlite.org names a release's source by: 3.55.0 is 3550000."""
    major, minor, patch = (int(part) for part in version.split("."))
    return f"{major}{minor:02d}{patch:02d}00"


def registry_findings(pins):
    """What is wrong with the registry's own `[sqlite]` table: a version or checksum that is no such thing."""
    sqlite = pins["sqlite"]
    found = []
    if not SQLITE_VERSION.fullmatch(sqlite["version"]):
        found.append(Finding("pins.toml", 1, "sqlite version is not 3.MINOR.PATCH", 0, 0, None))
    if not (isinstance(sqlite["year"], int) and 2000 <= sqlite["year"] <= 2999):
        found.append(Finding("pins.toml", 1, "sqlite year is not a year", 0, 0, None))
    if not re.fullmatch(r"[0-9a-f]{64}", sqlite["sha3_256"]):
        found.append(Finding("pins.toml", 1, "sqlite sha3_256 is not 64 lower-case hex digits", 0, 0, None))
    return found


def registry(path=REGISTRY):
    return tomllib.loads(path.read_text(encoding="utf-8"))


def tracked(root):
    names = subprocess.run(["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True, text=True).stdout
    return [n for n in names.split("\0") if n and not n.startswith(SKIP) and n != "pins.toml" and (Path(root) / n).is_file()]


def line_of(text, index):
    return text.count("\n", 0, index) + 1


def scan_text(name, text, pins):
    found = []
    images = {full.split("@")[0]: full for full in pins["images"].values()}

    def add(index, end, what, want):
        found.append(Finding(name, line_of(text, index), what, index, end, want))

    for m in USES.finditer(text):
        repo = m[2]
        want = pins["actions"].get(repo)
        if repo == MISE_ACTION and not m[3]:
            found += mise_step_findings(name, text, m, pins)
        if want is None:
            add(m.start(4), m.end(), f"action {repo} is not in the registry", None)
        elif f"{m[4]}{m[5] or ''}".split("#")[0].strip() != want.split("#")[0].strip() or (m[5] or "").strip() != "#" + want.split("#")[1]:
            add(m.start(4), m.end(), f"action {repo} is not as the registry pins it", want)
    for m in IMAGE.finditer(text):
        full = m[0]
        if full in images.values():
            continue
        want = images.get(m[1])
        add(m.start(), m.end(), f"image {m[1]} is " + ("not the digest the registry pins" if want else "not in the registry"), want)
    sqlite = pins["sqlite"]
    if SQLITE_VERSION.fullmatch(sqlite["version"]):
        for m in SQLITE_SOURCE.finditer(text):
            if m[1] != source_number(sqlite["version"]):
                add(m.start(1), m.end(1), "sqlite source is not the registry's release", source_number(sqlite["version"]))
    for m in SQLITE_ASSIGN.finditer(text):
        if m[2] != sqlite["version"]:
            add(m.start(2), m.end(2), "sqlite version is not the registry's", sqlite["version"])
    for m in SQLITE_SHA3.finditer(text):
        if m[1] != sqlite["sha3_256"]:
            add(m.start(1), m.end(1), "sqlite checksum is not the registry's", sqlite["sha3_256"])
    if name.endswith(("Containerfile", "Dockerfile")):
        for m in MISE_ARG.finditer(text):
            key, value, which = (("version", m[2], m.start(2)) if m[1] else ("sha256", m[4], m.start(4)))
            if value != pins["mise"][key]:
                add(which, which + len(value), f"mise {key} is not the registry's", pins["mise"][key])
    if name.endswith("mise.toml"):
        for m in MIN_VERSION.finditer(text):
            if m[2] != pins["mise"]["version"]:
                add(m.start(2), m.end(2), "min_version is not the registry's mise", pins["mise"]["version"])
        in_tools = False
        offset = 0
        for raw in text.splitlines(keepends=True):
            if raw.startswith("["):
                in_tools = raw.strip() == "[tools]"
            elif in_tools and (m := TOOL.match(raw)):
                version = m[4] or m[5]
                start = offset + (m.start(4) if m[4] else m.start(5))
                want = pins["tools"].get(m[2])
                if want is None:
                    add(offset, offset + len(raw), f"tool {m[2]} is not in the registry", None)
                elif version != want:
                    add(start, start + len(version), f"tool {m[2]} is {version}, the registry pins {want}", want)
            offset += len(raw)
    return found


def mise_step_findings(name, text, m, pins):
    """The `version` the mise action is given in the step its `uses:` match opens: without it the action reuses a cached mise older than a tree's `min_version`."""
    want = f'"{pins["mise"]["version"]}"'
    line_start = text.rfind("\n", 0, m.start(2)) + 1
    column = text.index("uses:", line_start) - line_start
    cursor = text.find("\n", m.end())
    cursor = len(text) if cursor < 0 else cursor + 1
    insert = cursor
    with_line = None
    while cursor < len(text):
        end = text.find("\n", cursor)
        end = len(text) if end < 0 else end + 1
        line = text[cursor:end]
        indent = len(line) - len(line.lstrip())
        if line.strip() and (indent < column or (indent == column and line.lstrip().startswith("-"))):
            break
        if line.strip() and not line.lstrip().startswith("#"):
            if indent == column and line.strip() == "with:":
                with_line = (cursor, end)
            elif with_line and indent > column and (v := MISE_INPUT.match(line)):
                span = (cursor + v.start(2), cursor + v.end(4))
                if text[span[0]:span[1]] == want:
                    return []
                return [Finding(name, line_of(text, cursor), f"mise action version is {v[3]}, the registry pins {pins['mise']['version']}", span[0], span[1], want)]
            if with_line is None:
                insert = end
        cursor = end
    pad = " " * column
    line = line_of(text, m.start())
    if with_line:
        return [Finding(name, line, "mise action has no version", with_line[1], with_line[1], f'{pad}  version: {want}\n')]
    if not text[insert - 1:insert] == "\n":
        return []
    return [Finding(name, line, "mise action has no version", insert, insert, f'{pad}with:\n{pad}  version: {want}\n')]


def check(root, pins):
    found = registry_findings(pins)
    for name in tracked(root):
        try:
            text = (Path(root) / name).read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        found += scan_text(name, text, pins)
    return found


def write(root, pins):
    """Makes every consumer say what the registry says; those the registry lacks are left, and returned."""
    left = []
    by_file = {}
    for finding in check(root, pins):
        (by_file.setdefault(finding.path, []).append(finding) if finding.want is not None else left.append(finding))
    for name, findings in by_file.items():
        path = Path(root) / name
        text = path.read_text(encoding="utf-8")
        for f in sorted(findings, key=lambda f: -f.start):
            # An action's finding spans its commit and release comment, which the registry's value replaces whole.
            text = text[:f.start] + f.want + text[f.end:]
        path.write_text(text, encoding="utf-8", newline="\n")
    return left


def self_test():
    SRC = "sqlite-auto" + "conf-"  # the registry's own check reads this file too
    AT = "@"  # a name before it would read as an address to the privacy guard
    mise_use = f"jdx/mise-action{AT}{'a' * 40} # v5"
    MISE_RIGHT = (f"steps:\n  - uses: {mise_use}\n    with:\n      cache: false\n      version: \"2026.10.25\"\n  - run: x\n"
                  f"  - uses: {mise_use}\n    with:\n      version: \"2026.10.25\"\n")
    MISE_WRONG = (f"steps:\n  - uses: {mise_use}\n    with:\n      version: \"2026.9.1\"\n"
                  f"  - uses: {mise_use}\n    with:\n      cache: false\n  - run: x\n"
                  f"  - uses: {mise_use}\n  - run: y\n")
    pins = {"actions": {"o/act": "a" * 40 + " # v1.0.0", "jdx/mise-action": "a" * 40 + " # v5"},
            "images": {"base": "docker.io/library/rust:1-trixie" + AT + "sha256:" + "b" * 64},
            "mise": {"version": "2026.10.25", "sha256": "c" * 64},
            "tools": {"aqua:x/y": "1.2.3", "cargo:z": "0.1.0"},
            "sqlite": {"version": "3.55.0", "year": 2026, "sha3_256": "d" * 64}}
    right = {
        ".github/workflows/a.yml": f"steps:\n  - uses: o/act{AT}{'a' * 40} # v1.0.0\n  - uses: o/act/sub{AT}{'a' * 40} # v1.0.0\n",
        ".github/workflows/m.yml": MISE_RIGHT,
        "Containerfile": f"FROM docker.io/library/rust:1-trixie{AT}sha256:{'b' * 64} AS base\nARG MISE_VERSION=2026.10.25\nARG MISE_SHA256={'c' * 64}\n",
        "mise.toml": 'min_version = "2026.10.25"\n[tools]\n"aqua:x/y" = "1.2.3"\n"cargo:z" = { version = "0.1.0", os = ["linux"] }\n',
        "scripts/s.sh": f"IMAGE=docker.io/library/rust:1-trixie{AT}sha256:{'b' * 64}\n",
        "scripts/q.sh": f"SQLITE_VERSION=3.55.0\nf={SRC}3550000.tar.gz\n# sqlite {'d' * 64}\n",
    }
    wrong_files = {
        ".github/workflows/a.yml": f"steps:\n  - uses: o/act{AT}{'d' * 40} # v0.9\n  - uses: o/other{AT}{'d' * 40} # v1\n",
        ".github/workflows/m.yml": MISE_WRONG,
        "Containerfile": f"FROM docker.io/library/rust:1-trixie{AT}sha256:{'e' * 64} AS base\nARG MISE_VERSION=2026.9.1\nARG MISE_SHA256={'f' * 64}\n",
        "mise.toml": 'min_version = "2026.9.1"\n[tools]\n"aqua:x/y" = "1.2.0"\n"cargo:z" = { version = "0.0.9", os = ["linux"] }\n"cargo:w" = "1"\n',
        "scripts/s.sh": f"IMAGE=docker.io/library/debian:12{AT}sha256:{'e' * 64}\nIMAGE2=docker.io/library/rust:1-trixie{AT}sha256:{'e' * 64}\n",
        "scripts/q.sh": f"SQLITE_VERSION=3.54.1\nf={SRC}3540100.tar.gz\n# sqlite {'e' * 64}\n",
    }
    cases = {}

    def tree(files):
        scratch = tempfile.TemporaryDirectory()
        root = Path(scratch.name)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        for name, text in files.items():
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text(text, encoding="utf-8")
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        return scratch, root

    scratch, root = tree(right)
    with scratch:
        cases["a tree that names every pin as the registry does passes"] = check(root, pins) == []
    scratch, root = tree(wrong_files)
    with scratch:
        found = check(root, pins)
        said = " | ".join(str(f) for f in found)
        cases["a wrong action commit is named"] = "a.yml:2: action o/act is not as" in said
        cases["an action the registry lacks is named"] = "o/other is not in the registry" in said
        cases["an image on another digest is named, wherever it is restated"] = said.count("image docker.io/library/rust:1-trixie is not the digest") == 2
        cases["an image the registry lacks is named"] = "docker.io/library/debian:12 is not in the registry" in said
        cases["a mise version, its checksum and its floor are named"] = "mise version is not" in said and "mise sha256 is not" in said and "min_version is not" in said
        cases["a tool on another version, and one the registry lacks, are named"] = "aqua:x/y is 1.2.0" in said and "cargo:z is 0.0.9" in said and "cargo:w is not in the registry" in said
        cases["a sqlite version, source name and checksum on another release are named"] = (
            "q.sh:1: sqlite version is not" in said and "q.sh:2: sqlite source is not" in said and "q.sh:3: sqlite checksum is not" in said)
        mise_said = [str(f) for f in found if f.path.endswith("m.yml")]
        cases["a mise action on another version, with no version and with no with are named"] = (
            len(mise_said) == 3 and "m.yml:4: mise action version is 2026.9.1" in mise_said[0]
            and "m.yml:5: mise action has no version" in mise_said[1] and "m.yml:9: mise action has no version" in mise_said[2])
        left = write(root, pins)
        after = check(root, pins)
        cases["write makes the consumers say what the registry says, and leaves what it lacks"] = (
            {f.what for f in after} == {f.what for f in left} and len(left) == 3 and (root / "scripts/q.sh").read_text(encoding="utf-8") == right["scripts/q.sh"] and all("not in the registry" in f.what for f in after))
        cases["write sets the mise action's version, inserting its line and its with"] = (root / ".github/workflows/m.yml").read_text(encoding="utf-8").count('version: "2026.10.25"') == 3
        cases["a rewritten action line keeps its release comment"] = f"o/act{AT}{'a' * 40} # v1.0.0\n" in (root / ".github/workflows/a.yml").read_text(encoding="utf-8")
    cases["a registry sqlite table that is no version or checksum is named"] = (
        [f.what for f in registry_findings({"sqlite": {"version": "3.5", "year": "x", "sha3_256": "xyz"}})]
        == ["sqlite version is not 3.MINOR.PATCH", "sqlite year is not a year", "sqlite sha3_256 is not 64 lower-case hex digits"]
        and registry_findings(pins) == [])
    wrong = [name for name, ok in cases.items() if not ok]
    for name in wrong:
        print(f"pins self-test: wrong answer for {name}", file=sys.stderr)
    if not wrong:
        print("pins self-test: every shape is answered")
    return 1 if wrong else 0


def main(args):
    match args:
        case ["--self-test"]:
            return self_test()
        case ["list", kind]:
            for key, value in registry()[kind].items():
                print(key, value)
            return 0
        case [("check" | "write") as mode, *rest] if len(rest) <= 1:
            root = Path(rest[0]) if rest else Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], check=True, capture_output=True, text=True).stdout.strip())
            pins = registry()
            if mode == "write":
                found = write(root, pins)
            else:
                found = check(root, pins)
            for f in found:
                print(f"FAIL: {f}", file=sys.stderr)
            return 1 if found else 0
        case _:
            print(__doc__)
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
