# LHPC maintenance

What CI enforces, the docs and CHANGELOG rules, branches and releases, the pin-bump recipe, and the
gotchas on a Pi. Open work: [backlog.md](backlog.md); the release-matrix procedure:
[test-matrix.md](test-matrix.md).

## Contents

- [What CI enforces](#what-ci-enforces)
- [What CI does not enforce](#what-ci-does-not-enforce)
- [Policy](#policy)
- [Docs and CHANGELOG](#docs-and-changelog)
- [Branches and releases](#branches-and-releases)
- [Moving a pin](#moving-a-pin)
- [Dependencies and platform](#dependencies-and-platform)
- [Security posture](#security-posture)
- [Running on a Pi](#running-on-a-pi)

## What CI enforces

`.github/workflows/ci.yml`, on pushes to `main` and `dev`, on pull requests and on dispatch:

- `test`, on Python 3.11/3.12/3.13:
  - `compileall lhpc` and `bash -n` on each of `install.sh`, `uninstall.sh` and `bootstrap-deps.sh`. `bootstrap-deps.sh`
    is the committed `lhpc deps --script` snapshot for the pre-clone moment; the suite fails when it
    differs from the generator (`tests/install/test_bootstrap_deps.py`).
  - `requirements.txt` is complete: a clean venv installs from the lock alone, hash-checked, then
    `pip check`, the web app import and `lhpc --version`
  - `ruff check lhpc testlab` (the frozen ruleset) and `ruff check tests --select F,E9`
  - `vulture --min-confidence 100 lhpc testlab demo tools tools/vulture_whitelist.py`: Fails on unused
    parameters and unreachable code reported at 100% confidence. Whitelisted names are ignored throughout the
    scan; a name kept on purpose goes in the whitelist with its reason
  - on the 3.11 leg only: the house-rules check over the pushed range ([Policy](#policy))
  - `python -m pytest -q -rfEs -n auto --dist loadfile --cov=lhpc --cov-branch`: the whole suite in
    parallel processes, no `-m` lane; branch
    coverage in the log, a `coverage.xml` artifact per Python version and the total in the job
    summary
  - `bandit -q -r lhpc -lll` (high severity) and `pip-audit` of `requirements.txt` (the
    versions a box installs), also after a test failure
  - on the 3.11 leg only: `pip-audit` of the stacks' version lists (`lhpc/data/*-constraints.txt`), which only
    warns on the run and never fails it
- `guards`, on Python 3.13, names the two suite guards that also run inside `test`:
  - a fake that `monkeypatch.setattr` puts over an LHPC function or method is checked at every call
    against the real signature (`tests/conftest.py`, `tests/repo/test_fake_signatures.py`);
  - the thirteen systemd unit templates render to the hashes in `tests/data/unit-templates.sha256`; every
    current digest is in the append-only history `tests/data/unit-templates-released.sha256`, and the
    other releases' units (`updater_units._COMPATIBLE_EDITS`, each variant marked `released` or `staged`)
    render to `tests/data/unit-templates-compatible.sha256`, which always holds the 0.12.0/0.12.1 units
    (`tests/host/test_unit_templates_frozen.py`; the procedure: *Changing a unit* below).
- `pin-validation`: every pinned source has a rule in the release bot's policy, and every pin is
  an ancestor of its live branch with its referenced scripts present; the manifest's preset defaults
  match the pinned daemon's presets, the pinned Reticulum interface accepts every daemon section LHPC
  renders, and LHPC's node RPC client speaks a pinned `rnsd`
- `meshcore-host`: LHPC's own tests for `lhpc/data/meshcore_host` (not collected by `python -m pytest -q`)
  and the MeshCore RF-log decoder, against the manifest-pinned openHop core installed unmodified
- `rfdecode-meshtastic`, `rfdecode-reticulum`: the other two RF-log decoders against the
  manifest-pinned `meshtastic` package and Reticulum/LXMF/driver checkouts

`.github/workflows/testlab.yml`, on the same events: the `testlab` job runs the lab lanes on an
aarch64 runner (`testlab-x86` runs them on x86_64 outside release runs, not a required check:
[testlab.md](testlab.md#the-x86-leg)); `release-verify`, the release lane, on pushes to `main` and on
dispatch with `release_verify=true` only
([testlab.md](testlab.md#running-the-verification-lanes)); `slow-build`, on the same triggers
and only after `testlab` passed, is the slow-target build row below; `release-verify-x86` runs
`release-verify`'s steps on x86_64, only on dispatch with `pc_verify=true`, in a run of its own
([testlab.md](testlab.md#the-x86-leg)); `lighthouse` and `lighthouse-merge`, on `release-verify`'s
triggers, compare the listed console pages' Lighthouse scores with their recorded rows
([testlab.md](testlab.md#lighthouse-release-check)). On a `cons/*` branch (run by
dispatch only), a newer run of `ci`, `testlab` or `pages` cancels that branch's older run of it (a PC check only an
older PC check); nothing else is cancelled.

`.github/workflows/lane-b.yml`, on a push to a `cons/lane-b-run-*` branch, not a required check: a fresh
Raspberry Pi OS Lite guest in QEMU on the arm64 runner installs the pushed head, reboots and checks the units
(at most 300 min; a newer push cancels nothing).

`.github/workflows/install-pc.yml`, on pushes to `main` and on dispatch, not a required check: the
[PC install page](install-pc.md) run block by block on fresh Debian 13 and Ubuntu 26.04 guests.
`.github/doc-run/doc-run.sh` runs every `bash` block of the page in order, each in its own login shell. Its one
deviation in the commands: the commit under test in place of `main` in the raw URL, and `git reset --hard <commit>`
after the clone line. Step 4's `install.sh` line is not a `bash` block, so the run installs by hand (the page's
*By hand instead*). A block that is exactly `sudo reboot` is run as a reboot the script waits for. Before the first
block that runs apt and before the block that runs pip, it fetches the packages and wheels those blocks download,
with the lanes' transfer backoff ([testlab.md](testlab.md#running-the-verification-lanes)); the blocks then run as
written: apt finds the package archives in its cache (its `apt-get update` still runs, with a short network
timeout), and pip reads only those wheels. A download that ran out on the network or the server reads
`EXTERNAL-UNAVAILABLE`, as does an `lhpc auto-install` refused only because GitHub's releases API was unavailable
or rate-limited;
any other failure is `DOC-RUN-FAILED`, never a pass.

The run concludes as its Debian 13 job: an Ubuntu 26.04 red does not turn it red. Read the Ubuntu job by itself:

```sh
gh run view <run-id> --json jobs --jq '.jobs[]|select(.name=="doc-run (ubuntu2604)")|.conclusion'
```

The guest has no radio, so the run starts no radio stack. Each stack's start on Debian 13 is testlab's PC check
([testlab.md](testlab.md#the-x86-leg)).

`.github/workflows/pages.yml`, on every push to `main` and `dev` and on dispatch, not a required check: the demo's
two gates; only `main` deploys ([demo/README.md](../demo/README.md#deploy)).

`.github/workflows/wsl2-probe.yml`, on pushes to `main` and on dispatch, not a required check (a red run flags, it never
blocks a landing or a release): the WSL2 probe, the first five blocks of the PC install page (up to the reboot) in WSL2
Debian with systemd on a Windows runner, ending in one result line, also when a stage hangs: every step has its own time
bound, and the line names a stage that ended on it. A block that fails or a download that ran out makes the run red; a
runner without WSL2, or a distro without systemd, does not. It checks out the tree without tests/, with Git's NTFS
path check off (sysfs fixture paths hold ':', invalid on NTFS).

`.github/workflows/lab-image.yml`, on a `v*` tag, on a `dev` push that touches the image's files and on dispatch:
builds and start-checks the lab image; only a run on a tag pushes it ([testlab](testlab.md#the-lab-image)); not a
required check.

No external project's own test suite runs in CI, apart from meshcom-qemu-raspi's
`tests/test-fetch-qemu.sh` in `pin-validation`.

## What CI does not enforce

- **A coverage threshold.** Coverage is published, not gated (no `--cov-fail-under`); a drop is
  judged in review. Touch `lhpc/` and run it locally ([tests/README.md](../tests/README.md#how-to-run)).
- **The contract lane** (`python -m pytest -m contract`, ~20 s) runs inside the suite but is no separate gate;
  use it as a pre-flight.
- **Docs formatting.** Tests check the Markdown pages' relative links and anchors, a `## Contents` that
  opens each page under `docs/`, `README.md`, `MAINTAINING.md`, `CONTRIBUTING.md`, `demo/README.md` and
  `testlab/README.md` and lists its sections (`tests/repo/test_docs_links.py`), one `### ` section in
  `cli.md` per CLI verb (`tests/cli/test_cli.py::test_docs_cli_lists_every_command`), the Pi install page's
  dependency list and hardware table (`tests/repo/test_readme_not_drifted.py`), and single facts some tests read from a
  page. Other prose is kept by hand: `adding-a-stack.md` when the manifest model changes,
  the operator docs when behaviour changes.
- Nothing Pi-specific ([Running on a Pi](#running-on-a-pi)).

### Gates that still fetch at test time

These gates reach the network while they run, so a third-party outage can redden a release its
diff did not cause. (The Pyodide boot gate reads its Pyodide packages from `demo/vendor/` via
`packageCacheDir`: `micropip` and `packaging` are committed there, and a step before the gate checks them
and fetches the others from jsDelivr; acquisition steps in CI, testlab and Pages are retried.) Left open:

- **The demo's dependency closure.** In the boot gate `micropip.install()` resolves the lhpc wheel's
  `flask`, `werkzeug` and `waitress` from PyPI; the browser gate loads Pyodide and its packages live, as
  the deployed demo does. The gates are not retried, so a failure stays visible. A Pyodide package
  missing from `demo/vendor/` turns the boot gate red if Pyodide falls back to the CDN.
- **The testlab acceptance lane's Graywolf and MeshCore steps.** Their clones read the mirrors; the
  Graywolf release download and MeshCore's Python packages come live. A step that failed on a
  transfer is repeated ([testlab](testlab.md#running-the-verification-lanes)).

How each would be closed: [backlog](backlog.md#gates-that-still-fetch-at-test-time).

Findings in `loraham-images`, `lhpc-binaries` and `lhpc-release-bot` are recorded in those
repositories.

## Policy

- **Freeze the config, float the tool.** Dev tools are unpinned (`pytest`, `ruff`, `bandit`,
  `pytest-cov`, `pytest-xdist`, `zstandard`, `vulture`); ruff's rules are pinned in `[tool.ruff.lint] select`/`ignore`,
  bandit runs `-lll`. When a tool complains, fix the code or change the config with a reason;
  never re-pin the tool.
- **`-m contract` states what LHPC promises; the full suite protects it.** What to tag:
  [tests/README.md](../tests/README.md#markers).
- **Version bump** = `pyproject.toml` **and** `lhpc/version.py` (a test pins them equal and
  requires the matching `CHANGELOG.md` heading) + tag.
- **The house-rules check.** `python tools/check_houserules.py <base>..<head> [--fact <literal>]`
  prints the item's HOUSE RULES KEPT block, one row per rule (CHANGELOG, docs, tests, patterns, markers,
  attribution, internal ids in commit messages and in code, module budgets, profile, wallclock); a HARD row
  fails it, a WARN row is the reviewer's to judge. An item that only corrects a released CHANGELOG section
  passes `--correction`. It checks form, not truth: a PASS says nothing about whether a stated red-before
  ran, a CHANGELOG line is precise or a claim in a report holds. The test rows (tests, patterns, markers,
  wallclock, modules): [tests/README.md](../tests/README.md#rules-by-area). The rows this page owns:

  | row | HARD | WARN |
  |---|---|---|
  | `changelog` | a commit with more than two CHANGELOG bullets; a bullet longer than two lines (R8), in every commit; a misplaced entry: a bullet below its own top section, a `## ` heading added below its parent's top heading, or a removed `## ` heading, judged against the CHANGELOG that commit saw (a newer section opened above it later moves nothing) | |
  | `attribution` | an AI tool's name in a commit message or in the branch's name (in CI a pull request's source branch, else the pushed or dispatched ref; locally the current branch); a co-author trailer in a commit message; a commit author other than the maintainer's account or the release bot | attribution words in the commit messages and on every line the range adds, moved or not (a file renamed unchanged adds none); the row names the file and line of each |
  | `ids` | a run-internal id on one line of a commit message: a review row, a plan's sha or a mutant id; the row names the commit, the kind and the match | |
  | `code-ids` | a local plan or review id on an added line of a code file; a line a change edits that still carries an old id is an added line: strip the id in the same edit and keep a still-true reason in plain words | |
  | `profile` | a range that changes `.houserules.toml` and anything else, or relaxes or deletes a profile `<base>` has (a layer added, a test glob or warn pattern dropped or changed, another key changed) | a first profile or a tightening |

  The two-bullet cap does not hold for a commit that changes only `CHANGELOG.md` inside its top section (the
  release's section, R10), nor for one that copies a released section whole (as at tag `v<version>`, CHANGELOG
  alone) to wherever it sits, as a merge-back to a `dev` that opened a newer cycle does. A pull request is judged
  on its own head, so a pull request into `dev` lands by fast-forward to that head only: a squash lands the section
  with the other files in one commit and `dev` goes red. The id patterns, the code files the `code-ids` row reads
  and the `.houserules.toml` keys another own repository sets (without one, LHPC's layout applies; a malformed
  one exits 2) are in the checker's docstring. The
  gate is two runs, the checker at `<base>` first; its exit code is the worse of the two (without a checker at
  `<base>`, the head run alone is the gate; the head run repeats the first itself when they differ):

  ```sh
  T=$(mktemp -d)
  if git show <base>:tools/check_houserules.py > "$T/c.py" 2>/dev/null; then
    python -I "$T/c.py" <base>..<head>; b=$?
  else
    echo "no checker at <base>: the head run is the gate"; b=0
  fi
  rm -rf "$T"
  python tools/check_houserules.py <base>..<head>; h=$?
  r=$b; [ "$h" -le "$r" ] || r=$h; (exit "$r")
  ```

## Docs and CHANGELOG

The standing rules for the docs and `CHANGELOG.md`; they bind every contributor, human or AI.

| # | rule |
|---|---|
| R1 | **Short:** only what the reader needs to do the task. No history ("used to", "since 0.x"): the CHANGELOG and git own it, and the hardware proof kit's evidence owns the dated runs. A rationale is no longer than its rule (a one-line "why" that stops a known mistake stays) |
| R2 | **Once, in the right spot:** one fact, one owner page; elsewhere one line plus a link, never a paraphrase. |
| R3 | **True:** every sentence is true of the code at the base and no stronger than the mechanism; verified (file:line) or removed. Numbers are measured. Page and CLI literals come from a rendered page. A model-table value is LHPC's support, not a vendor fact. A change that makes a sentence untrue fixes it in the same commit |
| R4 | **Frames:** when two docs disagree on a figure, name whose frame each is; change no number without a code line |
| R5 | **Proven commands:** a command given to outsiders is proven on two distinct environments, one a real host |
| R6 | **Structure:** every real doc has a `## Contents` TOC and clear sections; tables for state and catalogs; a code block for every typed command. cli.md has one `### <verb>` per verb. docs/README.md is the map, not a summary. README.md keeps its design: an opening paragraph, a "ways in" call-out per start (Pi, PC, no hardware), `<details>` blocks, two badges |
| R7 | **MAINTAINING.md:** one line plus a link per step; where it disagrees with a linked doc, the linked doc is right |
| R8 | **CHANGELOG entries:** one or two lines in the operator's words. The why, measurements and history go to the docs or the commit. Tooling and test changes get no entry. Released sections are not corrected for a minor inaccuracy |
| R9 | **Upgrade steps:** before 1.0.0, an upgrade problem is a step under "Upgrading from …" in the CHANGELOG, never one-time migration code |
| R10 | **Release sections:** every release section, a patch too, is short and has three parts in this order: What breaks, How to fix (the R9 "Upgrading from …" steps), Main features; a release that breaks something opens with the line `Breaking release!`. An empty part is left out; a section of pin moves alone is that list. Major changes only, no history back and forth, details stay in the docs; written once before the tag (the R16 docs pass trims it), upgrade steps kept |
| R11 | **Names:** no Co-Authored-By or AI attribution; no tool, agent or session names in committed text. The maintainer's name and email appear in copyright files only. No secrets, addresses, call signs, node ids or box names. English |
| R12 | **Special files:** out of scope: the vendored rnode-flasher README, released CHANGELOG sections, licence texts |
| R13 | **Run docs** (item READMEs, read-ins, plans) follow R1, R2 and R6 |
| R14 | **Docs-run method:** no behaviour or policy change (a sentence that needs code becomes a code finding); editors on disjoint files; four lenses (fact loss, contradictions, the reader, policy); a gate-1 review (an independent review of the diff before it lands); stop with a resumable report when it does not fit; never drop a user-facing element the code still has |
| R15 | **Gates before a docs commit:** check_houserules, the README drift tests, the cli section test, a link + anchor + TOC check, every test that reads docs, ruff |
| R16 | **Per release:** a docs pass for what the release changed |

## Branches and releases

- **`main` is the latest release.** Every released tip is tagged; `install.sh` clones it,
  `self-update` fast-forwards boxes along it, the image builder reads it. It only fast-forwards,
  and only to a commit whose checks are green, by one of the three paths below.
- **`dev` is the integration branch.** Every change is one complete commit on a topic branch
  rebased on `dev`, and lands by a fast-forward of `dev` to it; `dev` is not rewritten during a
  cycle. The reference box runs it (`lhpc status` reports its identity as
  `identity UNSAFE (checkout branch 'dev' != 'main')`: expected there, wrong on an operator's box).
- **During a minor's cycle `dev` carries the last released version**; the release commit sets
  `pyproject.toml` and `lhpc/version.py` to the new version, and its `CHANGELOG.md` section is
  written once, before the tag ([docs and CHANGELOG](#docs-and-changelog)).
- **A minor release (`0.X.0`)** comes from `dev` and carries a new capability or a changed
  contract: a CLI verb, a manifest model change, a unit template, a changed refusal, a stack added or removed. Before it,
  run the release bot's `watch-only` and move what upstream has moved, so the
  [release test matrix](test-matrix.md) proves the pins the release ships. The cycle's commits stay
  one per feature; **one release commit** (subject = the version, body = the changelog section)
  goes on top, and CI runs on that SHA. When `main` is an ancestor of `dev` (no bot release in the
  cycle), `dev` and `main` fast-forward to it and `git tag -a v<version>` goes on it with the same
  message; open topic branches rebase onto it. Otherwise the maintainer decides how, for that
  release. A minor also gets a GitHub Release from the tag: title = the version, body = the
  changelog section plus links to the matching `loraham-images` release and the binaries index,
  not a pre-release, marked latest.
- **A patch release (`0.X.Y`)** is pins or a fix, from one of two producers:
  - **The maintainer's patch** lands on `dev` when release-ready; `main` fast-forwards to the
    proven `dev` tip and is tagged there. Work that must not ship stays on a topic branch. If the
    bot has released since `dev` last equalled `main`, the patch is cut as one release commit on
    top of `main` instead, then CI, fast-forward `main`, tag.
  - **The bot's patch** is cut from `main` on its schedule, also while `dev` carries unreleased
    work; `dev` never gates it. The bot then opens a pull request bringing the release into `dev`:
    **land it by fast-forward**, pushing its head to `dev` (its text names the command).

  A patch is the tag plus its changelog section, with CI and testlab green on the released SHA; no
  GitHub Release.
  For MeshCom, the test lab's virtual row is enough unless `tools/release-row-check.py <last tag>
  <candidate>` prints `real-row` (a daemon, RadioLib or runner pin, the radio configuration, or the
  bridge's hardware backend moved); then one real row runs on the Zero.
  - **Where the line runs.** Adding, removing or changing a selector, a CLI verb, a refusal, a
    unit template or the manifest model is a minor. Changing a **default** (what happens when the
    operator names nothing) is a patch if every explicit selector keeps its meaning and the
    release lane proves every stack on the new default.
  - **Recorded exceptions**, patches that changed what a minor changes (a refusal change still needs a
    minor's justification):
    - 0.3.10 (Voice), 0.8.1 (chat): dropped `artifact = true`; installed bytes unchanged, both variants proved.
    - 0.6.2, the maintainer's decision: narrowed `POWER` to the fitted chip, with the pin to daemon 1.0.0,
      which introduces that range.
    - 0.12.1, the maintainer's decision: accepted the next release's three units as `compatible`.
    - 0.12.2, the maintainer's decision: the start refusal for a band the daemon holds names the narrower
      remedy; `lhpc stack stop daemon` took a band selector.
    - 0.14.7, the maintainer's decision: accepted and shipped the five service units without
      `ProtectKernelModules=` in one release.
    - 0.17.0, the maintainer's decision: changed the helper's unit and added `lhpc-unit-repair.service` in one
      release; the web unit and boot restore's own did not change.
    - 0.17.5, the maintainer's decision: added the lane Manual (`--source manual`) and `lhpc pin`; every older selector
      keeps its meaning. An update no longer refuses an own address, an older lane confirmed in the console, or after a
      deletion that was cut off. New refusals: a MeshCore CLI port out of range on its radio at the save, a save over
      an address changed elsewhere meanwhile, a terminal update over a commit made while its question was open.
  - **Changing a unit** takes two releases, so a box restores at boot after an update and after a
    downgrade between them. First a release that only ACCEPTS the new bytes: a `staged` variant in
    `_COMPATIBLE_EDITS` (`lhpc/core/updater_units.py`), pinned in `unit-templates-compatible.sha256`;
    `verify` reads an installed unit equal to its render as `compatible`, and boot restore runs on
    it. The update installs the new bytes ([self-update](deployment.md#self-update)); accepting the old ones is for a
    refresh that failed or was cut off, and for a downgrade. Then the release that ships them, by data only: the
    staged bytes become the templates and their digests are appended to the released history, the `staged` variants and their pin lines go,
    and the previous bytes become a `released` variant that reads `compatible`. Two rules bind every
    release: the operator `lhpc self-update --apply` refuses while any unit reads `compatible`, naming
    `lhpc self-update --repair-integration` (one-click already needs `ok` units), and the byte
    families an ungated 0.12.x updater can carry stay accepted, current or `compatible` (the guard
    enforces it): the 0.12.0/0.12.1 and the 0.13.0..0.14.6 units of web, nginx and boot restore, and
    the 0.5.0..0.14.6 units of the helper and the nginx restart; no 0.12.x has the update gate, so a
    box can carry any of them into any later release. Other accepted digests are append-only
    within a minor line; a minor may prune them, with a CHANGELOG note naming the releases whose units
    then need the repair after the update. A downgrade to a release older than the accepting one
    (also skipping over it) does not restore at boot until that older release's repair rewrites its
    own units.
  - **Variants:** `_COMPATIBLE_EDITS` maps a unit to marked variants, each a set of edits:
    `released` (bytes a release shipped, so a box can carry them; today 0.12.0/0.12.1's and
    0.13.0..0.14.6's, which hold `ProtectKernelModules=`, refused by Ubuntu 26.04 in a user unit, and
    0.14.7..0.16.15's helper) or
    `staged` (the bytes the next release will ship, never shipped yet; none today); `verify` accepts
    any variant's render.
    `unit-templates-compatible.sha256` pins one line per variant with its mark. Every variant renders
    to its pin and differs from the current unit; the released-history check applies to `released`
    lines only; and the families above are checked against current-or-any-`released` variant, so the
    guard fails on a change that would lose one, naming it.
  - **A new writable path** needs no unit change: redirect the state into the runtime root with an environment
    variable instead of granting a HOME path (Sideband: `KIVY_HOME={runtime}/state/sideband/kivy`).
  - **The proof a patch needs** is what its change calls for. A pin move: the binary builder's
    smoke and clean-runtime test plus the
    [release-verification lane](testlab.md#running-the-verification-lanes), no box. That lane
    does not cover the daemon, RadioLib or the shared chat source (the real daemon needs a radio).
    Anything that changes behaviour on hardware is proved on the box
    ([hardware proof](../testlab/hardware/hardware-proof.md)).
- **Every release has one slow-target build row:** the `slow-build` job (row C,
  [testlab.md](testlab.md#running-the-verification-lanes), which names the cases that must pass)
  runs on the release SHA of every release, minor, patch and bot alike, and must be green; its
  artifact is the evidence. A pin moved
  by a patch or bot release needs no Zero row: it is budgeted against the latest Zero entry of that
  (component, op), however old (a carried entry never expires), held to the margin rule (every
  limit at least twice everything measured); a fresh row A is required only when that
  (component, op) has no Zero entry at all. A minor runs rows 6, 7, 8, the self-update and `calibrate.sh` on the Zero 2 W
  before the tag and commits the numbers ([test matrix](test-matrix.md#slow-target-baseline)),
  which refreshes the baselines and the calibration (`calibrate.sh`: the calibration row there).
  Bootstrap (before the first row A, no measured entry in `tests/data/slow-target-builds.toml`):
  `test_coverage`, `test_slow_build_calibrated` and `test_slow_build_budget` skip with "bootstrap: no
  row A yet", the `slow-build` gate accepts those skips only then (every row-C case must still pass),
  and the first entry ends it.
- **A release reaches `main` only with its binaries findable.** `testlab.yml` with
  `release_verify=true` is dispatched on the candidate sha and must be green before the
  fast-forward to `main`; its release lane is red when a binary stack has no entry, published or
  given as `waiting`, compatible with the candidate ([testlab.md](testlab.md#running-the-verification-lanes)).
- **Every release is followed by an image** of the same version ([Moving a pin](#moving-a-pin), step 5).
- **The release bot** runs the pin patch (watch, repin, binaries, proof, release, image) and opens
  an issue instead of releasing when anything is red. When the release lane blames one stack, the
  bot holds that stack's pins and retries; the hold ends on the next Monday. What it moves, pausing,
  retrying, recovery: [`lhpc-release-bot`](https://github.com/makrohard/lhpc-release-bot).
- **GitHub rulesets** (repository settings, not in the tree): `main`: no force push, no deletion,
  linear history, required checks `test (3.11)`, `test (3.12)`, `test (3.13)`, `pin-validation`,
  `testlab`, `meshcore-host` and `release-verify` on the pushed SHA (they ran on the release branch,
  so the fast-forward passes without a PR); `dev`: the same minus `pin-validation` and
  `release-verify`; `v*` tags: no deletion, no update. Pull requests: GitHub offers squash and merge
  commit (not rebase) and deletes the branch on merge; neither button is used: a pull request lands
  by fast-forward to its head (above). The repository admin is the bypass actor of all three (every
  bypass logged).

## Moving a pin

`lhpc/data/manifest.example.toml` pins every managed source (`pin_commit` + `pin_tag`);
`lhpc-binaries` builds exactly the pin. Bump a pin last,
after the source repository's final batch is pushed and reachable from the advertised branch.
**Never amend or force-push a published commit a pin references**: it orphans the SHA and breaks
fresh installs (`tests/install/test_pin_consistency.py` and CI hard-fail on an orphaned or
predating pin).

1. **Bump** `pin_commit`/`pin_tag`. Every component sharing a source gets the identical SHA
   (`tests/install/test_pin_consistency.py`; both meshcom-qemu-raspi consumers use one full 40-hex
   SHA). meshcom: `apply-overlay.sh` must still apply (it fails closed).
2. **Validate locally**: the pin must be reachable on its declared branch.
   `python tools/manifest_pin.py --list` names the sources; CI's "Validate EVERY pinned source"
   step in `ci.yml` is the recipe.
3. **Commit + push**; note the SHA.
4. **Binary-covered stack** (`daemon`, `meshtastic`, `meshcom`): `lhpc-binaries` → Actions →
   **build-binary** → `stack`, `lhpc_ref = <that SHA>`, `source_commit` blank, `smoke_test = true`,
   once per `target` (`aarch64-trixie`, `amd64-trixie`, `amd64-resolute`). The builds wait: run the test
   lab with their run ids, then **publish-waiting** ([testlab.md](testlab.md#builds-that-wait-for-the-lab)).
   The release bot builds every
   target the stack already has; a failed PC target does not stop its release (the bot reports it in a
   "degraded binary:" issue). No image is built on a missing binary: its gate withholds that image, or
   the index check of step 5 stops the images run. After the bot's run the release train checks all
   three targets, dispatches a missing PC target by hand and repairs the images. The builder rejects a
   binary whose `components` differ from the manifest pins, so the pin lands first. The meshcom firmware is not bit-reproducible (a new sha per build is expected). Until
   the binary is published, installs of that stack take the newest one already published.
   Once a new `meshtastic` is public, build the two packages of its web client (`meshtastic-web`, stable and dev) at once:
   until they are public, a box with the new meshtasticd is refused *Latest stable* and *Development* of the web client;
   what is installed stays.
5. **Images**: tag `loraham-images` only after every moved binary is published; a stale index
   fails the image build.
6. **On the box**: `lhpc install <stack> --source binary` (or `update` + `build`), smoke; for a
   full pass, the [release test matrix](test-matrix.md).

A pin move whose binary is unpublished does not land on `dev` alone: it arrives with the release
commit's push, once testlab is green on the release commit and the binary is published. A
CHANGELOG line about a moved source pin names both commands an installed box needs:

```
lhpc update <stack> --yes
lhpc build <stack> --yes
```

The [release bot](https://github.com/makrohard/lhpc-release-bot) does steps 1–5 for the pins it
may move, with the release-verification lane in place of step 6.

**Graywolf is a fetched release, not a commit pin.** A bump changes the version in the manifest
build step and its `build_marker` name, plus a new sha256 in the fetch script's table.

**openHop moves** (the meshcore core and repeater): the node's stop relies on upstream's plugin-manager SIGTERM
handler ending the loop, running `stop_all()` and returning 0 (`meshcore_host/plugin_manager.py`, `SELF_EXIT_S`),
and on that handler being set before the first plugin starts and staying set until `stop_all()` is done. The box check
does not show the second part: read `main()` in upstream's `repeater/plugins/__main__.py`.
After a move, `lhpc stack restart meshcore@<rid>` on a box must log "Plugin manager stopped", without a
warning after it that the plugin-manager marker could not be cleared. "Plugin manager exited (code -15)" is classified as
unclean: check the handler first. Plugins stay blocked until a reboot.

**The Meshtastic web client's pin is a version and a sha256** in the `meshtastic-web-assets.sh` step, for a commit of
meshtastic/web or for a release. The release bot moves it to the newest commit that has a package of ours. By hand:

*A commit* is pinned as a pair: the full commit and the sha256 of its public Development package in lhpc-binaries, never a
commit without a package. Both stand in the package's entry in `index-v3.json` (`components` and `sha256`). In a checkout of
this repository this looks the pair up; it fails unless exactly one package fits:

```bash
python3 -c 'import sys; from lhpc.core import binary_install as b
index = b.fetch_index("https://github.com/makrohard/lhpc-binaries/releases/download/binaries/index-v3.json")
[e] = [e for e in b.index_entries(index, "meshtastic-web")
       if [e.provenance["channel"], e.components["meshtastic-web"], e.sha256] == ["dev", *sys.argv[1:]]]
print(e.url, e.provenance["web_version"])' <commit> <sha256>
```

- The address has to be the one that the script puts together. The script names our release `binaries`: when the address
  has `binaries-2`, write that name into the script.
- The version comes from `git describe --tags --abbrev=8 <commit>` in a clone of meshtastic/web, without the `v` and with a
  dot for the first dash: `v2.8.3-8-gc78abda7` becomes `2.8.3.8-gc78abda7`. With the dash LHPC takes it for older than 2.8.3.
- Its release and its commit have to be those of the printed label (`nightly-v2.8.3-c78abda74588`). Nothing checks later
  that version and sha256 belong together.
- An answer of `git describe` without a dash is a release: pin that.
- Withdrawing the package's index entry leaves the pin as it is: to keep a package from being installed, move the pin too.

*A release's* sha256 is the digest of one layer of upstream's container `ghcr.io/meshtastic/web:v<version>` (linux/arm64):
the one that its history names `ADD ./apps/web/dist .`. This prints it as the second value:

```bash
python3 -c 'from lhpc.core import version_pin as v; from lhpc.core.probes.backends import RealCommandRunner as R; print(v.lookup(R().run, "meshtastic-web", "2.8.3"))'
```

Then open the UI through the proxy on the box before tagging, also its map
and a node's page: what it loads from another site must still show.
The web client is its own component (`meshtastic-web`, [provenance](provenance.md#the-web-client)):
its move changes only that step, republishes nothing, and a box on `binary` reads *behind* until
`lhpc update meshtastic-web`.

**The Meshtastic CLI's pin is a commit in a build step.** Upstream's version number stays the same over many commits, and
pip keeps an installed package of the same number: that step needs its `--force-reinstall`. A move also requires:

- **Republishing the meshtastic binary** (step 4); the artifact ships the CLI's marker.
- **Moving the matching `build_inputs` entry** on the meshtastic component. Each entry names the
  build step that consumes it (`command = "pip"`) and the argv token it fills
  (`token = "meshtastic@git+https://github.com/meshtastic/python.git@{value}"`); the loader requires that token in that command's steps and
  every other copy of the requirement there to carry the same value, so moving one without the
  other fails to load. Sideband records its `sbapp` pin the same way (two pip steps, one value), and its Pillow and urllib3 pins.
  The values are recorded in a sidecar file beside the built artifact, so a built box offers a rebuild and still starts
  (binary channel: reinstall the artifact).

**Packaged assets in build steps are build inputs too.** Every `{asset}/…` token in a component's
`build_steps` is recorded in the same sidecar as `asset <rel> <sha256>`, so an lhpc update that
changes such an asset makes the stack page say *Rebuild available* until it is rebuilt; the
component still starts (binary channel: reinstall). Only a build that did not finish against today's
sources reads *Build required to start*. A `config_file.base`, `run` line or `post_steps` entry resolves the asset fresh and is
not a build input. An asset in a build step without a `build_marker` fails to load. A binary whose
sidecar predates these records reads *behind*, so a release that adds or changes recorded inputs
republishes every binary stack that consumes one (meshtastic, meshcom), not only those whose pins
moved.

Watch upstream **build systems**, not just releases: meshtasticd and `qemu-system-xtensa` are built
from source, and a toolchain change upstream breaks the recipe silently. Builder internals:
[lhpc-binaries README](https://github.com/makrohard/lhpc-binaries#updating-a-binary).

## Dependencies and platform

- `pip-audit` red, or a new ruff or bandit finding: fix, or justify in the config; don't pin.
- Runtime dependencies are ranges, not pins (`flask>=3,<4`, `werkzeug>=3.1`, `waitress>=3,<4`,
  `cryptography>=42`); watch for a breaking major (Werkzeug Host parsing, Flask 4).
- Python matrix 3.11–3.13 (`requires-python >= 3.11`): add 3.14 once the deployment image ships
  it, drop 3.11 when no longer targeted.
- OS/kernel drift (Raspberry Pi OS Trixie): meshtasticd and QEMU-from-source are the most fragile
  to toolchain bumps; a kernel change has moved the `in0_input` voltage-file path before.
- **PKI has no auto-renewal**: rotate before expiry ([lifetimes](webserver.md#certificates-and-the-two-ca-pki)).
- **Adding a third-party apt package**: audit it before it reaches hardware.
  1. `bash bootstrap-deps.sh --dry-run` on a fresh image ([deps](cli.md#deps)).
  2. The install runs `--no-install-recommends` (recommends bring cascades: `git` →
     `openssh-client` → `xauth` → `libX11`); a package that needs a recommend lists it explicitly,
     with a comment saying why.
  3. Compare what a package links (`readelf -d`, `ldd`) with what it declares (`apt-cache show`):
     one overdeclared `libsdl2` dependency is a 99-package desktop cascade.
  4. Never installed, in any mode: a desktop environment, display manager, or X/Wayland server
     ([`--with-gui`](cli.md#deps)).

## Security posture

- Don't loosen the [safety model](architecture.md#safety-model) or the [firewall's](firewall.md).
- The one unconditional `0.0.0.0` exposure and its containment:
  [what actually listens](firewall.md#what-actually-listens).
- HMAC enable/disable/renew are atomic and roll back on failure; the secret never reaches its
  marker, its log (redacted at read) or a result.
- `bandit -lll` + `pip-audit` are the automated floor; everything else is review.

## Running on a Pi

**Disk space.** `lhpc doctor`, `lhpc status`, a notice on every console page and one line in
`logs/lhpc-web.log` per change warn when `/` (and the runtime root's filesystem, if different) runs
short: `low` below max(1.5 GiB, 10 %) free or below 10 % free inodes, `critical` below
max(500 MiB, 5 %) or below 5 % free inodes; `critical` makes `lhpc doctor` non-OK. Free first: the
build trees of stacks installed from binaries, the PlatformIO caches, old job logs, and
`/var/cache/apt` (`sudo apt-get clean`).

**The test suite.** Give pytest a dedicated basetemp ([how to run](../tests/README.md#how-to-run)): the
default lands on the `/tmp` tmpfs (208 MB on a Zero 2W), which the full suite fills (ENOSPC). Run
under `setsid`, with `zstd` installed and not as root, or the matching tests skip
([markers](../tests/README.md#markers)). One full-suite or coverage run at a time (full `--cov`
~13 min on a Pi 5).

**Memory on a 512 MB Zero 2W.** The three heavy stacks default to the
[binary channel](provenance.md#the-binary-channel); the points below concern source builds and
runtime load.

- The heavy builds are the from-source QEMU compile (~5 min on a Pi 5, ~68 min on a Zero 2W at
  `-j1`) and the MeshCom firmware (~26 min cold). A build step is not ended for being slow. LHPC
  ends it when its processes show no CPU time, no output and no disk/network I/O for 10 minutes
  (`LHPC_BUILD_STALL_S`, a policy value: a wait that would have recovered later is ended too). It
  also ends a step after 24 h. That limit is a runaway guard for a step that loops forever, not a
  performance limit: no supported build comes near it. `LHPC_BUILD_STEP_TIMEOUT_S` replaces that
  guard when set. The same holds on the command line and the web Build button (host tests keep a
  plain timeout: 600 s, `test_timeout`). Builds are detached and survive a web-service restart.
  Output is block-buffered off a TTY, so a quiet `tail -f` is not a stalled build; judge by CPU and
  the growing `.pio/build/`:

  ```bash
  ps -eo pcpu,etime,cmd --sort=-pcpu | head -3          # is a compiler actually running?
  while sleep 60; do echo "$(date +%T) objs=$(find ~/loraham-pi-control/src -path '*/.pio/build/*' -name '*.o' | wc -l)"; done
  ```
- **Stop the web stack for heavy builds** (`systemctl --user stop lhpc-web lhpc-nginx`): the
  controller competing with a compile for RAM triggers the OOM killer. Build children are biased
  toward the OOM killer so the controller survives (`core/build_launcher_runtime.py`), and the
  QEMU build uses `-j min(nproc, floor(MemTotal_GB))` (`-j1` on 512 MB), but freeing RAM still makes
  the build faster and safer.
- **Runtime has the same ceiling.** meshtasticd + the emulated MeshCom node + nginx + the console
  drive a Zero into swap thrash; only a power cycle recovers it. Run
  MeshCom **or** Meshtastic on a Zero, not both, and stop the console while the QEMU node boots. A
  Pi 5 has no such limit.
- **Disk swapfile.** Trixie's default swap is zram (compressed pages still in RAM), so a build can
  still be OOM-killed at `-j1`. When `MemTotal < ~600 MB`, no sufficient disk swap exists and the
  filesystem has room, `bootstrap-deps.sh` provisions `/var/swap.lhpc` (768 MB by default, on the
  SD card) at lower priority than zram (`--no-swapfile`, `--swap-size`: [deps](cli.md#deps)).
  Success means active and declared (one `fstab` line), so a re-run repairs a missing half; a
  non-regular file at the swap path or a symlinked `/etc/fstab` is refused untouched; swap required
  but not provisionable exits 4 after the apt/SPI/group work.
- **Wi-Fi under build load.** With power-save on, the Zero's brcmfmac firmware drops the interface
  until a reboot; `bootstrap-deps.sh` disables Wi-Fi power-save when the install runs over Wi-Fi.
  `lhpc build` is idempotent, so a drop mid-build costs a reconnect, not the build.
- **The journal across reboots.** On the LoRaHAM images released after v0.12.9 the system journal is
  persistent and capped at 128 MiB (`sudo journalctl -b -1` shows the previous boot). Raspberry Pi OS's
  `/usr/lib/systemd/journald.conf.d/40-rpi-volatile-storage.conf` (`Storage=volatile`) keeps it in RAM
  on other installs that carry that drop-in, so a reboot loses the previous boot's journal; LHPC
  itself does not change it. To keep it there, add a drop-in that sorts after it, capped because the
  journal then writes to the SD card:
  ```sh
  sudo mkdir -p /etc/systemd/journald.conf.d
  printf '[Journal]\nStorage=persistent\nSystemMaxUse=200M\n' | sudo tee /etc/systemd/journald.conf.d/90-persistent.conf
  sudo systemctl restart systemd-journald
  ```
  Remove the file and restart journald to go back.
- **An interrupted `auto-install`** is recovered with `lhpc auto-install --status` / `--recover`
  ([cli.md](cli.md#auto-install)); never hand-edit the `state/auto-install*.json` markers.

**An upstream's own test suite is a host test, not a gate**: a failure there is information. How
to run one: [test](cli.md#test).
