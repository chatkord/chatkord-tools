#!/usr/bin/env python3
"""The weekly watcher of pins.toml, the one registry of pins: fails when an image's tag names another digest than the
one pinned (the tag was rebuilt), when an action has a release later than the one pinned, when mise has, or when SQLite has (sqlite.org's download page). It reads
the registry alone, never a consumer's copy (gate/pins.py holds those equal to it). One line per finding, nothing else
when there is none. Images are asked of Docker Hub anonymously (a pull token, then the manifest's own digest header);
releases are the repositories' tags, read by `git ls-remote`.

Usage: watch.py [REGISTRY] | --self-test
"""
import json
import re
import subprocess
import sys
import tomllib
import urllib.request
from pathlib import Path

REGISTRY = Path(__file__).resolve().parents[1] / "pins.toml"
MANIFESTS = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])
RELEASE = re.compile(r"v?(\d+(?:\.\d+)*)")


def get(url, headers=None):
    """An answer's lower-cased headers and its text."""
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=30) as answer:
        return {name.lower(): value for name, value in answer.headers.items()}, answer.read().decode("utf-8")


def tags(repository):
    """The tag names of a GitHub repository (`owner/repo`)."""
    out = subprocess.run(["git", "ls-remote", "--tags", "--refs", f"https://github.com/{repository}.git"],
                         check=True, capture_output=True, text=True).stdout
    return [line.split("refs/tags/", 1)[1] for line in out.splitlines() if "refs/tags/" in line]


def release(name):
    """A release tag's numbers (`v5.6.0` is (5, 6, 0)), or None for a tag that names no release (`latest`, `v1-rc1`)."""
    match = RELEASE.fullmatch(name)
    return tuple(int(part) for part in match[1].split(".")) if match else None


