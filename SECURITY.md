# Security

## Reporting a vulnerability

Report it privately through this repository's **Security** tab ("Report a vulnerability"), never in a public issue,
pull request or discussion. Say what an attacker can reach, how, and what they gain, with the smallest steps that
show it.

You will get an answer within a week. A fix is made in private, released, and then the advisory is published with
your name unless you ask otherwise.

## Scope

This repository holds the scripts every Chatkord repository runs on its own tree: the privacy guard, the build budget,
the gate's record of a pass and the checks the git hooks run. A report that lets a commit past the privacy guard
with what it should refuse, or that gets a script to run what the tree it checks did not ask, is in scope. How each app
defends the rest is its own repository's.

## Supported versions

There are no releases: a repository pins a commit. A fix lands on `main` as a new commit, which each repository
moves its pin to; an older commit is not patched.
