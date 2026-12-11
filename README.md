# Chatkord tools

The build and gate tooling every Chatkord repository runs on its own tree: the privacy guard, the build budget, the
record of a gate pass, the checks the git hooks run, and the lint table and Rust toolchain every workspace restates.

| Path | What |
|---|---|
| `privacy/` | The privacy guard (`run.sh` launches it, `guard.py` holds its rules) and the shapes in `.gitleaks.toml` |
| `cargo/` | The build budget: `budget.py`, `run.sh` and `guarded.sh` run a command under it, `rustc.sh` is cargo's wrapper |
| `gate/` | The shared tasks (`tasks.toml`) and the stages they run over any tree (the pins, hooks, formatting, links, lints, cargo-deny), the record of a pass (`record.py`, `pushed.sh`), the weekly watch of `pins.toml` (`watch.py`: a moved image digest, a later action, mise or SQLite) and the checks' self-tests (`rules.sh`) |
| `hooks/` | The commit-message hook and the agents' edit hook |
| `find-python.sh`, `check_commit_msg.py`, `stamp.sh` | The Python floor every script sources, the commit subject's rule, and a recipe's one digest (each file's name and bytes, then its words) every build stamp and builder image is named by |
| `pins.toml` | Every pin of every repository, once (`gate/pins.py` holds each consumer to it) |
| `Cargo.toml`, `clippy.toml`, `rustfmt.toml`, `rust-toolchain.toml` | The lint table (`[workspace.lints]`, no packages), the base clippy settings, the formatting and the Rust toolchain |

## How a repository takes it

Each Chatkord repository (`chatkord`, `chatkord-server`, `chatkord-protocol`) adds this one as a git submodule at
`tools/`, pinned to a commit, as an app adds the protocol at `protocol/`. A change lands here first, gated; a
repository moves its pin when it adopts the change, and a lint table or toolchain change edits that repository's own
copies in the same commit (its `gate:lints` refuses otherwise). Its `develop` may pin this one's `develop`; its `main`
pins a commit on this one's `main`, which passed the full gate.

Each repository keeps its own pin and initialises each submodule by its path, never recursively
(`git submodule update --init -- protocol tools`, CI's `submodules: true`): an app never checks out or reads the
protocol's own `tools/`, so the protocol and each app move their pins of this repository independently.

A repository runs the scripts as `tools/...` from its own root: they work on the tree they are started in and find
their own files beside themselves. `cargo/budget.py` reads what a tree needs beyond its defaults from that tree's
`scripts/gate/budget.toml`, and `gate/record.py` what a gate cannot run from its `scripts/gate/cannot-run.toml`.

The tasks every repository runs are `gate/tasks.toml`'s, written once here: a repository's `mise.toml` sets
`[vars] tools = "tools"` (and `deny_prepare`, a script that makes a lock cargo-deny reads, where it has one) and
includes `tools/gate/tasks.toml` before its own tasks file, which names its `gate:fast` and `gate` and holds only stages
of its own. `gate:pinned` checks every submodule `.gitmodules` names is its pinned commit, unchanged.

## The gate

`mise install` installs every tool at the version `mise.toml` pins, and `mise run hooks` installs the git hooks.

- `mise run gate:fast` before every commit: the hooks, the privacy guard on this tree, links, the lint table, and the
  self-tests of the budget, the record, the lints, the clippy settings, the pins' watch, the cited headings and
  the commit message rule, and the tooling as code (`gate/tooling.sh`: shellcheck over the shell scripts, actionlint
  and zizmor over the workflows, `gate/pins.py` for every pin named as `pins.toml` says). It builds nothing.
- `mise run gate` on demand, and before anything reaches `main`: the fast checks, then a pass on a clean tree
  recorded (`build/gate/passed/`); the pre-push hook refuses a push to `main` whose tip has none. A pass records what
  it ran short of without leaving it out by choice (the private terms not read, the lab tests that said `SKIPPED`, the
  tests that passed only on a retry); a push to `main` says each beside the pass.

CI runs `mise run gate` on Linux and Windows for every pull request. `.github/rulesets/` is what GitHub enforces: `main`
changes only by a merge commit of a pull request both gate jobs passed, and neither `main` nor `develop` is ever
rewritten or deleted. The privacy job reads the private terms from the organisation secret `PRIVACY_TERMS`.

## Privacy guard

A repository that takes these tools reads the same to anyone running any Chatkord server, so nothing in it names a real
host, address, account, device or personal path, and no secret is in it. `privacy/run.sh` runs the guard on the tree it
is started in, from the gate, the git hooks, and an agent's edit hook; a finding prints `file:line: rule`, never the
matched text.

- gitleaks applies its own secret rules and the shapes in `.gitleaks.toml`.
- `privacy/guard.py` adds what a pattern cannot say: an id standing in by `0`, `-1` or a bare number (an unknown id is
  an absent field, and a test fixture names its ids, `const ADA: &str = "ada"`), a test skipped without saying so, a
  name only a private network resolves, and a file that is not text.
- Private terms (the names to keep out) are read at run time, never written to a file: the list items under
  `## Private terms` of `LAB.local.md`, looked up in the tree's root and else in `../chatkord-dev/`, or the
  `PRIVACY_TERMS` environment variable, which CI sets from a secret. With neither, the run says the terms did not run;
  in CI it fails unless the workflow says the secret cannot be had (a fork's pull request, or a job it is kept from).
- `inline-allow`: a line that carries gitleaks' own allow marker is refused wherever it is, since it would skip every
  shape and term. `CHANGELOG.md` is read with every link's target blanked (release-please writes the repository's own
  URL there), its words in full.
- `privacy/run.sh --range A..B` reads every commit's message, file names (the deleted and renamed ones too) and what it
  writes into each file, a line a later commit took away included; CI runs it on each pull request, in the job that
  holds the private terms. `--pushed`, the pre-push hook's (`gate/pushed.sh`), reads every commit a push sends.
- A private term that is not a valid pattern stops the run, named by its number and never echoed.
- The shapes are this repository's alone. A repository that runs the guard adds only allowances, each with its
  one-line reason: for the shapes in its `scripts/privacy/allow.gitleaks.toml` (top-level `[[allowlists]]`,
  `targetRules` naming a shape), joined to `.gitleaks.toml` at run time; for the script's own rules in its
  `scripts/privacy/allow.txt` (a stale one fails).

## Licence

[MIT](LICENSE-MIT) or [Apache-2.0](LICENSE-APACHE), at your option. A contribution is made under the same terms.