def registry_digest(image, fetch):
    """The digest a Docker Hub tag names now."""
    repository, _, tag = image.rpartition(":")
    host, _, path = repository.partition("/")
    if host != "docker.io":
        sys.exit(f"FAIL: pins.toml: {image} is not on Docker Hub, the only registry watch.py asks")
    _, token = fetch(f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{path}:pull")
    headers, _ = fetch(f"https://registry-1.docker.io/v2/{path}/manifests/{tag}",
                       {"Authorization": f"Bearer {json.loads(token)['token']}", "Accept": MANIFESTS})
    return headers["docker-content-digest"].removeprefix("sha256:")


def moved_images(images, fetch):
    """A finding for each pinned image whose tag names another digest than the pin."""
    return [f"pins.toml: image {name} ({image}) names another digest now: re-pin it"
            for name, pin in images.items() for image, digest in [pin.split("@sha256:")]
            if registry_digest(image, fetch) != digest]


def later(what, pinned, names):
    """A finding when a release among `names` is later than `pinned` (a release's name, `v` or not)."""
    newest = max(((number, name) for name in names if (number := release(name))), default=None)
    have = release(pinned)
    if have is None:
        sys.exit(f"FAIL: pins.toml: {what} is pinned at {pinned}, which names no release")
    return [f"pins.toml: {what} {newest[1]} is released (pinned {pinned})"] if newest and newest[0] > have else []


def newer_actions(actions, tags_of):
    """A finding for each action whose repository has a release later than the one pinned (`commit # release`)."""
    return [finding for repository, pin in actions.items()
            for finding in later(f"action {repository}", pin.split("#", 1)[1].strip(), tags_of(repository))]


def newer_mise(mise, tags_of):
    """A finding when mise has a release later than the registry's."""
    return later("mise", mise["version"], tags_of("jdx/mise"))


def newer_sqlite(sqlite, fetch):
    """A finding when sqlite.org's download page lists a release later than the registry's (each as a `PRODUCT,VERSION,` line)."""
    _, page = fetch("https://sqlite.org/download.html")
    return later("sqlite", sqlite["version"], re.findall(r"(?m)^PRODUCT,(3\.\d+\.\d+),", page))


def watch(pins, fetch, tags_of):
    """Every finding over the registry `pins`."""
    return (moved_images(pins["images"], fetch) + newer_actions(pins["actions"], tags_of)
            + newer_mise(pins["mise"], tags_of) + newer_sqlite(pins["sqlite"], fetch))


def self_test():
    sha = "a" * 64
    other = "b" * 64
    at = "@sha256:"
    pins = {
        "images": {"rust": f"docker.io/library/rust:1.100.1-trixie{at}{sha}",
                   "debian": f"docker.io/library/debian:trixie-slim{at}{other}"},
        "actions": {"o/act": "c" * 40 + " # v5.6.0", "o/old": "d" * 40 + " # v0.7"},
        "mise": {"version": "2026.10.25"},
        "sqlite": {"version": "3.55.0"},
    }
    answers = {"rust/1.100.1-trixie": sha, "debian/trixie-slim": other}

    listed = ["3.55.0", "3.54.1"]

    def fetch(url, headers=None):
        if url == "https://sqlite.org/download.html":
            return {}, "".join(f"PRODUCT,{v},2026/sqlite-autoconf-x.tar.gz,1,{sha}\n" for v in listed)
        if url.startswith("https://auth.docker.io/token"):
            return {}, json.dumps({"token": "t"})
        assert headers["Authorization"] == "Bearer t", "the pull token is sent"
        return {"docker-content-digest": "sha256:" + answers["/".join(url.rsplit("/", 3)[-3::2])]}, ""

    def moved(url, headers=None):
        return ({"docker-content-digest": "sha256:" + other}, "") if "manifests" in url else fetch(url, headers)

    current = {"o/act": ["v5", "v5.5.0", "v5.6.0", "latest"], "o/old": ["v0.6", "v0.7"],
               "jdx/mise": ["v2026.9.1", "v2026.10.25"]}
    ahead = {"o/act": ["v5", "v5.6.0", "v6", "v6.0.0", "v7.0.0-rc1"], "o/old": ["v0.7"],
             "jdx/mise": ["v2026.10.25", "v2026.11.2"]}
    listed.append("3.56.0")
    later_sqlite = watch(pins, fetch, current.get)
    listed.remove("3.56.0")
    cases = {
        "a later SQLite is found": (later_sqlite, ["pins.toml: sqlite 3.56.0 is released (pinned 3.55.0)"]),
        "every pin at its newest is no finding": (watch(pins, fetch, current.get), []),
        "a moved tag is found": (moved_images(pins["images"], moved), [
            "pins.toml: image rust (docker.io/library/rust:1.100.1-trixie) names another digest now: re-pin it"]),
        "a later action and a later mise are found, a candidate and a moving major are not the newest": (
            watch(pins, fetch, ahead.get),
            ["pins.toml: action o/act v6.0.0 is released (pinned v5.6.0)",
             "pins.toml: mise v2026.11.2 is released (pinned 2026.10.25)"]),
        "a release is read with or without its v, and a tag naming none is not one": (
            [release("v5.6.0"), release("2026.10.25"), release("latest"), release("v1.0.0-rc1")],
            [(5, 6, 0), (2026, 10, 25), None, None]),
    }
    wrong = [name for name, (got, want) in cases.items() if got != want]
    for name in wrong:
        print(f"watch self-test: wrong answer for {name}", file=sys.stderr)
    if not wrong:
        print("watch self-test: every watch is answered")
    return 1 if wrong else 0


def main(args):
    match args:
        case ["--self-test"]:
            return self_test()
        case [] | [_]:
            pins = tomllib.loads(Path(args[0] if args else REGISTRY).read_text(encoding="utf-8"))
            findings = watch(pins, get, tags)
            for finding in findings:
                print(finding)
            return 1 if findings else 0
        case _:
            print(__doc__)
            return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
