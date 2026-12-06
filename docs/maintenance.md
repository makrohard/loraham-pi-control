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
  - `compileall lhpc` and `bash -n install.sh uninstall.sh bootstrap-deps.sh`. `bootstrap-deps.sh`
    is the committed `lhpc deps --script` snapshot for the pre-clone moment; the suite fails when it
    differs from the generator (`tests/install/test_bootstrap_deps.py`).
  - `ruff check lhpc testlab` (the frozen ruleset) and `ruff check tests --select F,E9`
  - `python -m pytest -q -rs -n auto --dist loadfile --cov=lhpc --cov-branch`: the whole suite in
    parallel processes, no `-m` lane; branch
    coverage in the log, a `coverage.xml` artifact per Python version and the total in the job
    summary
  - `bandit -q -r lhpc -lll` (high severity) and `pip-audit . --strict`, also after a test failure
- `guards`, on Python 3.13, names the two suite guards that also run inside `test`:
  - a fake that `monkeypatch.setattr` puts over an LHPC function or method is checked at every call
    against the real signature (`tests/conftest.py`, `tests/repo/test_fake_signatures.py`);
  - the ten systemd unit templates render to the hashes in `tests/data/unit-templates.sha256`; every
    current digest is in the append-only history `tests/data/unit-templates-released.sha256`, and the
    other releases' units (`updater_units._COMPATIBLE_EDITS`, each variant marked `released` or `staged`)
    render to `tests/data/unit-templates-compatible.sha256`, which always holds the 0.12.0/0.12.1 units
    (`tests/host/test_unit_templates_frozen.py`; the procedure: *Changing a unit* below).
- `pin-validation`: every pinned source has a rule in the release bot's policy, and every pin is
  an ancestor of its live branch with its referenced scripts present
- `meshcore-host`: LHPC's own tests for `lhpc/data/meshcore_host` (not collected by `python -m pytest -q`)
  and the MeshCore RF-log decoder, against the manifest-pinned openHop core installed unmodified
- `rfdecode-meshtastic`, `rfdecode-reticulum`: the other two RF-log decoders against the
  manifest-pinned `meshtastic` package and Reticulum/LXMF/driver checkouts

