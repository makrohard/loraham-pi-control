# Contributing

Pull requests are welcome. One that meets everything below is likely to be taken as is; one
that does not may still be taken, but the chances are lower and it will take longer.

## Contents

- [Set up](#set-up)
- [Before you change code, tests or docs](#before-you-change-code-tests-or-docs)
- [Branches](#branches)
- [Commits](#commits)
- [What should be green](#what-should-be-green)
- [What a good change looks like](#what-a-good-change-looks-like)
- [Adding a stack](#adding-a-stack)

## Set up

Python 3.11 or newer, from a clone:

```bash
git clone https://github.com/makrohard/loraham-pi-control.git
cd loraham-pi-control
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[dev]' -e ./testlab
```

The gates in [What should be green](#what-should-be-green) then run from that shell.

## Before you change code, tests or docs

Read the rules for what you change first:

- **Tests:** [the test rules](tests/README.md#rules-by-area): where a test goes, what it asserts, how it stays
  deterministic and able to fail, and which rules CI checks.
- **Docs and CHANGELOG:** [the docs rules](docs/maintenance.md#docs-and-changelog).
- **House rules:** `python tools/check_houserules.py <base>..HEAD` passes before you push
  ([the check](docs/maintenance.md#policy)), every row but one: the attribution row accepts only the
  maintainer's and his release bot's commit authors, so on an outside contributor's commits it reads HARD.
  CI runs it on every pull request and on pushes to `dev` and `main`, and a HARD line fails the job:
  an outside contributor's pull request fails it, and the maintainer handles it by hand.

## Branches

- **Open your PR against `dev`**, from a topic branch rebased on `dev`; it lands as **one
  commit**. A branch named after an AI tool fails [the check](docs/maintenance.md#policy).
- The branch model: [branches and releases](docs/maintenance.md#branches-and-releases); release
  checklists and incidents: [MAINTAINING](MAINTAINING.md).

## Commits

- **One change, one commit**, and it is complete: code, its tests and the docs it changes,
  together. Its `CHANGELOG.md` lines follow
  [docs and CHANGELOG](docs/maintenance.md#docs-and-changelog). Fix-ups are squashed on the
  topic branch before it lands.
- **The subject names the change** in at most 72 characters, present tense, no prefix ritual
  (`firewall: bootstrap renders the operator scripts`, `known-working: a binary stack is told it
  has no source composition`). The body, when there is one, says why and what was measured; it
  never narrates the process.
- **No generated trailers**, no co-author lines, no ticket numbers in the subject; an AI tool's name in a
  message fails [the check](docs/maintenance.md#policy).
- **Never bench identities**: no Wi-Fi credentials, other people's callsigns or private
  addresses in a message or a diff.

## What should be green

Run these locally from the venv of [Set up](#set-up) before opening the PR. CI runs them and
more on every PR: [what CI enforces](docs/maintenance.md#what-ci-enforces).

| gate | command |
|---|---|
| unit + contract suite | `python -m pytest -q -p no:cacheprovider tests` (variants and why `python -m`: [tests/README](tests/README.md#how-to-run)). CI's test job runs the suite with `-n auto --dist loadfile` (`pytest-xdist`, a dev dependency) |
| lint, frozen ruleset | `ruff check lhpc testlab` and `ruff check tests --select F,E9` |
| unused parameters, unreachable code | `vulture --min-confidence 100 lhpc testlab demo tools tools/vulture_whitelist.py` |
| security | `bandit -q -r lhpc -lll` |
| testlab unit lane | `python -m pytest -q testlab/tests/unit` — the simulator itself; the acceptance and browser lanes are opt-in, see [testlab](docs/testlab.md) |
| docs | run inside the suite; what it pins: [maintenance](docs/maintenance.md#what-ci-does-not-enforce) |
| shipped snapshot | `lhpc deps --script` must equal `bootstrap-deps.sh` when `lhpc/core/deps.py` changed |

The suite should be fully green locally: no failures, nothing skipped on an ordinary developer
machine. Coverage is not a gate ([what CI does not
enforce](docs/maintenance.md#what-ci-does-not-enforce)); don't let it drop when you touch `lhpc/`.

## What a good change looks like

- **Tests that fail on the unfixed code.** A bug fix carries a regression test; a new capability
  tags its widest-seam happy and refusal case `@pytest.mark.contract`.
- **Docs in the same commit.** The CLI reference and the operator docs change with the code,
  by the [docs rules](docs/maintenance.md#docs-and-changelog).
- **No architecture change without a discussion first.** Open an issue; the
  [architecture](docs/architecture.md) doc is the model to argue against.
- **Short comments.** Comments say why the code is right now, in one or two lines: no history, no
  internal plan or review ids.
- **One report per author for the maintainer's audit:** what was done, which behaviour changes,
  which decisions are needed, and the code on a branch in the maintainer's GitHub account. Verify
  each audit finding against the code before acting on it; an audit fixes bugs, it does not add
  architecture.
- **Prefer deletion.** Compatibility shims, feature flags and do-nothing knobs are not taken.

## Adding a stack

[docs/adding-a-stack.md](docs/adding-a-stack.md) is the recipe; the manifest is the contract.
A new stack comes with its `docs/stacks/<stack>.md`, a row in the README's stacks table and a row
in the [release test matrix](docs/test-matrix.md).
