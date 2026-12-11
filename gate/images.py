#!/usr/bin/env python3
"""Fails when a base image a Dockerfile pins by digest (`FROM <image>:<tag>@sha256:<digest>`) names another digest
now: the tag was rebuilt, so the pin is re-made. Each file named is read; a finding prints as one line and nothing
else when there is none. Only Docker Hub is asked, anonymously: a pull token, then the manifest's own digest header.
A repository runs it weekly over each file it builds an image from.

Usage: images.py FILE... | --self-test
"""
import json
import re
import sys
import urllib.request

MANIFESTS = ", ".join([
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
])


def get(url, headers=None):
    """An answer's lower-cased headers and its text."""
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=30) as answer:
        return {name.lower(): value for name, value in answer.headers.items()}, answer.read().decode("utf-8")


def base_images(dockerfile):
    """Each `FROM <image>:<tag>@sha256:<digest>` of the file: (image with its tag, digest)."""
    return re.findall(r"^FROM (\S+?)@sha256:([0-9a-f]{64})", dockerfile, re.MULTILINE)


def registry_digest(image, fetch, name):
    """The digest a Docker Hub tag names now; `name` is the file the image is read from, for a refusal."""
    repository, _, tag = image.rpartition(":")
    host, _, path = repository.partition("/")
    if host != "docker.io":
        sys.exit(f"FAIL: {name}: {image} is not on Docker Hub, the only registry images.py asks")
    _, token = fetch(f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{path}:pull")
    headers, _ = fetch(f"https://registry-1.docker.io/v2/{path}/manifests/{tag}",
                       {"Authorization": f"Bearer {json.loads(token)['token']}", "Accept": MANIFESTS})
    return headers["docker-content-digest"].removeprefix("sha256:")


def moved_images(name, dockerfile, fetch):
    """A finding for each base image of `dockerfile` (read from `name`) whose tag names another digest than the pin."""
    return [f"{name}: {image} names another digest now: re-pin it"
            for image, digest in base_images(dockerfile) if registry_digest(image, fetch, name) != digest]


def self_test():
    sha = "a" * 64
    other = "b" * 64
    pin = "@sha256:"
    dockerfile = (f"FROM docker.io/library/rust:1.100.1-trixie{pin}{sha} AS base\n"
                  f"FROM base AS build\n"
                  f"FROM docker.io/library/debian:trixie-slim{pin}{other} AS runtime\nFROM runtime\n")
    answers = {"rust/1.100.1-trixie": sha, "debian/trixie-slim": other}

    def fetch(url, headers=None):
        if url.startswith("https://auth.docker.io/token"):
            return {}, json.dumps({"token": "t"})
        assert headers["Authorization"] == "Bearer t", "the pull token is sent"
        return {"docker-content-digest": "sha256:" + answers["/".join(url.rsplit("/", 3)[-3::2])]}, ""

    moved = lambda url, headers=None: ({"docker-content-digest": "sha256:" + other}, "") if "manifests" in url \
        else fetch(url, headers)
    cases = {
        "both images are read, a stage is not one": (base_images(dockerfile), [
            ("docker.io/library/rust:1.100.1-trixie", sha), ("docker.io/library/debian:trixie-slim", other)]),
        "an image at its digest is no finding": (moved_images("Dockerfile", dockerfile, fetch), []),
        "a moved tag is found": (moved_images("Dockerfile", dockerfile, moved),
                                 ["Dockerfile: docker.io/library/rust:1.100.1-trixie names another digest now: re-pin it"]),
    }
    wrong = [name for name, (got, want) in cases.items() if got != want]
    for name in wrong:
        print(f"images self-test: wrong answer for {name}")
    if not wrong:
        print("images self-test: every watch is answered")
    return 1 if wrong else 0


def main(files):
    findings = []
    for name in files:
        with open(name, encoding="utf-8") as dockerfile:
            findings += moved_images(name, dockerfile.read(), get)
    for finding in findings:
        print(finding)
    return 1 if findings else 0


if __name__ == "__main__":
    args = sys.argv[1:]
    sys.exit(self_test() if args == ["--self-test"] else main(args) if args else print(__doc__) or 2)