`.github/workflows/testlab.yml`, on the same events: the `testlab` job runs the lab lanes on an
aarch64 runner (`testlab-x86` runs them on x86_64 outside release runs, not a required check:
[testlab.md](testlab.md#the-x86-leg)); `release-verify` installs, builds, starts and
identity-proves every stack a pin release may move, on pushes to `main` and on dispatch with
`release_verify=true` only
([testlab.md](testlab.md#running-the-verification-lanes)); `slow-build`, on the same triggers
and only after `testlab` passed, is the slow-target build row below; `release-verify-x86` runs
`release-verify`'s steps on x86_64, only on dispatch with `pc_verify=true`, in a run of its own
([testlab.md](testlab.md#the-x86-leg)). On a `cons/*` branch (run by
dispatch only), a newer run of a workflow cancels that branch's older run of it (a PC check only an older PC
check); nothing else is cancelled.

`.github/workflows/install-pc.yml`, on pushes to `main` and on dispatch, not a required check: the PC install page
run block by block on fresh Debian 13 and Ubuntu 26.04 guests ([install-pc.md](install-pc.md#how-this-page-is-tested)).

`.github/workflows/pages.yml`, on every push to `main` and `dev` and on dispatch, not a required check: the demo's
two gates; only `main` deploys ([demo/README.md](../demo/README.md#deploy)).

`.github/workflows/wsl2-probe.yml`, on pushes to `main` and on dispatch, not a required check (a red run flags, it never
blocks a landing or a release): the WSL2 probe, the first five blocks of the PC install page (up to the reboot) in WSL2
Debian with systemd on a Windows runner, ending in one result line, also when a stage hangs: every step has its own time
bound, and the line names a stage that ended on it. It checks out the tree without tests/, with Git's NTFS path check
off (sysfs fixture paths hold ':', invalid on NTFS).

No external project's own test suite runs in CI, apart from meshcom-qemu-raspi's
`tests/test-fetch-qemu.sh` in `pin-validation`.

## What CI does not enforce

- **A coverage threshold.** Coverage is published, not gated (no `--cov-fail-under`); a drop is
  judged in review. Touch `lhpc/` and run it locally ([tests/README.md](../tests/README.md#how-to-run)).
- **The contract lane** (`python -m pytest -m contract`, ~20 s) runs inside the suite but is no separate gate;
  use it as a pre-flight.
- **Docs formatting.** Tests pin only a `### ` section in `cli.md` per CLI verb and the two
  READMEs' dependency list and hardware table (`tests/cli/test_cli.py::test_docs_cli_lists_every_command`,
`tests/repo/test_readme_not_drifted.py`). Headings,
  Contents blocks and prose are kept by hand: `adding-a-stack.md` when the manifest model changes,
  the operator docs when behaviour changes.
- Nothing Pi-specific ([Running on a Pi](#running-on-a-pi)).

### Gates that still fetch at test time

These gates reach the network while they run, so a third-party outage can redden a release its
diff did not cause. (The Pyodide boot gate's own `micropip`/`packaging` come from `demo/vendor/`
via `packageCacheDir`; acquisition steps in CI, testlab and Pages are retried.) Left open:

- **The demo's dependency closure.** `micropip.install()` resolves the lhpc wheel's `flask`,
  `werkzeug` and `waitress` from PyPI and `cryptography` with its dependencies from jsDelivr.
  Closing it means vendoring about a dozen wheels, several the exact `cp312 pyodide_2024_0_wasm32`
  files in `pyodide-lock.json`, re-pinned with every Pyodide move. The gate is not retried, so a
  failure stays visible; the deployed demo uses the same CDN at run time.
- **The testlab acceptance clones.** The chain fixture's kiss and the graywolf, meshcore and
  meshcom cases clone from live remotes; the product's `_clone` has no transport retry. The fix is
  baking the checkouts into the devcontainer image and serving them through the lab's
  `adopt_search_root`, not faking sources (`test_kiss_rx_and_tx_round_trip` asserts real AX.25
  bytes off a real TNC): an image plus a lab change.
- **The deploy-script full-install tests.** The six `slow` tests in
  `tests/host/test_deploy_scripts.py` run `install.sh` as shipped, about eighteen cold PyPI
  installs per CI run (the test overrides `HOME`, so the runner's pip cache is unused). The fix is a
  session wheelhouse plus `PIP_NO_INDEX`/`PIP_FIND_LINKS` in the test's environment with
  `install.sh` unchanged; `--system-site-packages` would let the identity assertion resolve `lhpc`
  from the outer CI install.

Findings in `loraham-images`, `lhpc-binaries` and `lhpc-release-bot` are recorded in those
repositories.

## Policy

- **Freeze the config, float the tool.** Dev tools are unpinned (`pytest`, `ruff`, `bandit`,
  `pytest-cov`, `pytest-xdist`, `zstandard`); ruff's rules are pinned in `[tool.ruff.lint] select`/`ignore`,
  bandit runs `-lll`. When a tool complains, fix the code or change the config with a reason;
  never re-pin the tool.
- **`-m contract` states what LHPC promises; the full suite protects it.** What to tag:
  [tests/README.md](../tests/README.md#markers).
- **Version bump** = `pyproject.toml` **and** `lhpc/version.py` (a test pins them equal and
  requires the matching `CHANGELOG.md` heading) + tag.
- **The house-rules check.** `python tools/check_houserules.py <base>..<head> [--fact <literal>]`
  prints the item's HOUSE RULES KEPT block (CHANGELOG, docs, tests, patterns, markers, attribution,
  internal ids, module budgets); a HARD line fails it. An item that only corrects a released CHANGELOG section
  passes `--correction`. A commit holds at most two CHANGELOG bullets, except one that changes only
  `CHANGELOG.md`, inside its top section: the release's section (R10), which is not held to two
  entries; nor is one that copies a released section whole (as at tag `v<version>`, CHANGELOG alone) to
  wherever it sits, as a merge-back to a `dev` that opened a newer cycle does. A pull request is judged on its
  own head, so a pull request into `dev` lands by fast-forward to that head only: a squash lands the section
  with the other files in one commit and `dev` goes red. An entry's place is judged per commit, against the
  CHANGELOG that commit saw: a bullet below its own top section, or a `## ` heading added below its parent's
  top heading, or a removed `## ` heading, is a misplaced entry; a newer section opened above it later moves
  nothing. Attribution words count in the commit messages and on every line the range adds, moved or not
  (a file renamed unchanged adds none); the row names the file and line of each. An AI tool's name in a
  commit message, or in the branch's name (in CI a pull request's source branch, else the pushed or
  dispatched ref; locally the current branch), is HARD. A run-internal id on one line of a commit message is
  HARD too: a review row (`G1`/`G2`, an optional `-` or `row`, a number of two or more digits), a plan's sha
  (`plan [note|delta] [vN] [XN] <sha>` or `PLAN-<name> <sha>`; X a capital letter, N digits, the sha 7 to 40 hex
  digits) or a mutant id (`mutant XN`); `plan`, `note`, `delta` and `mutant` in any case. The row names the commit,
  the kind and the match; an id broken over two lines passes.
  It checks form, not truth: a PASS says nothing about whether a
  stated red-before ran, a CHANGELOG line is precise or a claim in a report holds. Another own
  repository runs the same tool; its `.houserules.toml` at `<base>` names its layers, test files and
  test definitions, changelog and budget file (empty: that rule off; a budgeted file that is not Python, a
  `.c` file, is held to its lines only, its public-method column N/A) and warn patterns. Without one,
  LHPC's layout applies; a malformed one exits 2. A range that changes it is HARD unless it changes
  nothing else, and HARD when it relaxes or deletes a profile `<base>` has (a layer added, a test glob or
  warn pattern dropped or changed, another key changed); a first profile or a tightening is a WARN, the
  reviewer's to judge. The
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
| R6 | **Structure:** every real doc has a `## Contents` TOC and clear sections; tables for state and catalogs; a code block for every typed command. cli.md has one `### <verb>` per verb. docs/README.md is the map, not a summary. README.md keeps its design: an opening paragraph, two "ways in" call-outs, `<details>` blocks, two badges |
| R7 | **MAINTAINING.md:** one line plus a link per step; where it disagrees with a linked doc, the linked doc is right |
| R8 | **CHANGELOG entries:** one or two lines in the operator's words. The why, measurements and history go to the docs or the commit. Tooling and test changes get no entry. Released sections are not corrected for a minor inaccuracy |
| R9 | **Upgrade steps:** before 1.0.0, an upgrade problem is a step under "Upgrading from …" in the CHANGELOG, never one-time migration code |
| R10 | **Release sections:** every release section, a patch too, is short and has three parts in this order: What breaks, How to fix (the R9 "Upgrading from …" steps), Main features; a release that breaks something opens with the line `Breaking release!`. An empty part is left out; a section of pin moves alone is that list. Major changes only, no history back and forth, details stay in the docs; written once before the tag (the R16 docs pass trims it), upgrade steps kept |
| R11 | **Names:** no Co-Authored-By or AI attribution; no tool, agent or session names in committed text. The maintainer's name and email appear in copyright files only. No secrets, addresses, call signs, node ids or box names. English, except the German README |
| R12 | **Special files:** README.de.md is a full translation, worked last, and lands together with its English twin. Out of scope: the vendored rnode-flasher README, released CHANGELOG sections, licence texts |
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
  - **Recorded exceptions.** 0.3.10 (Voice) and 0.8.1 (chat) dropped `artifact = true` as a patch:
    the installed bytes were unchanged (pin and branch tip identical, or differing in docs only)
    and the release lane proved both variants; in 0.8.1 the flag had made the v0.8.0 image
    unbuildable. 0.6.2, by the maintainer's decision, narrowed `POWER` to the fitted chip (a
    changed refusal) inside the pin patch that moved the daemon to 1.0.0, because that daemon
    introduces the narrower range, so controller and daemon agree; a refusal change still needs a
    minor's justification. 0.12.1, by the maintainer's decision, shipped the first half of a unit
    change as a patch: the verifier accepts the next release's three units as `compatible`, while
    no installed unit byte changes; 0.13.0 ships them. Going back below 0.12.1 after 0.13.0 restores
    at boot only after the older release's `lhpc self-update --repair-integration`.
    0.12.2, by the maintainer's decision, changed a refusal and added a selector as a patch: the
    start refusal for a band the daemon holds names the narrower, correct remedy, and
    `lhpc stack stop daemon` took a band selector (that remedy; daemon only; 0.14.0 replaced it with
    `daemon@rN`); no format or default changes.
  - **Changing a unit** takes two releases, so a box restores at boot after an update and after a
    downgrade between them. First a release that only ACCEPTS the new bytes: a `staged` variant in
    `_COMPATIBLE_EDITS` (`lhpc/core/updater_units.py`), pinned in `unit-templates-compatible.sha256`;
    `verify` reads an installed unit equal to its render as `compatible`, and boot restore runs on
    it. Then the release that ships them, by data only: the staged bytes become the templates and
    their digests are appended to the released history, the `staged` variants and their pin lines go,
    and the previous bytes become a `released` variant that reads `compatible` (0.13.0 did this for
    0.12.1's three units). 0.14.7, by the maintainer's decision, accepted and shipped the five service
    units without `ProtectKernelModules=` in one release: a downgrade to 0.14.6 or older restores at
    boot only after that release's `lhpc self-update --repair-integration`. Two rules bind every later
    release: the operator `lhpc self-update --apply` refuses while any unit reads `compatible`, naming
    `lhpc self-update --repair-integration` (one-click already needs `ok` units), and the byte
    families an ungated 0.12.x updater can carry stay accepted, current or `compatible` (the guard
    enforces it): the 0.12.0/0.12.1 and the 0.13.0..0.14.6 units of web, nginx and boot restore, and
    the 0.5.0..0.14.6 units of the helper and the nginx restart. No 0.12.x has the update gate and
    0.12.1 or later reads the 0.13.0 units `compatible`, so a box can carry any of them into any later
    release: back to 0.12.1 after 0.13.0, or repaired on 0.13.0, back to any 0.12.x and then
    straight on with that release's updater. Other accepted digests are append-only
    within a minor line; a minor may prune them, with a CHANGELOG note naming the releases whose units
    then need the repair after the update. A downgrade to a release older than the accepting one
    (also skipping over it) does not restore at boot until that older release's repair rewrites its
    own units.
  - **Variants:** `_COMPATIBLE_EDITS` maps a unit to marked variants, each a set of edits:
    `released` (bytes a release shipped, so a box can carry them; today 0.12.0/0.12.1's and
    0.13.0..0.14.6's, which hold `ProtectKernelModules=`, refused by Ubuntu 26.04 in a user unit) or
    `staged` (the bytes the next release will ship, never shipped yet; none today); `verify` accepts
    any variant's render.
    `unit-templates-compatible.sha256` pins one line per variant with its mark. Every variant renders
    to its pin and differs from the current unit; the released-history check applies to `released`
    lines only; and the families above are checked against current-or-any-`released` variant, so the
    guard fails on a change that would lose one, naming it.
  - **The proof a patch needs** is what its change calls for. A pin move: the binary builder's
    smoke and clean-runtime test plus the
    [release-verification lane](testlab.md#running-the-verification-lanes), no box. That lane
    does not cover the daemon, RadioLib or the shared chat source (the real daemon needs a radio).
    Anything that changes behaviour on hardware is proved on the box
    ([hardware proof](../testlab/hardware/hardware-proof.md)).
- **Every release has one slow-target build row:** the `slow-build` job (row C,
  [testlab.md](testlab.md#running-the-verification-lanes)) runs on the release SHA of every
  release, minor, patch and bot alike, and is green with `test_slow_build_calibrated` and
  `test_slow_build_budget` PASSED (a skip is not a pass); its artifact is the evidence. A pin moved
  by a patch or bot release needs no Zero row: it is budgeted against the latest Zero entry of that
  (component, op), however old (a carried entry never expires), held to the margin rule (every
  limit at least twice everything measured); a fresh row A is required only when that
  (component, op) has no Zero entry at all. A minor runs rows 6, 7, 8, the self-update and `calibrate.sh` on the Zero 2 W
  before the tag and commits the numbers ([test matrix](test-matrix.md#slow-target-baseline)),
  which refreshes the baselines and the calibration. Run from the installed checkout
  `<runtime root>/src/loraham-pi-control` while `<runtime root>/state` exists, `calibrate.sh` works
  in `<runtime root>/state/lhpc-calib` on the SD card (any other checkout, or no `state` dir:
  `$HOME/.cache/lhpc-calib`; `--work-dir DIR` overrides both). It needs 256 MB + 64 MB free there, never works in `/tmp`, a
  ~200 MB tmpfs on the Zero, and refuses a tmpfs work dir, one with too little free space and an
  existing one. Bootstrap: while
  `tests/data/slow-target-builds.toml` holds no measured entry at all (before the first row A),
  `test_coverage`, `test_slow_build_calibrated` and `test_slow_build_budget` SKIP with a
  "bootstrap: no row A yet" reason naming every unmeasured operation, and the `slow-build` gate
  accepts those skips only then; every row-C case must still pass. The first committed entry ends
  it: from then on every unmeasured operation is red. L4 (`selfupdate-pip`) has **no evidence on
  the release that introduces its `[selfupdate] pip sync` line — measured from the next release
  on**: that release's self-update runs the previous tag's helper, which cannot print the line,
  in row C and in row A alike. The lane detects it (the previous tag's
  `lhpc/core/service_selfupdate.py` lacks the line), still times the whole helper (L3), and names
  the gap in the job summary (and the bootstrap skip reason). The gap is waived, by name, up to
  and including that release (`lhpc.core.slow_target.PIP_SYNC_SINCE`, 0.12.0): the coverage
  test reports the L4 pair as waived, not missing, and the lane's budget case waives its missing
  evidence and Zero baseline when the previous tag lacks the line too. From the next release on
  both require it.
- **A release reaches `main` only with its binaries findable.** `testlab.yml` with
  `release_verify=true` is dispatched on the candidate sha and must be green before the
  fast-forward to `main`; its release-verify lane first runs the binary channel's
  newest-compatible selection for every binary stack of the packaged manifest against the
  published index, so a stack with no entry compatible with the candidate (built for its pins and
  inputs) is red.
- **Every release is followed by an image.** `loraham-images` is tagged with the same version once
  the binaries a moved pin needs are published ([binary channel](provenance.md#the-binary-channel)).
- **The release bot** runs the pin patch (watch, repin, binaries, proof, release, image) and opens
  an issue instead of releasing when anything is red. When the release lane blames one stack, the
  bot holds that stack's pins and retries once; the hold is lifted by hand. What it moves, pausing,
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
   once per `target` (`aarch64-trixie`, `amd64-trixie`, `amd64-resolute`). The release bot builds the Pi
   target only, so the release train dispatches the two PC targets by hand. The builder rejects a
   binary whose `components` differ from the manifest pins, so the pin lands first. The meshcom firmware is not bit-reproducible (a new sha per build is expected). Until
   the binary is published, installs of that stack take the newest one already published.
5. **Images**: tag `loraham-images` only after every moved binary is published; a stale index
   fails the image build.
6. **On the box**: `lhpc install <stack> --source binary` (or `update` + `build`), smoke; for a
   full pass, the [release test matrix](test-matrix.md).

The [release bot](https://github.com/makrohard/lhpc-release-bot) does steps 1–5 for the pins it
may move, with the release-verification lane in place of step 6.

**Graywolf is a fetched release, not a commit pin.** A bump changes the version in the manifest
build step and its `build_marker` name, plus a new sha256 in the fetch script's table.

**openHop moves** (the meshcore core and repeater): the node's stop relies on upstream's plugin-manager SIGTERM
handler ending the loop, running `stop_all()` and returning 0 (`meshcore_host/plugin_manager.py`, `SELF_EXIT_S`).
After a move, `lhpc stack restart meshcore@<rid>` on a box must log "Plugin manager stopped" (exit 0, marker cleared);
"Plugin manager exited (code -15)" means the handler changed, and plugins stay blocked until a reboot.

**Two pins are not commits**, and the bot moves both: the Meshtastic web client (meshtastic/web
release version + sha256 of its `build.tar`) and the Meshtastic CLI (a pip version in a build
step). By hand: download the release's `build.tar`, `sha256sum` it, put version and digest into the
`meshtastic-web-assets.sh` step, and open the UI through the proxy on the box before tagging.
The web client is its own component (`meshtastic-web`, [provenance](provenance.md#the-web-client)):
its move changes only that step, republishes nothing, and a box on `binary` reads *behind* until
`lhpc update meshtastic-web`. A CLI move also requires:

- **Republishing the meshtastic binary** (step 4); the artifact ships the CLI's marker.
- **Moving the matching `build_inputs` entry** on the meshtastic component. Each entry names the
  build step that consumes it (`command = "pip"`) and the argv token it fills
  (`token = "meshtastic=={value}"`); the loader requires exactly one such token in that command's
  steps, so moving one without the other fails to load. The values are recorded in a sidecar file
  beside the completion marker, so a built box offers a rebuild and still starts (binary channel:
  reinstall the artifact).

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
`/var/cache/apt` (`sudo apt-get clean`). For scale: a from-zero reinstall on Raspberry Pi OS Lite
used 4.5 G of a 29 G root filesystem (2026-09-28).

**The test suite.** Give pytest a dedicated basetemp and remove exactly that path afterwards
(`python -m pytest --basetemp="$HOME/pt-lhpc"`, then `rm -rf -- "$HOME/pt-lhpc"`): the default lands on the
`/tmp` tmpfs (208 MB on a Zero 2W), which the full suite fills (ENOSPC). Run under `setsid` or the
`needs_session` tests skip (boot-restore/ownership coverage); install `zstd` or the `requires_zstd`
tests skip; don't run as root or the `needs_nonroot` tests skip
([markers](../tests/README.md#markers)). One full-suite or coverage run at a time (full `--cov`
~13 min, the fast lane ~8 min on a Pi 5).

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

**Job logs.** Build and host-test logs are `logs/build-<comp>.log` (single step) or
`logs/build-<comp>-<N>.log` (multi-step), host tests `test-<comp>…`; run logs are
`start-<comp>[-<band>][-<rid>].log`. `lhpc logs <comp>` resolves to the newest matching file; each job
announces its path at start. A job log is recreated per run; a run log is appended to by every
start. When a build or console job runs, the pruner deletes the oldest counted logs while they
exceed 200 files or 64 MiB. It neither deletes nor counts: the registered RF logs, the controller's
own logs, an active job's log, the log of a failed, unsafe or incomplete job whose result is still
shown, and the logs of a live auto-install run or a live or unsafe HMAC-apply run; `logs/` as a
whole can exceed those figures.

**Run-log cap.** A run log is checked when its component starts and at each console maintenance
pass (every 60 s on a box with the access point or while a web-server Apply or PKI normalisation is
pending, else every 300 s). Above 8 MiB its last 1 MiB, from just after the first newline in it, is
written to `start-<comp>[-<band>][-<rid>].prev.log` (replacing the previous one) and the run log is
emptied; the running process keeps writing to it. A window that starts on a line start loses that
line; a last line without a newline is kept; a 1 MiB window without a newline keeps nothing. Lines
written during the cut can be lost. A failed cut (a full disk, say) leaves the run log unchanged,
and at a start LHPC appends one line saying the cut was skipped; a log another cut holds is left
for the next check. The 8 MiB is a trigger, not a maximum: a log grows by what is written between
checks, and without a running console only the cut at start applies. RF logs and job logs are not
cut this way. The cut relies on the process writing through LHPC's append-mode descriptor; a
custom launcher that re-opens its run log without append mode writes at its old offset, so the
file grows holes and is cut again later.

**The controller's own logs** are checked the same way at each console pass (not at a start):
`lhpc-web.log`, `lhpc-selfupdate.log`, `lhpc-boot-restore.log`, `lhpc-nginx-restart.log` (written by
their units) and `nginx-error.log`, `nginx-access.log`. Their older part is `<name>.prev.log`; with
the console stopped nothing cuts them.

### RF logs

The RF logs are per radio: what a stack's radio heard and sent, one line per frame, written by the
stack's own process at its radio boundary, kept across restarts. The daemon's file is
`logs/<rid>/rf-daemon.log`, an instance's `logs/<rid>/rf-<stack>.log`; a one-node stack (Reticulum)
writes one `logs/rf-reticulum.log`. The registry in
`lhpc/core/rflog.py` (six stacks) is the **only** authorization for the log page, its rows,
switches and Clear: a file absent from it is never an RF log, whatever its name. `rf_log` is each
instance's own switch (`config/stacks/<stack>@<rid>.toml`) in the owner's Settings (group *RF-Logs*;
the daemon has no Settings form), read at the writer's next start; the log page and the CLI set it
on every instance of the stack at once. Graywolf uses the kiss TNC's switch.

Retention, per job: the writer copy-truncates at 5 MB into `<job>.1` (the inode never changes, so
Clear — truncate in place, delete `.1` — is safe under a running writer), keeping at most ~10 MB
per file. The viewer reads `.1` + the live file as one. RF logs are outside
the job-log pruning; a roll or Clear holds a per-job lock in `state/locks/`. **Meshtastic** is the
exception: its log is meshtasticd's own `TraceFile` (per-packet JSON; a `develop` build also writes
the node's other trace lines, [Meshtastic](stacks/meshtastic.md#settings)), which the node only
appends to, so lhpc rolls it when over the cap (keeping the last ~5 MB in `.1`) at stack start,
when a page read finds it over, and at each console pass; a failed roll is retried at the next
check. Between checks it grows by what the node writes.

**The log page** (`/logs/<writer>?job=<file>[&radio=<rid>]`) serves every RF log. Each dashboard radio card
links it under the daemon control: the radio's daemon log, then *RF log:* the radio's daemon file and
the file of each registered stack on that radio. Under the header, a radio row lists every enabled
radio (a pill opens that radio's own file where the stack writes one per radio; Reticulum's one file stays the
same); a stack row lists the shown radio's RF logs (its
daemon's file, then every stack whose components declare the radio's band, in registry order). The
shown radio is the `radio` query arg, else the file's own radio, else one the stack runs on. A `band`
query arg is refused by name (400, "use radio=<rid>"); a `radio` that is no radio of the hardware
list is a 404. The table shows one row per frame, oldest first;
a header tap sorts, a second reverses. Columns are per browser (default *dir*, *ascii*,
*decoded*); *Raw* shows the file as the CLI prints it; a row tap expands its payload. Rows come from
`GET /api/rflog/<writer>?job=…` (parsed by `rflog.parse_line`; an unknown line is still a row with
its raw text). Column and sort choices live in the browser's `localStorage`
(`lhpc.rflog2.<file>`); Decrypt is never remembered. At the bottom, in this order: **Stack RF
Logging** (saves the shown stack's switch on its config owner, the key Settings saves; "restart
required" while the writer runs), **Clear stack RF log** (empties the file, removes its `.1`),
**Global RF Logging** (every stack's switch; reads *on*, *off* or *mixed*), **Clear all RF logs**
(every registered file and every radio's own `<rid>/` file, each under its own lock; a radio
directory it cannot read is named as not cleared; run logs untouched). CLI:
[`lhpc rflog`](cli.md#rflog).

**Decrypt.** For meshtastic, meshcore and reticulum the log page has a **Decrypt** toggle below the
stack row; the CLI has `lhpc rflog <stack> --decrypt [--follow]`. Both run a decoder
(`lhpc/data/rfdecode/`) under the stack's own interpreter, where its libraries and keys are:

- **meshtastic** (the managed CLI venv): channel traffic with the PSKs in
  `state/meshtasticd/prefs/channels.proto` (LongFast's is public) and the node's AES-CTR; public-key
  direct messages to and from this node with its key in `prefs/config.proto` and the peer's in
  `prefs/nodes.proto` (X25519 → SHA-256 → AES-256-CCM, the firmware's nonce).
- **meshcore** (openHop's venv): the identity seed in `config/secrets/`, contacts and channel keys
  in `state/meshcore/companion.db` (or the repeater's store, by `mode`; the Public channel key is
  built in). Opens adverts, channel text and data, and every pairwise frame this node is one end of
  (direct messages, requests, responses, path returns, anonymous requests to it; a login shows as a
  login, never its password).
- **reticulum** (LXMF's venv, or the RNS venv before `lxmd` is built): the LoRa interface's IFAC in
  `state/reticulum/config` and MeshChat's identity and ratchets in `state/meshchat/`. Opens
  announces, path requests and single packets to this box; link traffic and relayed packets are
  undecryptable and say so.

What this node's own secrets can open is opened; a frame between two other nodes stays closed. A
frame the keys cannot open is `no-key`, one nobody could open `undecryptable`, a non-frame
`malformed`; every row keeps its raw line.

No key is copied or passed on argv or in the environment (the decoder opens the files itself, as
`lhpc`; reading a SQLite store touches its `-wal`/`-shm` files). No decoded text is written
(`logs/`, `state/`; the access log sees the URL only; `Cache-Control: no-store`). The console keeps
at most 2000 decoded records per job in memory, gone with a restart; a `no-key` frame is retried
after 30 s, so a key that appears later is picked up. The decoder is bounded (10 s wall clock,
1 MB of accepted output, one run at a time per job; concurrent polls share it) and its protocol is
checked line for line (N frames in, N results out, keys matching), so a broken decoder is one typed
error on the page and the terminal; so is an unbuilt stack.
