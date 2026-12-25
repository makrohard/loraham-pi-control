"""Mixin of ControllerService: source update, uninstall, clean and check, upstream releases, power, tasks."""
from __future__ import annotations

import json
import re
import stat
import time
from pathlib import Path
from typing import ClassVar

from . import (
    build_plan,
    commands,
    instances,
    power,
    restart_required,
    runtime_fs,
    source_fs,
    source_registry,
    stable_lane,
    stackupdates,
    task_hide,
    utcstamp,
    validators,
    web_client,
)
from .install import new_source_active
from .model import UP_STATES, RunState
from .paths import PathContainmentError
from .service_base import (
    TXN_BLOCKED_REMEDY,
    ActionResult,
    AdmissionRefused,
    SourceTxnBlocked,
    admission_refusal,
    busy_remedy,
)
from .snapshot_memo import invalidates_snapshot

# Timeout of the upstream package fetch of a component that declares no build_timeout.
UPSTREAM_FETCH_TIMEOUT_S = 900.0

# ---- upstream release tracking: pure helpers -------------------------------------------------

def _version_key(v: str):
    """An orderable key of a release version, `(release numbers, is_release)`: of each dotted segment the leading digits
    ("0-rc1" -> 0), and is_release 0 for a "-rc1" or "+meta" suffix, so that a release sorts above its own
    pre-releases."""
    raw = str(v).strip().lstrip("v")
    release = raw.split("-", 1)[0].split("+", 1)[0]
    nums = []
    for part in release.split("."):
        digits = ""
        for ch in part:
            if ch.isdigit():
                digits += ch
            else:
                break
        nums.append(int(digits) if digits else 0)
    return (tuple(nums), 1 if raw == release else 0)   # suffix present -> pre-release, lower


def _upstream_cache_path(paths, stack_id: str):
    safe = validators.path_component(stack_id, field="upstream cache stack")
    return paths.under("state", f"{safe}-upstream.json")


class MaintenanceOpsMixin:

    def _binary_unsafe(self, comp) -> bool:    # covered by a binary with an unsafe receipt
        spec = self.binary_spec(sid := self.stack_of(comp.id) or comp.id) if getattr(self, "binary_spec", None) else None
        return spec is not None and comp.id in spec.covers and self.binary_receipt_state(sid)[0] == "unsafe"

    def _update_probe(self, comp, stable_target=None, planned=None) -> dict:
        """NETWORK. The lane verdict of one component, as a `stackupdates` entry; the checkout is not touched.
        `local_head_at_check` and `lane_key` (the other inputs, read before the probe) tie it to what it describes.
        `unknown`: nothing to compare (no remote, not installed, an invalid remote). `error`: the check failed."""
        lhpc = stackupdates.lhpc_heads(self._paths)
        # The key first: an input that changes during the probe then leaves a key that no longer matches.
        key = stackupdates.lane_key(self, comp, self._binary_lane(comp), lhpc) if comp else ""
        return {**self._lane_probe(comp, stable_target, planned, lhpc), "lane_key": key}

    def _binary_lane(self, comp) -> bool:     # covered by a binary
        return bool(comp is not None and getattr(comp, "source", None) is not None
                    and getattr(self, "binary_covers", None) and self.binary_covers(comp.id))

    def _lane_probe(self, comp, stable_target, planned, lhpc) -> dict:
        entry = {"remote": "", "source_path": "", "local_head_at_check": "", "upstream_head": ""}
        unsafe = comp is not None and self._binary_unsafe(comp)
        if self._binary_lane(comp):                    # from the binary lane's target (the index), not its clone
            sid = self.stack_of(comp.id) or comp.id
            fresh = self.binary_freshness(sid)
            _st, rec, _why = self.binary_receipt_state(sid)
            # Tied to the receipt's commit of this component.
            return {**entry, "source_path": comp.source.path, "channel": "binary",
                    **({"why": fresh["why"]} if fresh.get("why") else {}),
                    "local_head_at_check": rec.components.get(comp.id, "") if rec else "",
                    # States other than current and behind mean "could not check".
                    "status": {"current": stackupdates.UP_TO_DATE, "behind": stackupdates.BEHIND}.get(
                        fresh["state"], stackupdates.ERROR)}
        if comp is None or comp.source is None:
            return {**entry, "status": stackupdates.UNKNOWN}
        entry["source_path"] = comp.source.path
        src = self._paths.resolve_source(comp.source.path)
        if not source_fs.source_present(self._paths, src):
            return {**entry, "status": stackupdates.UNKNOWN}      # not installed
        run = self._system.runner.run
        # The local head first: each verdict below is tied to it, "unknown" and a failed remote check too.
        loc = run(["git", "-C", str(src), "rev-parse", "HEAD"], timeout=5.0)
        local_sha = entry["local_head_at_check"] = loc.stdout.strip() if loc.returncode == 0 else ""
        remote = self.config().remotes.get(comp.id) or comp.source.remote
        # The remote can be a hand-edited override: an invalid one must not reach `git ls-remote`.
        from . import validators
        try:
            remote = validators.remote_url(remote or "", field="remote") if comp.source.remote else ""
        except validators.ValidationError:
            return {**entry, "status": stackupdates.UNKNOWN}
        if not remote:
            return {**entry, "status": stackupdates.UNKNOWN}
        if not local_sha:
            return {**entry, "status": stackupdates.ERROR}        # not a repo / broken checkout
        entry["remote"] = remote
        rec = source_registry.read_record(self._paths, comp.source.path)
        if unsafe:                                     # the start refuses it too: could not check, at the clone's head
            return {**entry, "status": stackupdates.ERROR}
        stable = planned is not None or (rec is not None and rec.selector == "stable" and not comp.source.artifact)
        pinned = "" if stable else stackupdates.pinned_target(self._paths, comp)
        target, branch = stable_target or stable_lane.resolver(run, self._paths), comp.source.branch   # one per both
        if stable:
            sref = planned or target(remote, branch)
            if not sref.sha:
                return {**entry, "status": stackupdates.ERROR}    # tags or releases not read: could not check
            want, mirror = sref.sha, sref.history
        elif pinned:                                   # this manifest's pin: local, the checkout answers
            want, mirror = pinned, None
        else:                                          # the dev branch tip; its history only for the ancestry
            want = stable_lane.remote_tip(run, remote, comp.source.dev_branch or "HEAD", 12.0)
            if not want:
                return {**entry, "status": stackupdates.ERROR}        # unreachable / no such branch
            mirror = target.history(remote, comp.source.dev_branch)[0]
        entry["upstream_head"] = want
        has = stable_lane.contains(run, mirror and Path(mirror), src, local_sha, want)
        entry["status"] = stackupdates.ERROR if has is None else stackupdates.UP_TO_DATE if has else stackupdates.BEHIND
        if pinned and local_sha == pinned and stackupdates.next_lhpc_pins(self._paths, run, lhpc).get(comp.id, pinned) != pinned:
            entry["status"] = stackupdates.LHPC_FIRST              # only for a pinned source
        return entry

    def update_status(self, comp, stable_ref=None) -> str:
        """The live verdict for the dry run of `update()`. `stable_ref`, the operation's stable target, is used whatever
        lane is recorded."""
        return self._update_probe(comp, planned=stable_ref)["status"]

    def _source_check_targets(self, target: str):
        """(components, error) for a source check. Chosen by their source, not by `run_argv`: a library like `radiolib`
        has a remote to compare and nothing to run."""
        def _with_source(comps):
            return [c for c in comps if c.source and c.source.remote]
        if not target:
            out = []
            for s in self.stacks():
                out += _with_source(s.components)
            return out, None
        s = self.stack(target)
        if s is not None:
            return _with_source(s.components), None
        for st in self.stacks():
            c = st.component(target)
            if c is not None:
                return _with_source([c]), None
        return [], f"Unknown stack or component '{target}'."

    @invalidates_snapshot
    def source_check(self, target: str = "") -> ActionResult:
        """NETWORK: check the selected components and record the verdicts in `state/stackupdates.json`. Not for a GET
        route."""
        comps, err = self._source_check_targets(target)
        if err:
            return ActionResult(False, err, next_commands=["lhpc list"])
        fetched = stackupdates.fetched_releases(self, target)      # {name: verdict}: they have no source to probe
        if not (comps or fetched):
            return ActionResult(True, f"Nothing to check for '{target or 'all'}' — no component declares a source "
                                "remote.", data={k: [] for _line, k in stackupdates.SWEEP_LINES})
        # An uninstalled optional component is excused from a stack check unless required for a build.
        excused = set()
        if not target or self.stack(target) is not None:           # not a component asked for by name
            # As `update()` draws it: a hard build dependency is not excused (RadioLib is `optional`, the daemon needs
            # it).
            required = {dep for c in comps if not c.optional for dep in c.build_requires}
            excused = {c.id for c in comps if not self._stack_scope_keeps(c, required)}
        results, details, stable_target = {}, [], stable_lane.resolver(self._system.runner.run, self._paths)
        counts = {v: [*fetched.values()].count(v) for v in (stackupdates.BEHIND, stackupdates.UP_TO_DATE,
                  stackupdates.LHPC_FIRST, stackupdates.UNKNOWN, stackupdates.ERROR)}
        excused_counts = {stackupdates.UNKNOWN: 0, stackupdates.ERROR: 0}
        for c in comps:
            entry = results[c.id] = self._update_probe(c, stable_target)
            counts[entry["status"]] = counts.get(entry["status"], 0) + 1
            note = stackupdates.label(entry["status"]) + (f" — {entry['why']}" if entry.get("why") else "")
            if c.id in excused:
                if entry["status"] in excused_counts:
                    excused_counts[entry["status"]] += 1
                note += " (optional, not installed — not counted)"
            details.append(f"  {c.id}: {note}")
        if results:                      # a fetched release has no entry: its check does not date the sources' ones
            stackupdates.record(self._paths, results)
        n = len(comps) + len(fetched)
        behind, uptodate, first = (counts[v] for v in (stackupdates.BEHIND, stackupdates.UP_TO_DATE, stackupdates.LHPC_FIRST))
        # Without the excused optionals; the summary uses these too.
        errs = counts[stackupdates.ERROR] - excused_counts[stackupdates.ERROR]
        unknown = counts[stackupdates.UNKNOWN] - excused_counts[stackupdates.UNKNOWN]
        excused_unresolved = sum(excused_counts.values())
        who = target or "all"
        # One unknown or error that is not excused makes the result not ok.
        # The summary's order: an update, LHPC first, could not check, up to date.
        rest = ((f" {first} need LHPC updated first." if behind and first else "") + (
            f" {errs} could not be checked — see details." if errs else f" {unknown} not comparable." if unknown else ""))
        if behind or first:
            summary = (f"{behind} of {n} source(s) have an update for '{who}'." if behind else
                       f"{first} of {n} source(s) need LHPC updated first for '{who}' (lhpc self-update --apply).") + rest
        elif errs:
            summary = f"{errs} of {n} source(s) could not be checked for '{who}' — see details."
        elif uptodate and unknown:
            summary = f"{uptodate} up to date, {unknown} unknown/not comparable for '{who}'."
        elif uptodate:
            summary = f"All checked sources are up to date for '{who}'."
            if excused_unresolved:
                summary += f" {excused_unresolved} optional not installed."
        else:
            summary = (f"No installed/comparable sources could be checked for '{who}' — "
                       f"{unknown} unknown/not comparable.")
        def stacks(hit):        # the stacks with a component that `hit(status, c)` selects
            return sorted({self.stack_of(c.id) or c.id for c in comps if hit(results[c.id]["status"], c)})
        def unchecked(status, c):   # the probe failed, or an INSTALLED source (or unsafe binary) had nothing to compare
            return status == stackupdates.ERROR or (status == stackupdates.UNKNOWN and (self._binary_unsafe(c) or
                source_fs.source_present(self._paths, self._paths.resolve_source(c.source.path))))
        details += [f"  {name}: {stackupdates.label(verdict)}" for name, verdict in fetched.items()]
        return ActionResult(errs + unknown == 0, summary, details=details, data={
            "counts": counts, "checked": n, "excused": sorted(excused), "stacks_unchecked": stacks(unchecked),
            "stacks_behind": sorted(stacks(lambda status, _c: status == stackupdates.BEHIND) + [
                name for name, verdict in fetched.items() if verdict == stackupdates.BEHIND]),
            "stacks_lhpc_first": stacks(lambda status, _c: status == stackupdates.LHPC_FIRST)})

    def source_check_view(self) -> dict:
        """Cached, network-free freshness view for GET pages: `{checked_at, components}`."""
        return stackupdates.view(self._paths)


    def _with_source(self, target: str):
        """All (stack, component) under `target` that declare a source."""
        out = []
        for s in self.stacks():
            if target and s.id != target and s.component(target) is None:
                continue
            for c in s.components:
                if c.source is None:
                    continue
                if target and s.id != target and c.id != target:
                    continue
                out.append((s, c))
        return out

    def _source_consumers(self) -> dict:
        """The component ids that consume each source path: by their own source, or by a `build_requires` edge (the
        daemon builds with src/RadioLib, so radiolib alone cannot be uninstalled under it)."""
        comp_index = {c.id: c for s in self.stacks() for c in s.components}
        consumers: dict[str, set] = {}
        for s in self.stacks():
            for c in s.components:
                if c.source:
                    consumers.setdefault(c.source.path, set()).add(c.id)
                for dep_id in c.build_requires:
                    dep = comp_index.get(dep_id)
                    if dep is not None and dep.source is not None:  # noqa: SIM102
                        # the edge counts only while the consumer's own source, if any, is installed
                        if c.source is None or source_fs.source_present(
                                self._paths, self._paths.resolve_source(c.source.path)):
                            consumers.setdefault(dep.source.path, set()).add(c.id)
        return consumers

    def _path_declarers(self, source_path: str) -> list:
        """Every manifest component that declares `source_path` as its own source."""
        return [c for st in self.stacks() for c in st.components
                if c.source and c.source.path == source_path]

    def _effective_remote(self, comp) -> str:
        return (self.config().remotes.get(comp.id)
                or (comp.source.remote if comp.source else "") or "")

    def _shared_remote_conflict(self, source_path: str) -> str | None:
        """One checkout has one remote: a text when the effective remotes of the components that declare `source_path`
        differ, else None. The checkout must not be changed then."""
        seen: dict = {}
        for c in self._path_declarers(source_path):
            seen.setdefault(source_registry.norm_remote(self._effective_remote(c)),
                            []).append(c.id)
        if len(seen) <= 1:
            return None
        parts = "; ".join(f"{', '.join(cids)} -> {norm or '(none)'}"
                          for norm, cids in sorted(seen.items()))
        return (f"conflicting effective remotes for shared source {source_path!r} "
                f"({parts}) — set ONE remote for all of its components before mutating it")

    def _op_seam(self, point: str) -> None:
        """Test seam without an effect: tests patch it to inject events at points of an applied update, uninstall or
        clean."""

    def _adopt_dev_fallback(self, inst, comp, source: str, resolved, force: bool,
                            locked: bool, accept_head: str = ""):
        """Adopt a source. A failed `dev` adoption is retried once at the manifest pin, if there is one, and the detail
        says so."""
        ok = {"accept_head": accept_head} if accept_head else {}           # the HEAD a confirmed move named
        a = inst.adopt_source(comp, force=force, source=source,
                              pinned_expected=resolved, locked=locked, **ok)
        if a.status != "failed" or source != "dev":
            return a
        fb = self._dev_fallback_expected(comp)
        if not fb[0]:
            return a
        a2 = inst.adopt_source(comp, force=force, source="pinned",         # no waiver: the pin is not the
                               pinned_expected=fb, locked=locked)          # target the warning named
        if a2.status != "failed":
            a2.detail = (f"dev unreachable ({a.detail}) — FELL BACK to "
                         f"{fb[1]}: {a2.detail}")
        else:
            a2.detail = (f"dev failed ({a.detail}); pinned fallback also "
                         f"failed: {a2.detail}")
        return a2

    @staticmethod
    def _dev_fallback_expected(comp) -> tuple:
        """The manifest pin as the fallback when `dev` is unreachable; ("", "") without one, the dev refusal then
        stands."""
        if comp.source.pin_commit:
            return (comp.source.pin_commit, "fallback: manifest pin (dev unreachable)")
        return ("", "")

    def _frozen_ref(self, comp, source: str) -> tuple:
        """Resolve the commit of a dev, stable or artifact source at plan time, without touching the checkout (`git
        ls-remote`; stable also fetches its history mirror): ((sha, label), "") or ((None, None), reason)."""

        from . import validators
        spec = comp.source
        remote = self.config().remotes.get(comp.id) or spec.remote
        try:
            remote = validators.remote_url(remote or "", field="remote")
        except validators.ValidationError as exc:
            return (None, None), f"invalid remote ({exc})"
        if not remote:
            return (None, None), "no remote configured"
        run = self._system.runner.run
        if spec.artifact or source == "dev":
            # An artifact uses HEAD, dev the configured branch or HEAD.
            ref = "HEAD" if spec.artifact else (spec.dev_branch or "HEAD")
            sha = stable_lane.remote_tip(run, remote, ref, 15.0, again=True)
            if not sha:
                return (None, None), f"could not resolve {ref!r} on {remote}"
            label = ("declared artifact (default branch)" if spec.artifact
                     else f"development branch {ref}")
            return (sha, f"frozen: {label} @ {sha[:9]}"), ""
        return stable_lane.resolve(run, remote, spec.branch, self._paths, again=True).frozen()   # stable: the lane's target

    def _plan_source_groups(self, items, source: str, freeze: bool = False,
                            stable_refs: dict | None = None) -> tuple:
        """One plan for an install or update over `items` [(stack, comp)], grouped by source path. The components of one
        path must resolve to the same identity: selector, artifact form, effective remote and branch.

        Returns (groups, None) with groups = ordered [(path, comp, selector, (expected, label))], or (None, conflicts).
        One conflict blocks the whole plan."""
        from . import source_registry
        # `source`: one selector, or `source_of(stack_id, comp)`.
        _sel = source if callable(source) else (lambda _sid, _comp, _s=source: _s)
        by_path: dict = {}
        for st, comp in items:
            spec = comp.source
            sel = _sel(st.id, comp)
            resolved = ("", "")                           # pinned: the manifest pin
            ident = (sel, bool(spec.artifact),                # the branch too: one path, one line of history
                     source_registry.norm_remote(self._effective_remote(comp)), spec.branch, resolved)
            by_path.setdefault(spec.path, []).append((st, comp, sel, ident, resolved))
        groups, conflicts = [], []
        frozen_cache = {("stable", self._effective_remote(m[1]), m[1].source.branch): stable_refs[p].frozen()  # ONE per
                        for p, ms in by_path.items() if p in (stable_refs or {}) for m in ms} | {   # remote and branch
            p: r.frozen() for p, r in (stable_refs or {}).items()}
        for path, members in by_path.items():
            idents = {m[3] for m in members}
            if len(idents) > 1:
                who = ", ".join(f"{st.id}/{c.id} ({sel})" for st, c, sel, _, _ in members)
                conflicts.append(f"shared source {path!r}: targeted consumers ({who}) "
                                 "resolve to incompatible source identities (selector/"
                                 "remote) — resolve before installing/updating")
                continue
            st, comp, sel, _, resolved = members[0]
            # A stable group is resolved here also unfrozen; a binary row installs its artifact, not this commit.
            if (freeze or sel == "stable") and sel != self.BINARY_CHANNEL and not resolved[0] and (sel != "pinned" or comp.source.artifact):
                # An artifact is resolved for a pinned selector too. One lookup per path; stable paths that the
                # gate did not read share one per remote and branch.
                once = (("stable", self._effective_remote(comp), comp.source.branch) if sel == "stable"
                        and not comp.source.artifact and path not in (stable_refs or {}) else path)
                (fz, why) = frozen_cache.get(once) or frozen_cache.setdefault(once, self._frozen_ref(comp, sel))
                if fz[0] is None:
                    # dev falls back to the manifest pin; the label says so
                    fb = self._dev_fallback_expected(comp)
                    if sel == "dev" and fb[0]:
                        resolved = fb
                    elif freeze or stable_lane.is_final(why) or why.startswith(stable_lane.TRY_LATER):   # an
                        # unverified release read installs nothing; an unreadable remote: the local fallback decides
                        conflicts.append(f"source {path!r}: exact {sel} resolution "
                                         f"failed — {why}")
                        continue
                else:
                    resolved = fz
            groups.append((path, comp, sel, resolved))
        if conflicts:
            return None, conflicts
        return groups, None

    def deps_report(self, stack_id: str) -> dict:
        """The dependency rows of a stack, `{system|build|runtime: [DepItem...]}`. Read-only."""
        from . import deps
        comp_index = {c.id: c for s in self.stacks() for c in s.components}
        # `classify` is the predicate of the start gate too, so this report and a start refusal agree on a runtime
        # dependency that the binary manages.
        report = deps.stack_report(self._lifecycle(), self._paths, instances.stacks_in_use(self),
                                   stack_id, comp_index, build_free=self.binary_covers,
                                   classify=self.binary_requirement_class,
                                   artifact_note=self.ARTIFACT_MISSING_NOTE,
                                   artifact_repair=self.binary_artifact_repair,
                                   source_of=lambda c: deps.requirement_source(self, c),
                                   device_reason=lambda st, req: instances.device_reason(self, st, req))
        return deps.grouped(report)

    def _declared_dep_scopes(self) -> tuple[list[str], list[str], list[str]]:
        """The declared dependency commands for the bootstrap script, as (core, gui-only, gps-only).

        A command is gui-only when all its declarations are: a package marked `gui` on one component stays in the
        default bootstrap for another one that needs it headless."""
        core: list[str] = []
        gui: list[str] = []
        gps: list[str] = []
        gui_only: dict[str, bool] = {}

        def _add(cmd: str, is_gui: bool) -> None:
            if not cmd or "-m pip install" in cmd:    # goes into a venv, not onto the system
                return
            if cmd in gui_only:
                gui_only[cmd] = gui_only[cmd] and is_gui        # AND-merge: core wins
                return
            gui_only[cmd] = is_gui
            (gui if is_gui else core).append(cmd)

        for grp in self.controller_system_deps():
            for d in grp["deps"]:
                # `bootstrap: False`: the bootstrap script has its own step for these, and the power rule's command
                # embeds this box's username.
                if d.get("bootstrap", True) is False:
                    continue
                _add(d.get("install", ""), False)
        for s in self.stacks():
            for c in s.components:
                for req in c.requires:
                    if getattr(req, "provisioned", False):
                        continue
                    # gpsd is needed only when the position source is a gpsd on this box, and a fresh box has no GPS
                    # setting yet: its command goes into the --with-gps block, not into the default one.
                    if getattr(req, "gps", False):
                        if req.install and req.install not in gps:
                            gps.append(req.install)
                        continue
                    _add(req.install, bool(getattr(req, "gui", False)))
        # A command first seen as GUI can be core by a later declaration.
        core = [c for c in core + gui if not gui_only[c]]
        gui = [c for c in gui if gui_only[c]]
        return core, gui, gps

    # --- power controls (dashboard Reboot / Shut down) ---------------------------------------
    # The pending marker refuses new task admissions for this long (boot-relative seconds). The trigger's own bound
    # (sleep 1.5 s, then `timeout -k 5s 90s`) is shorter.
    POWER_PENDING_TTL_S: ClassVar[float] = 120.0

    # A verdict is cached this long, yes and no: a revoked rule must not keep the buttons.
    _POWER_REPROBE_S: ClassVar[float] = 60.0

    def _power_verdict(self, kind: str) -> str:
        """logind's CanReboot/CanPowerOff answer for this process's user (yes, no, challenge or na), "" on any
        failure."""
        r = self._system.runner.run(
            ["busctl", "--timeout=5", "call", "org.freedesktop.login1",
             "/org/freedesktop/login1", "org.freedesktop.login1.Manager",
             power.POWER_KINDS[kind]], 8.0)
        return power.parse_busctl_verdict(getattr(r, "returncode", 1),
                                          getattr(r, "stdout", "") or "")

    def _power_authorized(self, kind: str) -> bool:
        """The cached logind verdict for one action, for the buttons, the /power routes and the dependency panel. logind
        is asked because the rule file cannot be checked: Debian's /etc/polkit-1/rules.d is closed to the operator. One
        entry per action: a box may authorize reboot but not power-off."""
        now = time.monotonic()
        cache = getattr(self, "_power_auth_cache", None) or {}
        hit = cache.get(kind)
        if hit is not None and now - hit[1] < self._POWER_REPROBE_S:
            return hit[0]
        ok = self._power_verdict(kind) == "yes"
        cache[kind] = (ok, now)
        self._power_auth_cache = cache
        return ok

    def power_supported(self, kind: str | None = None) -> bool:
        """Gates the power UI: busctl and systemctl are there and logind allows `kind`. `kind=None` (the dependency
        panel) asks for every action, so a partial grant keeps the copybox."""
        fs = self._system.fs
        if not (any(fs.exists(p) for p in ("/usr/bin/busctl", "/bin/busctl"))
                and any(fs.exists(p) for p in ("/usr/bin/systemctl", "/bin/systemctl"))):
            return False
        kinds = power.POWER_KINDS if kind is None else (kind,)
        return all(self._power_authorized(k) for k in kinds)

    def _power_pending_path(self):
        return self._paths.under("state", "power-pending.json")

    def _power_pending_blocked(self) -> tuple[str, str] | None:
        """(reason, tag) when a pending or unverifiable power marker blocks admission, else None: the shutdown would
        kill the task. The age is taken from the uptime, as the Pi's wall clock jumps after boot. An expired marker or
        one of another boot is removed."""
        p = self._power_pending_path()
        try:
            if not p.exists():
                return None
        except OSError:
            return ("the power-pending marker could not be checked — refusing new work",
                    "power-pending")
        try:
            kind, bid, up0 = power.parse_pending_marker(
                runtime_fs.read_text_regular(self._paths, p, max_bytes=4096) or "")
        except Exception:
            return (f"a power-request marker is unreadable ({p}) — refusing new work; inspect "
                    "it and delete it if it is stale", "power-pending")
        from .lifecycle import current_boot_id
        cur = current_boot_id()
        if not cur:
            # The marker may be of this boot with the action still to come: refuse and keep it.
            return (f"a {kind} may be pending and this boot's identity cannot be read — "
                    "refusing new work", "power-pending")
        if bid != cur:
            self._safe_unlink(p)              # another boot's marker
            return None
        try:
            now_up = float((self._system.fs.read_text("/proc/uptime", 128) or "").split()[0])
        except (OSError, ValueError, IndexError):
            return (f"a {kind} of this box is pending and its age cannot be determined — "
                    "refusing new work", "power-pending")
        if now_up - up0 < self.POWER_PENDING_TTL_S:
            return (f"a {kind} of this box is pending (requested {max(0, int(now_up - up0))}s "
                    "ago) — not starting work the shutdown would kill", "power-pending")
        self._safe_unlink(p)                  # expired
        return None

    @invalidates_snapshot
    def power_action(self, kind: str, apply: bool = False, client: str = "") -> ActionResult:
        """The dashboard's Reboot / Shut down through logind. The dry run gives the confirm page's plan. Apply runs
        under the task admission: it asks logind for the authorization, writes the pending marker and spawns the delayed
        trigger, detached so that the page can answer first. `client` goes into `power_record`."""
        if kind not in power.POWER_KINDS:
            return ActionResult(False, f"unknown power action {kind!r} (reboot | poweroff)")
        running = sorted(s.id for s in self.stacks() if self.stack_running(s.id))
        verb = "Reboot" if kind == "reboot" else "Shut down"
        if not apply:
            details = [f"  [running] {sid}" for sid in running] or ["  (no stacks running)"]
            details.append("  [note] running stacks come back via boot-restore after power-on"
                           if kind == "reboot" else
                           "  [note] you need PHYSICAL access to power the box back on — safe "
                           "to unplug once shutdown completes; running stacks come back via "
                           "boot-restore on the next power-on")
            if kind == "reboot":
                # A rebooting AP box looks shut down: its Wi-Fi is gone for a while and a phone may join another
                # network.
                details.append("  [note] if you are on this box's Wi-Fi AP, it disappears for a "
                               "minute or two during the reboot — re-join it afterwards")
                from . import ap_switch
                if gone := ap_switch.after_restart(self):
                    details.append(f"  [warn] {gone}")
            return ActionResult(True, f"{verb} this box?", details=details)
        from . import reslock
        try:
            with self._admission_guard("power", kind):
                return self._power_apply_locked(kind, verb, running, client)
        except AdmissionRefused as _adm:
            return admission_refusal(_adm)
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"Cannot {kind}: {busy}")

    def _power_apply_locked(self, kind: str, verb: str, running: list, client: str = "") -> ActionResult:
        import getpass as _getpass

        from . import deps as deps_mod
        from . import power_record
        from .lifecycle import current_boot_id
        boot_id = current_boot_id()
        if not boot_id:
            return ActionResult(False, f"Cannot {kind}: the boot id is unavailable")
        # Asked now, not taken from the cache; asking has no side effects.
        verdict = self._power_verdict(kind)
        _c = getattr(self, "_power_auth_cache", None) or {}
        _c[kind] = (verdict == "yes", time.monotonic())
        self._power_auth_cache = _c
        if verdict != "yes":
            why = (f"logind answered {verdict!r}" if verdict
                   else "the logind authorization check failed")
            fix = deps_mod.power_rule_install_cmd(_getpass.getuser())
            return ActionResult(
                False,
                f"Cannot {kind}: {why} — this box does not authorize the operator for it.",
                details=["  re-install the authorization, then retry:",
                         *(f"    {ln}" for ln in fix.splitlines())])
        # The marker before the trigger: no task is admitted between the two.
        marker = self._power_pending_path()
        try:
            up0 = float((self._system.fs.read_text("/proc/uptime", 128) or "").split()[0])
        except (OSError, ValueError, IndexError):
            return ActionResult(False, f"Cannot {kind}: /proc/uptime is unreadable")
        try:
            runtime_fs.atomic_write(self._paths, marker,
                                    power.pending_marker_payload(kind, boot_id, up0), 0o600)
        except (OSError, PathContainmentError) as exc:
            return ActionResult(False, f"Cannot {kind}: could not record the pending action "
                                       f"({exc}) — nothing was triggered")
        # Detached and delayed, so that the page can answer first.
        log_path, argv = self._paths.under("logs", f"power-{kind}.log"), power.power_trigger_argv(kind)
        _rec, rec_err = power_record.write(self._paths, kind, client)
        try:
            pid = self._lifecycle()._spawn(argv, log_path)
        except (OSError, PathContainmentError) as exc:
            self._safe_unlink(marker)
            return ActionResult(False, f"Cannot {kind}: the trigger could not be started "
                                       f"({exc}) — nothing was triggered")
        if pid is None:
            self._safe_unlink(marker)
            return ActionResult(False, f"Cannot {kind}: the trigger could not be started — nothing was triggered")
        notes = [f"  [running] {sid}" for sid in running] + [f"  [warn] power record not written ({rec_err})"] * bool(rec_err)
        notes.append(f"  [log] failures after authorization land ONLY in {log_path}")
        if kind == "reboot":
            notes.append("  [note] running stacks come back via boot-restore")
        return ActionResult(True, f"{verb} requested — the console will go dark shortly.",
                            details=notes)

    # ---- upstream release tracking (fetched packages that declare `release_repo`) ---------------

    def fetched_version_state(self, target: str) -> dict:
        """`{installed, pinned, has_update}` of a main component that is fetched and has no source, else {}. Pinned is
        the version in the manifest's build marker name (`.lhpc-built-<version>`), installed the one in the tree."""
        s = self.stack(target)
        main = s.main_component if s else None
        if main is None or main.source or not main.build_marker:
            return {}
        prefix = ".lhpc-built-"
        marker_name = main.build_marker.rsplit("/", 1)[-1]
        if not marker_name.startswith(prefix):
            return {}
        pinned = marker_name[len(prefix):]
        build_dir = main.build_marker.split("/")[:-1]
        # The version that the fetch script recorded in the tree, which an upstream update moves; the marker name on
        # disk is the fallback.
        installed = ""
        try:
            stamp = self._paths.under(*build_dir, ".lhpc-graywolf-version")
            installed = (runtime_fs.read_text_regular(self._paths, stamp, max_bytes=128)
                         or "").split()[0] if stamp.exists() else ""
        except (OSError, ValueError, IndexError, PathContainmentError):
            installed = ""
        if not installed:
            try:
                d = self._paths.under(*build_dir)
                if d.is_dir():
                    for pth in sorted(d.glob(prefix + "*")):
                        installed = pth.name[len(prefix):]
                        break
            except (OSError, PathContainmentError):
                pass
        # `has_update`, not `update`: in Jinja `dict.update` is the built-in method, always true. Only a pin ahead of
        # the installed version counts: after an upstream update the operator must not be offered a downgrade.
        return {"installed": installed, "pinned": pinned,
                "has_update": bool(installed and _version_key(pinned)
                                   > _version_key(installed))}

    def graywolf_upstream_state(self, target: str, _installed: str | None = None) -> dict:
        """The cached upstream release state of a fetched package that declares `release_repo`: {latest, installed,
        ahead, checked_at, error}, else {}. No network."""
        import json as _json
        s = self.stack(target)
        main = s.main_component if s else None
        if main is None or not getattr(main, "release_repo", ""):
            return {}
        # `_installed`: a page that has read it already passes it.
        installed = _installed if _installed is not None else \
            (self.fetched_version_state(target) or {}).get("installed", "")
        cached = {}
        try:
            cached = _json.loads(runtime_fs.read_text_regular(
                self._paths, _upstream_cache_path(self._paths, target), max_bytes=4096) or "{}")
        except (OSError, ValueError, PathContainmentError):
            cached = {}
        latest = str(cached.get("latest") or "")
        return {"latest": latest, "installed": installed,
                "ahead": bool(latest and installed
                              and _version_key(latest) > _version_key(installed)),
                "checked_at": cached.get("checked_at"), "error": cached.get("error", "")}

    @invalidates_snapshot
    def graywolf_upstream_check(self, target: str) -> ActionResult:
        """NETWORK: ask the GitHub releases API for the latest tag of `release_repo` and cache it. Not for a GET
        route."""
        import json as _json
        s = self.stack(target)
        main = s.main_component if s else None
        repo = getattr(main, "release_repo", "") if main else ""
        if not repo:
            return ActionResult(False, f"'{target}' has no upstream release repo to check")

        def _prev_latest() -> str:
            try:
                return str(_json.loads(runtime_fs.read_text_regular(
                    self._paths, _upstream_cache_path(self._paths, target), max_bytes=4096) or "{}")
                    .get("latest") or "")
            except (OSError, ValueError, PathContainmentError):
                return ""

        def _write(latest: str, error: str) -> bool:
            try:
                runtime_fs.atomic_write(self._paths, _upstream_cache_path(self._paths, target),
                                        _json.dumps({"latest": latest, "error": error,
                                                     "checked_at": int(time.time())}) + "\n",
                                        0o644)
                return True
            except (OSError, PathContainmentError):
                return False

        url = f"https://api.github.com/repos/{repo}/releases/latest"
        r = stable_lane.api_run(self._system.runner.run, url, 12, 15.0, "-fsSL")
        rc = getattr(r, "returncode", 1)
        if rc != 0:
            # curl's exit code and the end of its message: "unreachable", "rate-limited" and "timed out" need different
            # answers.
            why = f"curl rc {rc}"
            said = " ".join(str(getattr(r, "stderr", "") or "").split())[-200:]
            if said:
                why += f": {said}"
            # A failed check keeps the last known version.
            _write(_prev_latest(), f"could not reach the GitHub releases API ({why})")
            return ActionResult(False, f"upstream check failed for '{target}': network/API error "
                                       f"({why})",
                                next_commands=[f"lhpc status {target}"], data={"curl_rc": rc})
        try:
            tag = str(_json.loads(r.stdout or "{}").get("tag_name") or "").strip().lstrip("v")
        except ValueError:
            tag = ""
        if not tag:
            _write(_prev_latest(), "no tag_name in the API response (rate-limited?)")
            return ActionResult(False, f"upstream check for '{target}': no release tag found "
                                       "(GitHub may be rate-limiting unauthenticated requests)")
        # Decided from the tag just read, not from the cache: its write below can fail.
        installed = (self.fetched_version_state(target) or {}).get("installed", "")
        ahead = bool(tag and installed
                     and _version_key(tag) > _version_key(installed))
        # An unknown installed version is not "up to date".
        if installed:
            inst_txt = f"installed {installed}"
            avail = " — update available" if ahead else " — up to date"
        else:
            inst_txt = "installed version unknown (no version stamp)"
            avail = " — refetch/reinstall to record it"
        if not _write(tag, ""):
            return ActionResult(False, f"observed upstream {tag} ({inst_txt}"
                                       f"{avail}) but could NOT record it — it may not show after a reload",
                                next_commands=[f"lhpc status {target}"])
        return ActionResult(True, f"upstream latest is {tag}; {inst_txt}{avail}",
                            next_commands=[f"lhpc status {target}"])

    @invalidates_snapshot
    def graywolf_upstream_update(self, target: str, apply: bool = False) -> ActionResult:
        """Update a fetched package to the release that the last upstream check found, verified against its
        checksums.txt (graywolf-fetch.sh --from-upstream). Restarts instances that were running and remain up after the
        fetch."""
        st = self.graywolf_upstream_state(target)
        if not st:
            return ActionResult(False, f"'{target}' is not an upstream-tracking package",
                                next_commands=[f"lhpc update {target} --yes"])
        if not st.get("latest"):
            return ActionResult(False, "run the upstream check first",
                                next_commands=[f"lhpc status {target}"])
        if not st.get("installed"):
            # An unknown installed version is not "up to date".
            return ActionResult(False, f"'{target}' installed version unknown (no version stamp) "
                                       "— refetch/reinstall to record it",
                                next_commands=[f"lhpc status {target}"])
        if not st.get("ahead"):
            return ActionResult(True, f"'{target}' is already at the latest upstream "
                                      f"release ({st['installed']}).")
        version = st["latest"]
        s = self.stack(target)
        main = s.main_component
        if not apply:
            return ActionResult(True, f"Update plan for '{target}': fetch upstream {version} "
                                      "(verified against its checksums.txt) and restart.",
                                next_commands=[f"lhpc update {target} --source stable --yes"])
        # Under the task admission, so that a build or clean cannot race the fetch.
        from . import reslock
        try:
            with self._admission_guard("graywolf-upstream-update", target):
                return self._graywolf_upstream_update_locked(target, main)
        except AdmissionRefused as _adm:
            return admission_refusal(_adm)
        except reslock.ResourceBusy as busy:
            # another process holds an admission
            return ActionResult(False, f"Cannot update '{target}': {busy}",
                                details=[busy_remedy(busy)],
                                next_commands=[f"lhpc update {target} --source stable --yes"])

    def _graywolf_upstream_update_locked(self, target: str, main) -> ActionResult:
        from .assets import asset_path
        from .lifecycle import BUILD_MARKER_TEXT
        st = self.graywolf_upstream_state(target)               # re-read under the lock
        if not st.get("ahead"):
            return ActionResult(True, f"'{target}' is already at the latest upstream "
                                      f"release ({st.get('installed')}).")
        version = st["latest"]
        was_running = self.stack_running(target)
        # The component's own build_root: the tree that the start gate and run_argv use.
        dest = str(self._paths.under(*(main.build_root or "build/tools/graywolf").split("/")))
        script = str(asset_path("scripts/graywolf-fetch.sh"))
        r = self._system.runner.run(["bash", script, dest, version, "--from-upstream"],
                                    getattr(main, "build_timeout", None) or UPSTREAM_FETCH_TIMEOUT_S,
                                    env={"GRAYWOLF_BASE_URL": ""})     # a local copy would bring its own checksums
        if getattr(r, "returncode", 1) != 0:
            return ActionResult(False, f"upstream fetch failed for '{target}' ({version}) — "
                                       "the install was left unchanged",
                                details=[(r.stderr or "").strip()[-300:]],
                                next_commands=[f"lhpc status {target}"])
        # The fetch replaced the tree and its marker: without a new one the start gate reads "not built".
        try:
            marker = self._lifecycle().source_dir(main) / main.build_marker
            # The recorded inputs first: after a crash in between the tree is not built, rather than built without a
            # record.
            inputs = self._build_inputs_to_record(main)
            if inputs is not None:
                runtime_fs.atomic_write(self._paths, inputs[0], inputs[1], 0o644)
            runtime_fs.atomic_write(self._paths, marker,
                                    BUILD_MARKER_TEXT + self._consumed_source_lines(main), 0o644)
        except (OSError, PathContainmentError) as exc:
            return ActionResult(False, f"fetched {version} but could not re-mark built: {exc}",
                                details=[f"  the build fetches the pinned release again; run "
                                         f"`lhpc update {target} --source stable --yes` after it for "
                                         f"{version}"],
                                next_commands=[f"lhpc build {target} --yes"])
        notes = [f"  [ok] fetched upstream {version} (verified vs checksums.txt)"]
        restart_ok, ks, done, bad, gone = True, [], [], [], []
        # Sampled again: the operator may have stopped it during the fetch.
        if was_running and not self.stack_running(target):
            notes.append("  [restart] skipped — the stack was stopped during the fetch")
        elif was_running:           # each running instance by its key; none found: refused by name, no guess
            ks = instances.running_keys(self, target)
            for k in ks:            # done / failed / its radio gone (not attempted)
                i = instances.resolve(self, k)[1]
                if i is None:
                    gone.append(k)
                elif self.restart(target, apply=True, inst=i).ok:
                    done.append(k)
                else:
                    bad.append(k)
            restart_ok = bool(ks) and not bad and not gone
            parts = [(done, f"ok for {', '.join(done)}"), (bad, f"FAILED for {', '.join(bad)} — restart it by name"),
                     (gone, f"not attempted for {', '.join(gone)}: it names no radio now"),
                     (not ks, "not attempted: the running process matches no instance — restart it by name")]
            notes += ["  [restart] ok"] if restart_ok else [f"  [restart] {t}" for c, t in parts if c]
        # A failed restart can leave the stack offline: not ok.
        return ActionResult(restart_ok, f"'{target}' updated to {version}" + ("." if restart_ok else
                            f" but the restart FAILED for {', '.join(bad)} — see the restart notes." if bad else
                            " but not every running instance was restarted — see the restart notes."),
                            details=notes, next_commands=[f"lhpc stack restart {k} --yes" for k in bad]
                            + ([f"lhpc status {target}"] if restart_ok or gone or not ks else []))

    def deps_script(self) -> str:
        """bootstrap-deps.sh: the declared prerequisites as one sudo script, for the operator to run before the install.
        LHPC only prints it. The revision in its header is a hash of the commands."""
        import hashlib

        from . import deps
        core, gui, gps = self._declared_dep_scopes()
        # The scope is hashed with the command: a package that moves to gui or gps leaves the default bootstrap.
        scoped = ([f"core:{c}" for c in core] + [f"gui:{c}" for c in gui]
                  + [f"gps:{c}" for c in gps])
        rev = hashlib.sha256("\n".join(sorted(set(scoped))).encode()).hexdigest()[:12]
        return deps.render_bootstrap_script(core, rev, gui_cmds=gui, gps_cmds=gps)

    def deps_declared(self) -> ActionResult:
        """A preview of `lhpc deps --script`: the declared core and GUI commands, deduplicated."""
        from . import deps as deps_mod
        seen: set[str] = set()
        core, gui, _gps = self._declared_dep_scopes()
        details = ["Declared system prerequisites (run `lhpc deps --script` for a runnable script):"]
        for cmd in core:
            c = (cmd or "").strip()
            if not c or c in seen:
                continue
            seen.add(c)
            details.append("  " + c.replace("\n", "\n    "))
        if gui:
            # said here, so that the preview is not taken for what a headless run installs
            details.append("  GUI-only (opt-in: --with-gui) — omitted by default on headless systems:")
            for cmd in gui:
                c = (cmd or "").strip()
                if not c or c in seen:
                    continue
                seen.add(c)
                details.append("    " + c.replace("\n", "\n      "))
        details.append(f"  ({deps_mod.NOT_EXECUTED_NOTE})")
        return ActionResult(True, f"{len(seen)} declared system-dependency command(s).",
                            details=details,
                            next_commands=["lhpc deps --script > bootstrap-deps.sh"])

    _TASK_BANNER_EXPIRY_S = 60      # expiry of a done task in the banner

    def _parse_utc(self, ts):
        """Epoch seconds of a persisted UTC timestamp, or None."""
        import calendar
        try:
            return calendar.timegm(time.strptime(str(ts), utcstamp.FORMAT))
        except (ValueError, TypeError):
            return None

    # Hints per (op, outcome); "*" is any op.
    _JOB_HINT: ClassVar[dict] = {
        ("install", "done"): "Next: Build.",
        ("build", "done"): "Next: Test.",
        ("test", "done"): "Ready.",
        ("build", "failed"): "Build failed — open the log to see the error.",
        ("start", "starting"): "not confirmed running yet", ("restart", "starting"): "not confirmed running yet",
        ("*", "incomplete"): "Ended unexpectedly — check the log.",
        ("*", "unsafe"): "It may still be running — check its processes (ps).",
    }

    def _project_job(self, rec: dict, log: str):
        """(state, hint) of one web-job marker; state is running, done, failed or unsafe. Liveness is matched to the
        attempt (`webjob_gate.is_live_attempt`): a job marker of another attempt on the same log must not hide that this
        one is unsafe. Read-only."""
        from . import webjob_gate
        op, st = rec.get("op", ""), rec.get("state")
        _detail = rec.get("detail", "") if op in task_hide.START_OPS else None      # the operation's own summary
        if st == "done":
            if op == "install" and self.on_binary_channel(rec.get("target", "")):
                return "done", "Next: Start."          # a binary install has no Build step
            return "done", self._JOB_HINT.get((op, "done")) or _detail
        if st == "failed" and op == "build":
            # the child's own detail names the cause (e.g. a timeout)
            why = str(rec.get("detail") or "").strip()
            head = f"Build failed: {why}." if why else self._JOB_HINT[("build", "failed")]
            return "failed", (f"{head} Retry: lhpc build {rec.get('target', '')} --yes"
                              f" — log: logs/{log}")
        if st == "failed":
            return "failed", self._JOB_HINT.get((op, "failed")) or _detail
        if st == "unsafe":
            return "unsafe", self._JOB_HINT.get(("*", "unsafe"))
        # starting/running: this attempt's child may still be in its gate, a normal startup
        live = webjob_gate.is_live_attempt(self._paths, log, rec.get("attempt_id", ""))
        if rec.get("startup_unverified") and not live:
            return "unsafe", self._JOB_HINT.get(("*", "unsafe"))
        return ("running", self._JOB_HINT.get((op, st))) if live else ("failed", self._JOB_HINT.get(("*", "incomplete")))

    def install_log(self, comp_id: str) -> str:
        """The file name of a component's newest clone, build or test log, or ""."""
        return self._lifecycle().install_log(comp_id)

    def running_tasks(self) -> list:
        """The tasks of the banner: auto-install, boot restore, HMAC apply and the web jobs. A done one goes after
        `_TASK_BANNER_EXPIRY_S`; a running, failed or unsafe one has no expiry. Read-only."""

        from . import auto_install, jobresult
        now = int(time.time())
        out = []
        dismissed = self._task_dismissed_ids()

        def _age_window(age):
            """`{"finished_ago_s": age}` while a done banner is fresh, else None. A time too far in the future is not
            fresh either: without an RTC the clock may start behind the image's auto-install marker."""
            if age >= self._TASK_BANNER_EXPIRY_S or age <= -self._TASK_BANNER_EXPIRY_S:
                return None
            return {"finished_ago_s": max(0, age)}

        def _done_within(ts):
            epoch = self._parse_utc(ts)
            return None if epoch is None else _age_window(now - epoch)

        def _failed_extra(ts):
            epoch = self._parse_utc(ts)
            return {"finished_ago_s": max(0, now - epoch)} if epoch is not None else {}

        def _done_within_epoch(epoch):
            if not isinstance(epoch, (int, float)):
                return None
            return _age_window(int(now - epoch))

        def _failed_extra_epoch(epoch):
            return ({"finished_ago_s": max(0, int(now - epoch))}
                    if isinstance(epoch, (int, float)) else {})

        def _bounded_reason(reason):
            # bounded; a missing reason gets a text
            return (str(reason).strip()[:200]) if reason else "malformed or unreadable state — recovery required"

        try:
            bst = auto_install.current(self._paths, self.auto_install_status())   # a starting run is current
        except Exception:
            bst = None
        if bst and bst.get("unsafe"):
            # a malformed or unreadable marker is shown as a task to recover
            out.append({"kind": "auto-install", "run_id": bst.get("run_id", ""),
                        "label": "Auto-install", "href": "/auto-install",
                        "state": "unsafe", "hint": _bounded_reason(bst.get("reason"))})
        elif bst:
            rid, state = bst.get("run_id", ""), bst.get("state")
            base = {"kind": "auto-install", "run_id": rid, "label": "Auto-install",
                    "href": "/auto-install"}
            if state in ("preparing", "running"):
                out.append({**base, "state": "running"})
            elif state in ("interrupted", "unsafe"):
                out.append({**base, "state": "unsafe"})            # does not expire
            elif state == "aborted":
                fin = _done_within(bst.get("finished_at", ""))     # a clean operator stop
                if fin is not None:
                    out.append({**base, "state": "done", **fin})
            elif state == "completed":
                fin = _done_within(bst.get("finished_at", ""))
                if fin is not None:
                    out.append({**base, "state": "done", **fin})
            elif state == "completed-with-failures" and rid not in dismissed:
                out.append({**base, "state": "failed", **_failed_extra(bst.get("finished_at", ""))})

        # ---- boot restore ----
        try:
            brs = self.boot_restore_status()
        except Exception:
            brs = None
        if brs is not None:
            _c = brs.get("counts", {})
            _base = {"kind": "boot-restore", "run_id": brs.get("run_id", ""),
                     "label": "Restore stacks after reboot",
                     "href": "/controller/logs?src=boot-restore"}
            _state = brs.get("state")
            if _state == "running":
                out.append({**_base, "state": "running"})
            elif _state == "truncated":
                # `no_dismiss`: the restart in the hint resolves a truncated restore; `task_dismiss` refuses it too.
                out.append({**_base, "state": "failed", "no_dismiss": True,
                            "hint": "Boot restore stopped early — restore the rest: systemctl --user restart lhpc-boot-restore"})
            elif _state in ("unsafe", "blocked"):
                # `blocked`: the current boot id cannot be read
                out.append({**_base, "state": "unsafe",
                            "hint": _bounded_reason(brs.get("reason"))})
            elif _state == "failed" and _base["run_id"] not in dismissed:
                out.append({**_base, "state": "failed",
                            "hint": f"{_c.get('failed', 0)} stack(s) failed — "
                                    "restart them with lhpc stack start <stack>@<rid>",
                            **_failed_extra_epoch(brs.get("finished_at"))})
            elif _state in ("done", "disabled", "no-plan"):
                fin = _done_within_epoch(brs.get("finished_at"))
                if fin is not None:
                    label = {"done": f"Restored {_c.get('succeeded', 0)} stack(s) after reboot",
                             "disabled": "Boot restore is off — nothing was restored",
                             "no-plan": "Boot restore: nothing to restore"}[_state]
                    out.append({**_base, "label": label, "state": "done", **fin})

        try:
            hst = self.hmac_apply_status()
        except Exception:
            hst = None
        if hst and hst.get("unsafe"):
            # as for auto-install: shown as a task to recover
            sid, action = hst.get("sid", "meshcom"), hst.get("action", "enable")
            out.append({"kind": "hmac", "run_id": hst.get("run_id", ""),
                        "label": f"HMAC {action} on {sid}", "href": f"/stacks/{sid}/hmac/{action}",
                        "state": "unsafe", "hint": _bounded_reason(hst.get("reason"))})
        elif hst:
            rid, phase = hst.get("run_id", ""), hst.get("phase")
            sid, action = hst.get("sid", "meshcom"), hst.get("action", "enable")
            base = {"kind": "hmac", "run_id": rid, "label": f"HMAC {action} on {sid}",
                    "href": f"/stacks/{sid}/hmac/{action}", "stack": sid, "op": f"HMAC {action}"}
            if phase == "running":
                out.append({**base, "state": "running"})
            elif phase == "unsafe":
                out.append({**base, "state": "unsafe"})            # does not expire
            elif phase == "done":
                fin = _done_within(hst.get("finished_at", ""))
                if fin is not None:
                    out.append({**base, "state": "done", **fin})
            elif phase == "failed" and rid not in dismissed:
                out.append({**base, "state": "failed", **_failed_extra(hst.get("finished_at", ""))})

        # ---- detached web jobs ----
        try:
            results = jobresult.read_results(self._paths)
        except Exception:
            results = []
        for log, rec in results:
            target = rec.get("target", "")
            if not (self.stack_of(target) or self.stack(target)):   # not in the manifest
                continue
            state, hint = self._project_job(rec, log)
            extra = {}
            if state == "done":
                fin = _done_within(rec.get("finished_at", ""))
                if fin is None:
                    continue                       # expired
                extra = fin
            item = {"kind": "job", "run_id": log, "attempt_id": rec.get("attempt_id", ""),
                    "label": (f"{rec.get('op', '')} {target}").strip(),
                    "op": rec.get("op", ""), "stack": rec.get("stack", ""), "target": target, "log": log,
                    # `admitted`: the child passed `mark_running`, so a failed start or restart may have stopped
                    # something.
                    "admitted": bool(rec.get("admitted")),
                    "href": f"/logs/{target}?job={log}", "state": state, **extra, "closable": task_hide.closable(rec.get("op"), state)}
            if hint:
                item["hint"] = hint
            out.append(item)
        return task_hide.visible(out, dismissed)      # an unsafe item the operator hid stays hidden

    # ---- banner dismiss / recover ----
    def _dismissed_path(self):
        return self._paths.under("state", "task_dismissed.json")

    def _task_dismissed_ids(self) -> set:
        import json
        try:
            data = json.loads(runtime_fs.read_text_regular(self._paths, self._dismissed_path(),
                                                            max_bytes=16384))
        except (FileNotFoundError, OSError, PathContainmentError, ValueError):
            return set()
        return {x for x in data if isinstance(x, str)} if isinstance(data, list) else set()

    def _task_dismiss_add(self, run_id: str) -> bool:
        import json
        ids = [x for x in self._task_dismissed_ids() if x != run_id]
        ids.append(run_id)
        try:
            runtime_fs.atomic_write(self._paths, self._dismissed_path(),
                                    json.dumps(ids[-50:]), 0o600)
            return True
        except (OSError, PathContainmentError):
            return False

    @invalidates_snapshot
    def task_dismiss(self, kind: str, run_id: str, attempt_id: str = "") -> bool:
        """Dismiss a failed banner or a finished start's, or hide an unsafe one (task_hide). True once written or removed."""
        from . import jobresult
        if (hid := task_hide.dismiss_unsafe(self, kind, run_id, attempt_id)) is not None or not run_id:
            return bool(hid)
        if kind == "job":
            rec = jobresult.read_one(self._paths, run_id)
            if rec is None or rec.get("attempt_id") != attempt_id:
                return False
            state, _ = self._project_job(rec, run_id)      # includes a projected incomplete result
            if state != "failed" and not task_hide.closable(rec.get("op"), state):
                return False
            return jobresult.remove(self._paths, run_id, attempt_id)
        if kind == "auto-install":
            try:
                st = self.auto_install_status()
            except Exception:
                st = None
            if not (st and not st.get("unsafe") and st.get("state") == "completed-with-failures"):
                return False
            return self._task_dismiss_add(run_id)
        if kind == "hmac":
            try:
                st = self.hmac_apply_status()
            except Exception:
                st = None
            if not (st and not st.get("unsafe") and st.get("phase") == "failed"):
                return False
            return self._task_dismiss_add(run_id)
        if kind == "boot-restore":
            # a truncated run keeps its banner: the rest can still be restored
            try:
                st = self.boot_restore_status()
            except Exception:
                st = None
            if not (st and st.get("state") == "failed" and st.get("run_id") == run_id):
                return False
            return self._task_dismiss_add(run_id)
        return False

    @invalidates_snapshot
    def task_recover(self, kind: str, run_id: str, attempt_id: str) -> bool:
        """Recover an unsafe web job on the operator's acknowledgement: it becomes a failed one. HMAC and auto-install
        have their own recover."""
        from . import jobresult
        if kind != "job" or not run_id:
            return False
        rec = jobresult.read_one(self._paths, run_id)
        if rec is None or rec.get("attempt_id") != attempt_id:
            return False
        state, _ = self._project_job(rec, run_id)
        if state != "unsafe":
            return False
        if rec.get("state") == "unsafe":
            return jobresult.recover(self._paths, run_id, attempt_id)
        # unsafe only by the projection: the startup was not verified and the child is gone
        return jobresult.terminalize(self._paths, run_id, attempt_id, "failed",
                                     detail="recovered — startup was unverified")

    def _welcome_note_marker(self):
        return self._paths.under("state", "welcome-note.dismissed")

    def welcome_note_dismissed(self) -> bool:
        """True once the operator dismissed the "nothing installed yet" banner."""
        try:
            runtime_fs.read_text(self._paths, self._welcome_note_marker())
            return True
        except (OSError, ValueError):
            return False

    @invalidates_snapshot
    def dismiss_welcome_note(self) -> bool:
        return self._safe_marker_write(self._welcome_note_marker(), "1")

    def _dep_note_marker(self):
        return self._paths.under("state", "dep-note.dismissed")

    @staticmethod
    def dep_note_signature(summary) -> str:
        """The optional and GUI shortfall that a dismissal records, by count: another count shows the note again."""
        return (f"o{int((summary or {}).get('optional_missing') or 0)}"
                f":g{int((summary or {}).get('gui_missing') or 0)}")

    def dep_note_dismissed(self, summary) -> bool:
        """True when the current shortfall is the one dismissed."""
        try:
            return (runtime_fs.read_text(self._paths, self._dep_note_marker()).strip()
                    == self.dep_note_signature(summary))
        except (OSError, ValueError):
            return False                       # missing/unreadable/symlinked -> show the note

    @invalidates_snapshot
    def dismiss_dep_note(self, summary) -> bool:
        return self._safe_marker_write(self._dep_note_marker(), self.dep_note_signature(summary))

    def dependency_overview(self) -> dict:
        """The dependencies of LHPC and of each installed stack, for Install › Dependencies and the Stacks banner.
        Read-only. An unmet one that LHPC can install itself carries an in-page action (op and target for the /action
        dispatcher), another the command to copy, if there is one."""
        sections: list = []
        # LHPC and the web server; each row says itself whether it is required.
        for grp in self.controller_system_deps():
            deps_ = [self._dependency_row(d.get("what", ""), d.get("satisfied"), d.get("required", True),
                                             d.get("purpose", ""), d.get("install", ""), note=d.get("note", ""))
                     for d in grp.get("deps", [])]
            sections.append(self._section({"title": grp.get("title", "LHPC"), "kind": "controller",
                                           "stack": None, "deps": deps_}))
        # The installed stacks, in manifest order.
        sections += [self.dependency_section(s.id) for s in self.stacks() if self.is_installed(s.id)]

        # A granted group that waits for a new session is unsatisfied but not missing: counted apart, for the page's
        # "restart pending".
        restart_pending = sum(1 for sec in sections for d in sec["deps"]
                              if not d["satisfied"] and d.get("restart_pending"))
        mandatory_missing = sum(1 for sec in sections for d in sec["deps"]
                                if not d["satisfied"] and d["mandatory"] and not d.get("restart_pending"))
        # Without the GUI-only ones, so that the two counts can stand side by side.
        optional_missing = sum(1 for sec in sections for d in sec["deps"]
                               if not d["satisfied"] and not d["mandatory"]
                               and not d.get("gui") and not d.get("restart_pending"))
        gui_missing = sum(1 for sec in sections for d in sec["deps"]
                          if not d["satisfied"] and d.get("gui"))
        return {"sections": sections, "mandatory_missing": mandatory_missing,
                "optional_missing": optional_missing, "restart_pending": restart_pending,
                "gui_missing": gui_missing,
                "not_installed": [s.name for s in self.stacks() if not self.is_installed(s.id)]}

    def dependency_section(self, stack_id: str) -> dict:
        """One stack's dependencies (installed or not) in the overview's shape: its system and build rows, each with the
        component that needs it and a device's `not_here` reason, plus its `runtime` ordering rows, which are not
        counted. A dependency of an optional component is optional."""
        s = self.stack(stack_id)
        comp_index = {c.id: c for st in self.stacks() for c in st.components}
        report = self.deps_report(stack_id)                     # {system, build, runtime: [DepItem]}

        def row(it):
            comp = comp_index.get(it.component)
            return self._dependency_row(it.label, it.satisfied, not (comp is not None and comp.optional), it.detail,
                                        it.install_cmd, runtime=it.runtime, restart_pending=it.restart_pending,
                                        gui=it.gui, component=it.component, not_here=it.not_here)
        return self._section({"title": s.name if s else stack_id, "kind": "stack", "stack": stack_id,
                              "deps": [row(it) for kind in ("system", "build") for it in report.get(kind, [])],
                              "runtime": [row(it) for it in report.get("runtime", [])]})

    @staticmethod
    def _section(sec: dict) -> dict:
        """A section with its count of unmet rows (`missing`) and `urgent`: a mandatory miss or a pending restart,
        the rule that opens its fold in Install › Dependencies."""
        miss = [d for d in sec["deps"] if not d["satisfied"]]
        return {**sec, "missing": len(miss), "urgent": any(d["mandatory"] or d["restart_pending"] for d in miss)}

    def _dependency_row(self, label, satisfied, mandatory, detail, install, runtime=False, note="",
                        restart_pending=False, gui=False, component="", not_here="") -> dict:
        """One dependency row of the overview / a stack section (one shape for both)."""
        # Only `lhpc install <stack>` and `lhpc build <stack>` become an in-page action; another command is copied.
        op = target = None
        parts = (install or "").split()
        if (len(parts) == 3 and parts[0] == "lhpc" and parts[1] in ("install", "build")
                and parts[1] in self.WEB_ACTIONS and self.stack(parts[2]) is not None):
            op, target, install = parts[1], parts[2], ""
        # A GUI-only dependency is opt-in (--with-gui), so not mandatory. A device this machine cannot have (`not_here`)
        # has no command and is not mandatory either.
        return {"label": label, "satisfied": bool(satisfied),
                "mandatory": bool(mandatory) and not bool(gui) and not not_here,
                "detail": detail or "", "install": "" if not_here else install or "",
                "op": op, "target": target,
                "runtime": bool(runtime), "note": note or "",
                "restart_pending": bool(restart_pending), "gui": bool(gui),
                "component": component, "not_here": not_here}

    def _running_source_consumers(self, paths: set) -> list:
        """The components that run and consume one of these source paths: a source swap can break a running process.
        Read fresh, as a cached snapshot could miss one started since the plan."""
        consumers = self._source_consumers()
        affected = set()
        for p in paths:
            affected |= consumers.get(p, set())
        snap = self.build_snapshot(fresh=True)
        return sorted(cid for ss in snap.stacks for cid, st in ss.components.items()
                      if cid in affected and st.run_state in UP_STATES)

    def _meshcore_plugins_refusal(self, action: str, component_ids) -> ActionResult | None:
        """The MeshCore plugin-manager refusal for `action`, None when `component_ids` do not reach MeshCore or no
        manager is left over. Call it after the running check. A healthy running repeater has a marker too: with
        MeshCore up the refusal says to stop the stack, not to reboot."""
        from . import meshcore_mode as _meshcore_mode
        from . import meshcore_plugins
        if not meshcore_plugins.touches_meshcore(self, component_ids):
            return None
        refusal = meshcore_plugins.unclean_refusal(self._paths, action)
        if refusal is None:
            return None
        try:
            snap = self.build_snapshot(fresh=True)
            live = any(cid == _meshcore_mode.NODE_ID
                       and st.run_state in UP_STATES
                       for ss in snap.stacks for cid, st in ss.components.items())
        except Exception:
            live = False
        if live:
            return ActionResult(False, f"Refusing to {action}: MeshCore is running, and its plugin "
                                       "manager runs from the venv this would rewrite — stop the stack first.",
                                details=list(refusal.details),
                                next_commands=[f"lhpc stack stop {k} --yes" for k in instances.stop_keys(self, "meshcore")],
                                data=dict(refusal.data))
        return refusal

    def _stack_scope_keeps(self, c, required: set) -> bool:
        """Does a pass over a stack (or all) include `c`? An optional component with a source counts once it is
        installed, or when it is in `required`, the ids that a non-optional component `build_requires` (the daemon's
        RadioLib): one never installed has nothing to refresh or compare. `update()` and the source check both use
        it."""
        return (not c.optional or c.id in required or not c.source
                or source_fs.source_present(self._paths,
                                            self._paths.resolve_source(c.source.path)))

    @invalidates_snapshot
    def update(self, target: str = "", apply: bool = False,
               source: str = "", auto_install_ctx=None,
               build: bool = True, expect_heads: dict | None = None) -> ActionResult:
        """Refresh the managed sources from the remote, to the version `source` (dev/stable/pinned) or, for "", to the
        one each source has recorded. A failed `dev` adoption is retried at the manifest pin if there is one. A stack,
        or "" for all, updates what `_stack_scope_keeps`; a component asked for by name updates itself alone.

        After a complete update the updated stacks that need a build are built, with the locks released. With
        `build=False` the caller builds them (the console, whose request must not last as long as a build):
        `data["needs_build"]` names them. Auto-install (`auto_install_ctx`) builds itself."""
        if (_r := self._controller_refusal(target)) is not None:
            return _r
        if target == web_client.COMPONENT:     # a fetched release by selector
            return web_client.install(self, source, apply=apply)
        if target and self.graywolf_upstream_state(target):
            # A fetched release has no checkout: `binary` is the pinned release its build fetches, `stable` the one
            # that the upstream check found.
            if source == "stable":
                return self.graywolf_upstream_update(target, apply=apply)
            if source == self.BINARY_CHANNEL:
                return (self.build(target, apply=apply) if build or not apply else ActionResult(
                    True, f"'{target}' needs its build.", data={"needs_build": [target]}))
            return ActionResult(
                False, f"'{target}' has no compiled lane — its release is fetched, not built from "
                       "a checkout.", data={"refusal": "no_compiled_lane"},
                details=["  the pinned release: --source binary; the newest upstream release: --source stable"],
                next_commands=[f"lhpc update {target} --source binary --yes",
                               f"lhpc update {target} --source stable --yes"])
        # ---- BINARY channel dispatch ----------------------------------------------------
        # A change onto the published artifact is an install: the source planners know pinned, dev and stable only.
        if source == self.BINARY_CHANNEL and not (target and self.on_binary_channel(target)):
            if not target:
                return ActionResult(
                    False, "The binary channel installs ONE stack at a time — name the stack.",
                    next_commands=["lhpc install daemon --yes"])
            if err := self.channel_error(target, source):
                why, nxt = build_plan.binary_update_refusal(self, target, err)
                return ActionResult(False, f"Cannot update '{target}' from binary: {why}", next_commands=nxt)
            return self.binary_install(target, apply=apply)
        # From binary to binary is an install too: its pin check against the index decides if the published artifact
        # fits.
        if target and self.on_binary_channel(target):
            if source == self.BINARY_CHANNEL:
                return self.binary_install(target, apply=apply)
            # Another selector is a channel switch, which the install does: it retires the binary and clones.
            return ActionResult(
                False, f"'{target}' is installed from a binary — switching to the "
                       f"{source} source channel is an install, not an update.",
                next_commands=[f"lhpc install {target} --source {source} --yes"], data={"channel": "binary"},
                details=[web_client.SWITCH_HINT] if target == web_client.DAEMON else [])
        all_items = self._with_source(target)
        if not all_items:
            return self._unknown_stack(target) if target else ActionResult(
                False, "No sources.",
                details=["  nothing to run here — the manifest declares no managed source, so "
                         "there is nothing to update"])
        # A component asked for by name updates itself alone, a stack (or all) what `_stack_scope_keeps`.
        is_component = target != "" and self.stack(target) is None
        if is_component:
            items = all_items
        else:
            required = {dep for _, c in all_items if not c.optional for dep in c.build_requires}
            items = [(s, c) for s, c in all_items if self._stack_scope_keeps(c, required)]
        ctx_err = self._auto_install_ctx_error(auto_install_ctx, {c.source.path for _, c in items})

        if ctx_err:
            return ActionResult(False, f"Refusing to update '{target or 'all'}': {ctx_err}",
                                details=["  nothing to run here — this is an lhpc defect (the "
                                         "auto-install run's lock context does not match), not a "
                                         "problem on the box; report it with this message"])
        # The selectors and the stable gate: the plan reads them without locks, the apply once, under its locks.
        def gate():
            sel, refs, refused, kept, warned = stable_lane.update_gate(self._system.runner.run, self._paths, items, source, self._effective_remote)
            lanes = {sel[c.source.path] for _, c in items if any(ln.startswith(f"  {c.id}: ") for ln in refused)}
            return sel, refs, refused and ActionResult(
                False, f"Refusing to update '{target or 'all'}'{f' to {lanes.pop()}' if len(lanes) == 1 else ''}: "
                "nothing was changed.", details=refused,
                next_commands=[f"lhpc source-check {target}".strip()]), kept, warned
        _src = f"--source {source} " if source else ""          # an explicit selector stays in every command
        if not apply:
            sel, stable_refs, refusal, kept, warned = gate()
            if refusal:
                return refusal
            # The dry run reads the remotes (git ls-remote): not for a GET page.
            details = [*kept.values(), *(ln for lines, _ in warned.values() for ln in lines)]   # kept: holds its target
            for _, c in items:
                if c.source.path in kept:
                    continue
                fresh = self.update_status(c, stable_refs.get(c.source.path))   # the gate's target, no second read
                details.append(f"  {c.id}: {stackupdates.label(fresh)} — this update fetches the "
                               f"{sel[c.source.path]} version from {c.source.remote or 'local checkout'}")
            return ActionResult(
                True, f"Update plan for '{target or 'all'}': refresh {len(items)} source(s) from the remote.",
                details=details, next_commands=[f"lhpc update {target} {_src}--yes"] if items else [],
                data={"changes": len(items), "warned_heads": {p: head for p, (_, head) in warned.items()},
                      "lanes": sorted({sel[c.source.path] for _, c in items})})
        # Every consumer of an affected path, a shared one too, must be stopped. An update stops nothing itself: the
        # refusal names the commands.
        affected = {c.source.path for _, c in items}
        # A first check; repeated under the locks, as a Start may come in between.
        running = self._running_source_consumers(affected)
        if running:
            owners = sorted({self._owner_stack_id(cid) for cid in running})
            return ActionResult(
                False, f"Refusing to update '{target or 'all'}': component(s) using the "
                "affected source(s) are running.",
                details=[f"  running: {', '.join(running)} — stop them first "
                         "(an update never stops or restarts a stack itself)"],
                next_commands=[f"lhpc stack stop {k} --yes" for o in owners for k in instances.stop_keys(self, o)])
        self._op_seam("update-preflight")
        from . import reslock
        # Order: config lock, source recovery and all affected source-path locks, running recheck, plan, mutation. A
        # Start contends for the source locks, a config save for the config lock.
        try:
            # Lock order: the admission before the config lock.
            with (self._admission_guard("update", target or ""), self._config_stable(),
                  self._source_operation_guard(sorted(affected), op="update")):
                self._op_seam("update-locked")
                # A Start after the first check: refuse, no source is changed yet.
                running = self._running_source_consumers(affected)
                if running:
                    owners = sorted({self._owner_stack_id(cid) for cid in running})
                    return ActionResult(
                        False, f"Refusing to update '{target or 'all'}': component(s) "
                        "using the affected source(s) started while the update was acquiring its locks.",
                        details=[f"  running: {', '.join(running)} — stop them first"],
                        next_commands=[f"lhpc stack stop {k} --yes" for o in owners for k in instances.stop_keys(self, o)])
                # MeshCore's plugin manager, which LHPC did not start, runs out of the venv that this update replaces;
                # its marker tells (meshcore_plugins.py).
                if (_mp := self._meshcore_plugins_refusal(
                        f"update '{target or 'all'}'",
                        {cid for p in affected for cid in self._source_consumers().get(p, ())})):
                    return _mp
                sel, stable_refs, refusal, kept, warned = gate()   # read once by the apply, under the locks
                if refusal:
                    return refusal
                if expect_heads is not None and (moved := [f"  {p}: HEAD is now {h[:9] or 'unwarned'}" for p in sorted(
                        set(warned) | set(expect_heads) & affected) if expect_heads.get(p) != (h := warned.get(p, ("", ""))[1])]):
                    return ActionResult(False, f"Refusing to update '{target or 'all'}': the checkout changed after the "
                                        "warning you confirmed; nothing was changed.", details=moved,
                                        next_commands=[f"lhpc update {target} {_src}".strip()])
                items = [(s, c) for s, c in items if c.source.path not in kept]
                if not items:
                    return ActionResult(True, f"Nothing to update for '{target or 'all'}': every source already holds "
                                        "its target.", details=[*kept.values()])
                # One effective remote per checkout and one plan, made from the locked config.
                conflicts = sorted({c for c in (self._shared_remote_conflict(p)
                                                for p in affected) if c})
                if conflicts:
                    return ActionResult(False, f"Refusing to update '{target or 'all'}': "
                                        "shared-source remote configuration is inconsistent.",
                                        details=[*(f"  {c}" for c in conflicts),
                                                 "  nothing to run here — the box's operator "
                                                 "sets one remote for every component of that "
                                                 "checkout ([remotes] in config/local.toml), "
                                                 "then retries"])
                groups, plan_conflicts = self._plan_source_groups(items, lambda _sid, c: sel[c.source.path],
                                                                  stable_refs=stable_refs)
                if plan_conflicts:
                    return ActionResult(False, f"Refusing to update '{target or 'all'}': "
                                        "incompatible source resolutions for a shared "
                                        "checkout.",
                                        details=[*(f"  {c}" for c in plan_conflicts),
                                                 "  nothing to run here — the stacks sharing "
                                                 "that checkout ask for different versions; the "
                                                 "box's operator updates them with one --source, "
                                                 "then retries"])
                # The MeshCore identity may be only in the tree that is replaced: copied out before the first mutation.
                _id_err = self.meshcore_identity_guard([c for _s, c in items])
                if _id_err:
                    return ActionResult(False, f"Refusing to update '{target or 'all'}': "
                                               f"{_id_err}",
                                        details=["  nothing to run here — the MeshCore identity "
                                                 "could not be copied out of the source; the "
                                                 "box's operator checks the file named above, "
                                                 "then retries"])
                inst = self._installer()
                out, ok = [*kept.values(), *(ln for lines, _ in warned.values() for ln in lines)], True
                mutated_paths = []
                for path, c, selector, resolved in groups:
                    r = self._adopt_dev_fallback(                 # a warned move was confirmed: its HEAD may go
                        inst, c, selector, resolved,
                        force=True, locked=True, **({"accept_head": warned[path][1]} if path in warned else {}))
                    out.append(f"  [{r.status}] {c.id}: {r.detail}")
                    if r.status == "failed":
                        ok = False
                        if new_source_active(r):
                            # the new source is active: its stacks are checked for a build too
                            mutated_paths.append(path)
                    elif r.status == "done":
                        mutated_paths.append(path)
                    self._op_seam("update-between-groups")
        except AdmissionRefused as _adm:
            return admission_refusal(_adm)
        except SourceTxnBlocked as blocked:
            return ActionResult(False, f"Update blocked for '{target or 'all'}': {blocked}",
                                details=[TXN_BLOCKED_REMEDY],
                                next_commands=[f"lhpc update {target + ' ' if target else ''}{_src}--yes"])
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"Update blocked for '{target or 'all'}': {busy}",
                                details=[busy_remedy(busy)],
                                next_commands=[f"lhpc update {target + ' ' if target else ''}{_src}--yes"])
        needs_build = []
        # Each source that changed is checked, also when another one failed: the stacks left unbuilt are named, and
        # built only after a complete update. Auto-install builds itself.
        if mutated_paths and auto_install_ctx is None:
            self.invalidate_snapshot()                 # the sources changed under this request
            needs_build = [sid for sid in sorted({s.id for s, c in items
                                                  if c.source.path in mutated_paths})
                           if self.unbuilt_components(sid)]
        failed = []
        build_now = build and ok
        for sid in needs_build if build_now else ():
            b = self.build(sid, apply=True)
            out.append(f"  [{'built' if b.ok else 'build FAILED'}] {sid}: {b.summary}")
            out.extend(b.details)
            if not b.ok:
                failed.append(sid)
        if not build_now and needs_build:
            out.extend(f"  [build needed] {sid}: lhpc build {sid} --yes" for sid in needs_build)
        if failed:
            return self.needs_rebuild_result(target, failed, "did not build", details=out)
        return ActionResult(ok, f"Update {'applied' if ok else 'INCOMPLETE'} for "
                            f"'{target or 'all'}'.", details=out,
                            next_commands=["lhpc status --versions"],
                            data={"needs_build": needs_build} if needs_build and not build_now else {})

    def needs_rebuild_result(self, target: str, sids, why: str, details=()) -> ActionResult:
        """The result `needs-rebuild`: the update activated new sources, but a stack they feed is not built (its build
        failed, or could not be started). The previous version is not restored: its build was in the replaced source
        tree. `lhpc build <stack> --yes` resolves it."""
        sids = list(sids)
        who = ", ".join(f"'{sid}'" for sid in sids)
        return ActionResult(
            False, f"Update applied for '{target or 'all'}' — needs-rebuild: {who} {why}, so it "
                   "cannot start until it builds: "
                   + "; ".join(f"lhpc build {sid} --yes" for sid in sids),
            details=list(details), next_commands=[f"lhpc build {sid} --yes" for sid in sids],
            data={"needs_build": sids, "state": "needs-rebuild"})

    def _remove_source_leaf(self, path: str, comp, consumers: dict, inst,
                            allow_dirty: bool) -> tuple:
        """Remove one managed source for uninstall or clean, under the caller's source locks: (removed, detail lines).

        What an interrupted removal left in quarantine refuses: the operator looks at it first. The leaf is captured (a
        held no-follow handle), and its ownership and identity, and without `allow_dirty` its cleanliness, are proven on
        that handle. `source_fs.detach_and_remove` then removes it only while it is still the captured one; what another
        process put in its place is kept and reported."""
        conflict = self._shared_remote_conflict(path)
        if conflict:
            return False, [f"  [refused] {path}: {conflict}"]
        dest = self._paths.resolve_source(path)
        stale = source_fs.quarantine_siblings(self._paths, dest)
        if stale:
            return False, [f"  [refused] {path}: leftovers of an interrupted "
                           f"removal exist ({', '.join(stale)}) — inspect and remove them "
                           "manually before retrying"]
        handle = None
        try:
            try:
                handle = source_fs.capture_leaf(self._paths, dest)
            except (OSError, PathContainmentError) as exc:
                return False, [f"  [refused] {path}: {exc}"]
            rec, why = source_registry.verify_identity(
                self._paths, self._system, self.config(), comp, dest,
                components=tuple(sorted(consumers.get(path, {comp.id}))), handle=handle)
            if rec is None:
                return False, [f"  [refused] {path}: {why}"]
            final_check = None
            if not allow_dirty:
                dirty = inst.dirty_report(Path(handle.pinned_path()), path)
                if dirty:
                    return False, ([f"  [refused] {path}: local changes present — " "not removed (use Clean to remove anyway)", *dirty.lines()])

                def final_check(h=handle, p=path):
                    # Checked again right before the removal: a file created since the first check keeps the source.
                    fresh = inst.dirty_report(Path(h.pinned_path()), p)
                    if fresh:
                        return ("local changes appeared before removal — source preserved "
                                "(commit/stash or remove the new files, then retry)")
                    return ""
            removed, msg = source_fs.detach_and_remove(self._paths, dest, handle,
                                                       final_check=final_check)
            if not removed:
                return False, [f"  [fail] {path}: {msg}"]
            # The ownership record may go only while the path is still absent: what re-appeared there is not proven to
            # be LHPC's.
            try:
                if source_fs.leaf_kind(self._paths, dest) != "absent":
                    return False, [f"  [fail] {path}: something re-appeared at this path during "
                                   "removal — ownership record kept; inspect the new "
                                   "entry at this path before retrying (recovery required)"]
            except PathContainmentError as exc:
                return False, [f"  [fail] {path}: destination unsafe after removal ({exc})"]
            return True, [f"  [removed] src/{path.split('/')[-1]}"]
        finally:
            if handle is not None:
                handle.close()

    def _classify_uninstall_paths(self, items, target_ids) -> tuple:
        """(to_remove, kept, orphans, consumers) of an uninstall: the sources to remove, the ones another component
        still uses, and the ownership records of absent sources. The apply calls it again under its locks, as the plan's
        answer may be old."""
        consumers = self._source_consumers()
        to_remove: dict = {}
        kept: list = []
        orphans: list = []
        for _, c in items:
            path = c.source.path
            try:
                kind = source_fs.leaf_kind(self._paths, self._paths.resolve_source(path))
            except PathContainmentError:
                kind = "special"
            if kind == "absent":
                if source_registry.read_record(self._paths, path) is not None and path not in orphans:
                    orphans.append(path)
                continue
            remaining = sorted(self._live_consumers(path, consumers) - target_ids)
            if remaining:
                if path not in {p for p, _ in kept}:
                    kept.append((path, remaining))
            else:
                to_remove.setdefault(path, c)
        return to_remove, kept, orphans, consumers

    def _live_consumers(self, path: str, consumers: dict) -> set:
        """The components that still use a source path: the declarers that the ownership record lists (uninstall and
        clean take a departed one out), plus the `build_requires` consumers. Without a record that lists components all
        manifest consumers count."""
        manifest = set(consumers.get(path, set()))
        state, rec, _why = source_registry.record_state(self._paths, path)
        if state == "valid" and rec.components:
            # a `build_requires` consumer (the daemon for RadioLib) counts without being in the record
            declarers = {c.id for c in self._path_declarers(path)}
            derived = manifest - declarers
            return (manifest & declarers & set(rec.components)) | derived
        return manifest

    def _depart_kept_paths(self, kept, target_ids, out: list) -> bool:
        """Take the components `target_ids` out of the valid ownership records of the kept shared paths; a record that
        would become empty stays as it is. False when a record could not be written."""
        ok = True
        for path, _remaining in kept:
            state, rec, _why = source_registry.record_state(self._paths, path)
            if state != "valid":
                continue                          # no valid record
            new_members = set(rec.components) - set(target_ids)
            if set(rec.components) == new_members:
                continue                          # nothing of ours recorded there
            if not new_members:
                continue                          # would be empty: the record stays as it is
            if source_registry.update_components(self._paths, path, new_members):
                out.append(f"  [departed] {path}: now used by "
                           f"{', '.join(sorted(new_members))}")
            else:
                out.append(f"  [fail] {path}: shared-consumer record could not be "
                           "updated — re-run to retry (the checkout is otherwise kept)")
                ok = False
        return ok

    @invalidates_snapshot
    def controller_uninstall_prep(self) -> ActionResult:
        """Called by uninstall.sh before it removes controller code or state: stop the managed stacks and prove that
        they stopped, under the task admission, so that no task starts meanwhile. What cannot be proven refuses. No
        strict self-check here: uninstall.sh has written its guard (.lhpc-uninstalling) already."""
        import contextlib

        from . import reslock
        with contextlib.ExitStack() as adm:
            try:
                self._acquire_key(adm, self.ADMISSION_KEY, "uninstall-prep", "")
            except reslock.ResourceBusy as busy:
                return ActionResult(False, busy.message("A task is starting right now — "
                                    "retry the uninstall."), data={"prep_blocked": "busy"})
            except AdmissionRefused as _adm:
                # a pending reboot or shutdown would kill the uninstall
                return admission_refusal(_adm, "prep_blocked")
            return self._uninstall_prep_locked()

    def _uninstall_prep_locked(self) -> ActionResult:
        # 1) no controller self-update may be pending or in flight
        try:
            req = self.classify_request()
        except Exception as exc:
            return ActionResult(False, f"Cannot verify self-update state ({exc}) — refusing to prepare "
                                "uninstall.", data={"prep_blocked": "unverifiable"})
        if req in ("pending", "in_flight", "malformed"):
            return ActionResult(False, "A controller self-update is pending or in progress — resolve it "
                                "before uninstalling.", data={"prep_blocked": "self_update"})
        # 2) no active or unprovable job markers
        jobs = self.active_jobs(include_unsafe=True)
        if jobs:
            return ActionResult(False, "Active or unprovable build/test/web jobs exist — resolve them "
                                "before uninstalling.",
                                details=tuple(f"  {j.get('name') or j.get('op', 'job')} "
                                              f"{j.get('reason') or j.get('target', '')}" for j in jobs),
                                data={"prep_blocked": "jobs"})
        # 3) unresolved auto-install / HMAC state
        try:
            ai_block = self._auto_install_gate()
        except Exception as exc:
            ai_block = f"unverifiable ({exc})"
        if ai_block:
            return ActionResult(False, f"An auto-install run is unresolved — {ai_block}.",
                                data={"prep_blocked": "auto_install"})
        sid = ""
        try:
            hst = self.hmac_apply_status()
            if (hst and not hst.get("unsafe") and hst.get("phase") == "unsafe"
                    and isinstance(hst.get("sid"), str) and hst["sid"]):
                # As at the other gates, a block whose build session is proven gone clears here; the phase is then read
                # again.
                from . import reslock
                sid = hst["sid"]
                with reslock.operation_lock(self._paths, "hmac-apply", sid, ""):
                    self._hmac_try_auto_clear(self.hmac_apply_status() or {})
                hst = self.hmac_apply_status()
            hmac_bad = bool(hst) and (hst.get("unsafe") or hst.get("phase") in ("running", "interrupted", "unsafe"))
        except Exception:
            hmac_bad = True
        if hmac_bad:
            return ActionResult(False, "HMAC apply state is running or unresolved/unsafe — resolve it "
                                "before uninstalling.", data={"prep_blocked": "hmac"},
                                details=["  inspect processes (ps) first"] if sid else [],
                                next_commands=[f"lhpc hmac recover {sid}"] if sid else [])
        # 4) a fresh snapshot; an UNKNOWN component blocks
        try:
            snap = self.build_snapshot(fresh=True)
        except Exception as exc:
            return ActionResult(False, f"Could not assess component runtime state ({exc}) — refusing to "
                                "uninstall.", data={"prep_blocked": "snapshot"})
        unknown = [f"{ss.stack.id}/{cid}" for ss in snap.stacks
                   for cid, cs in ss.components.items() if cs.run_state == RunState.UNKNOWN]
        if unknown:
            return ActionResult(False, "Component runtime state is UNKNOWN (cannot prove it stopped) — "
                                "refusing to uninstall.", details=tuple(f"  {u}" for u in unknown),
                                data={"prep_blocked": "unknown"})
        # 5) the client stacks before the shared daemon: a failed client stop skips the daemon stop
        details = []
        clients = [ss.stack.id for ss in snap.stacks if ss.stack.main != self.DAEMON_ID
                   and any(cs.run_state in UP_STATES for cs in ss.components.values())]
        daemons = [ss.stack.id for ss in snap.stacks if ss.stack.main == self.DAEMON_ID
                   and any(cs.run_state in UP_STATES for cs in ss.components.values())]
        for sid, key in [(s, k) for s in clients for k in instances.stop_keys(self, s) or [s]]:   # each instance
            res = self.stop(sid, apply=True, _operator=False, inst=instances.resolve(self, key)[1] if "@" in key else None)
            details.append(f"  stop {key}: {res.summary}")
            if not res.ok:
                return ActionResult(False, f"Client stack '{sid}' did not stop cleanly — NOT stopping "
                                    "the shared daemon, and refusing to remove controller state.",
                                    details=tuple(details), data={"prep_blocked": "client_stop_failed"})
        # The MeshCore plugin manager's marker: after the client stops, as a clean stop clears it, and before the
        # daemon stops, as a refusal here must not cost the daemon a stop. `uninstall.sh --purge` would remove the
        # marker, and a reinstall in this boot would start a second manager beside what is left of the first.
        from . import meshcore_plugins
        if (_mp := meshcore_plugins.unclean_refusal(self._paths, "prepare the uninstall")) is not None:
            return ActionResult(False, _mp.summary, details=tuple(details) + tuple(_mp.details),
                                data={"prep_blocked": "meshcore_plugins"})
        for sid in daemons:
            res = self.stop(sid, apply=True, _operator=False)
            details.append(f"  stop {sid}: {res.summary}")
            if not res.ok:
                return ActionResult(False, f"Daemon stack '{sid}' did not stop cleanly — refusing to "
                                    "remove controller state.", details=tuple(details),
                                    data={"prep_blocked": "daemon_stop_failed"})
        # 6) a second fresh snapshot: nothing may be up or UNKNOWN
        try:
            snap2 = self.build_snapshot(fresh=True)
        except Exception as exc:
            return ActionResult(False, f"Could not re-assess component runtime state ({exc}) — refusing "
                                "to uninstall.", data={"prep_blocked": "snapshot"})
        still = [f"{ss.stack.id}/{cid}={cs.run_state.value}" for ss in snap2.stacks
                 for cid, cs in ss.components.items()
                 if cs.run_state in UP_STATES or cs.run_state == RunState.UNKNOWN]
        if still:
            return ActionResult(False, "Some components are still running/degraded/unknown after stop — "
                                "refusing to remove controller state.",
                                details=tuple(details) + tuple(f"  STILL {s}" for s in still),
                                data={"prep_blocked": "not_quiesced"})
        return ActionResult(True, "Quiescent: all managed stacks stopped and verified — safe to remove "
                            "controller state.", details=tuple(details), data={"quiescent": True})

    @invalidates_snapshot
    def controller_uninstall_guard_claim(self, pid: str, nonce: str, start_time: str) -> ActionResult:
        """Create the uninstall guard for uninstall.sh with the shell's pid, its nonce and its /proc start time, which
        tells a live owner from a reused pid. An existing guard is replaced only when its owner is proven dead (an
        interrupted uninstall); any other, also an unreadable one, refuses."""
        import json

        from . import reslock, runtime_fs, updater_units
        from .service_base import _guard_owner_ints, _proc_ceased
        guard = self._paths.under(updater_units.UNINSTALL_GUARD)
        try:
            pid_i = int(str(pid).strip())
            start_i = int(str(start_time).strip())  # 0 (the shell could not read /proc) is accepted
        except (TypeError, ValueError):
            return ActionResult(False, "Could not claim the uninstall guard: the owner identity "
                                "(pid, start time) must be decimal integers.")
        payload = json.dumps({"pid": pid_i, "nonce": nonce, "start_time": start_i})
        # One lock for claim, release and recovery: without it a concurrent claim could replace the guard between the
        # proof and the unlink.
        try:
            with reslock.operation_lock(self._paths, "uninstall.guard", "guard-claim"):
                try:
                    m = runtime_fs.open_marker_excl(self._paths, guard, payload)
                    m.close()
                    return ActionResult(True, "uninstall guard claimed.", data={"nonce": nonce})
                except FileExistsError:
                    pass                                  # a guard exists — decide below
                except Exception as exc:
                    return ActionResult(False, f"Could not claim the uninstall guard: {exc}",
                                        data={"claim_failed": True})
                try:
                    rec = json.loads(runtime_fs.read_text_regular(self._paths, guard, max_bytes=4096))
                    owner_pid, owner_start = _guard_owner_ints(rec)
                except Exception:
                    return ActionResult(False, "An uninstall guard already exists and is "
                                        "unreadable/malformed — refusing (verify no uninstall runs, "
                                        "then remove it).", data={"guard_unsafe": True})
                if not _proc_ceased(owner_pid, owner_start):
                    return ActionResult(False, "An uninstall is already in progress (its guard owner "
                                        "is alive) — refusing.", data={"guard_live": True})
                try:
                    runtime_fs.unlink(self._paths, guard)
                    m = runtime_fs.open_marker_excl(self._paths, guard, payload)
                    m.close()
                except Exception as exc:
                    return ActionResult(False, f"could not reclaim the stale uninstall guard: {exc}",
                                        data={"reclaim_failed": True})
                return ActionResult(True, "reclaimed a STALE uninstall guard (a previous uninstall "
                                    "was interrupted).", data={"nonce": nonce, "reclaimed": True})
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"another uninstall-guard operation is in progress ({busy}) — "
                                "retry.", data={"guard_contended": True})

    @invalidates_snapshot
    def controller_uninstall_guard_release(self, nonce: str) -> ActionResult:
        """Remove the uninstall guard if its `nonce` is the caller's; another or an unreadable one stays. No guard is a
        success."""
        import json

        from . import reslock, runtime_fs, updater_units
        path = self._paths.under(updater_units.UNINSTALL_GUARD)
        try:
            with reslock.operation_lock(self._paths, "uninstall.guard", "guard-release"):
                try:
                    rec = json.loads(runtime_fs.read_text_regular(self._paths, path, max_bytes=4096))
                except FileNotFoundError:
                    return ActionResult(True, "no uninstall guard to release.", data={"absent": True})
                except (OSError, PathContainmentError, ValueError):
                    return ActionResult(False, "uninstall guard is unreadable/unsafe — NOT removing "
                                        "it (foreign or tampered).", data={"unsafe": True})
                if not (isinstance(rec, dict) and rec.get("nonce") == nonce):
                    return ActionResult(False, "uninstall guard is owned by a different invocation — "
                                        "NOT removing it.", data={"foreign": True})
                try:
                    runtime_fs.unlink(self._paths, path)
                except (OSError, PathContainmentError) as exc:
                    return ActionResult(False, f"could not remove the uninstall guard: {exc}",
                                        data={"unlink_failed": True})
                return ActionResult(True, "uninstall guard released.", data={"released": True})
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"another uninstall-guard operation is in progress ({busy}) — "
                                "retry.", data={"guard_contended": True})

    @invalidates_snapshot
    def uninstall(self, target: str, apply: bool = False) -> ActionResult:
        """Remove the managed sources of `target` and, for a stack or all, the binary install. Refuses while a component
        concerned runs. A checkout that another component still uses stays, and so do config, secrets and profiles."""
        if (_r := self._controller_refusal(target)) is not None:
            return _r
        items = self._with_source(target)
        if not items:
            if not target:
                return ActionResult(False, "No sources.")
            st = self.stack(target)
            if st is not None:
                # A fetched artifact has no managed source: the clean removes it, not the uninstall.
                arts = [c.build_root for c in st.components if c.build_root]
                details = [f"  Its build artifact lives in {a} — removed by clean, not uninstall."
                           for a in arts]
                return ActionResult(
                    False,
                    f"Nothing to uninstall for '{target}': it has no managed source.",
                    details=details,
                    next_commands=([f"lhpc clean {target} --purge"] if arts else []))
            return self._unknown_stack(target)
        target_ids = {c.id for _, c in items}
        # A binary install is retired below, under the locks and after the running recheck: earlier, it could delete a
        # running stack's binary and then refuse. The running checks cover all components
        # of the stacks it belongs to.
        _retire_sids = [st.id for st in self.stacks() if (not target or st.id == target)
                        and self.binary_receipt_state(st.id)[0] != "absent"]
        guard_ids = target_ids | {c.id for st in self.stacks() if st.id in _retire_sids for c in st.components}

        # Refuse while a component concerned runs.
        snap = self.build_snapshot()
        running = sorted(cid for ss in snap.stacks for cid, st in ss.components.items()
                         if cid in guard_ids and st.run_state in UP_STATES)
        if running:
            return ActionResult(
                False, f"Refusing to uninstall '{target or 'all'}': component(s) running.",
                details=[f"  running: {', '.join(running)} — stop them first"],
                next_commands=[f"lhpc stack stop {k} --yes" for k in instances.stop_keys(self, target)])

        # For the plan; the apply classifies again under its locks.
        to_remove, kept, orphans, consumers = self._classify_uninstall_paths(items,
                                                                             target_ids)

        details = [f"  [remove] src/{p.split('/')[-1]} ({c.id})" for p, c in to_remove.items()]
        details += [f"  [keep — shared] src/{p.split('/')[-1]} still used by {', '.join(r)}"
                    for p, r in kept]
        details += [f"  [cleanup] orphaned ownership record for {p} (source already absent)"
                    for p in orphans]
        details.append("  (config, secrets and profiles are preserved)")
        if not apply:
            return ActionResult(
                True, f"Uninstall plan for '{target or 'all'}': remove {len(to_remove)}, "
                f"keep {len(kept)} shared.", details=details,
                next_commands=[f"lhpc uninstall {target} --yes"]
                if (to_remove or orphans) else [],
                data={"changes": len(to_remove) + len(orphans)})

        from . import reslock, source_registry
        inst = self._installer()
        out, ok, _binary_notes = [], True, []
        # Order: config lock, source recovery and all source-path locks of the target, the kept shared ones too (a Start
        # of the stack needs them), running recheck, binary retirement, new classification, source removal.
        self._op_seam("uninstall-preflight")
        all_paths = sorted({c.source.path for _, c in items})
        try:
            # Lock order: the admission before the config lock.
            with (self._admission_guard("uninstall", target or ""), self._config_stable(exclusive=True),
                  self._source_operation_guard(all_paths, op="uninstall")):
                self._op_seam("uninstall-locked")
                # A Start after the first check: refuse, nothing is removed yet.
                snap = self.build_snapshot(fresh=True)     # not a cached read
                running = sorted(cid for ss in snap.stacks
                                 for cid, st in ss.components.items()
                                 if cid in guard_ids and st.run_state in UP_STATES)
                if running:
                    return ActionResult(
                        False, f"Refusing to uninstall '{target or 'all'}': component(s) "
                        "started while the uninstall was acquiring its locks.",
                        details=[f"  running: {', '.join(running)} — stop them first"],
                        next_commands=[f"lhpc stack stop {k} --yes" for k in instances.stop_keys(self, target)])
                if (_mp := self._meshcore_plugins_refusal(f"uninstall '{target or 'all'}'",
                                                          target_ids)):
                    return _mp
                for _sid in _retire_sids:
                    # `force`: an unsafe receipt or an edited file must not keep the artifact
                    _br = self.binary_retire(_sid, force=True, locked=True)
                    _binary_notes.append(_br.summary)
                    ok = _br.ok and ok
                # Classified again, under the locks.
                to_remove, kept, orphans, consumers = self._classify_uninstall_paths(
                    items, target_ids)
                # The MeshCore identity is saved before its source tree goes: a reinstall must be the same node.
                _id_err = self.meshcore_identity_guard([c for _s, c in items])
                if _id_err:
                    return ActionResult(False, f"Refusing to uninstall '{target or 'all'}': "
                                               f"{_id_err}")
                for path, c in to_remove.items():
                    removed, lines = self._remove_source_leaf(path, c, consumers, inst,
                                                              allow_dirty=False)
                    out.extend(lines)
                    if not removed:
                        ok = False
                        continue
                    if not source_registry.remove_record(self._paths, path):
                        # Incomplete: a later uninstall or clean tries again.
                        out.append(f"  [fail] {path}: source removed, but the ownership "
                                   "record could not be dropped — re-run uninstall to retry")
                        ok = False
                for path in orphans:
                    # the record of an absent source, e.g. after a failed removal of the record
                    if source_registry.remove_record(self._paths, path):
                        out.append(f"  [cleaned] orphaned ownership record for {path}")
                    else:
                        out.append(f"  [fail] {path}: orphaned ownership record could not "
                                   "be removed")
                        ok = False
                # The kept shared paths: without this stack in the record the last user's uninstall can remove the
                # source.
                ok = self._depart_kept_paths(kept, target_ids, out) and ok
        except AdmissionRefused as _adm:
            return admission_refusal(_adm)
        except SourceTxnBlocked as blocked:
            return ActionResult(False, f"Uninstall blocked for '{target or 'all'}': {blocked}",
                                next_commands=["lhpc status"])
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"Uninstall blocked for '{target or 'all'}': {busy}",
                                next_commands=["lhpc status"])
        out += [f"  [kept — shared] src/{p.split('/')[-1]} (used by {', '.join(r)})"
                for p, r in kept]
        out[:0] = [f"  [binary] {n}" for n in _binary_notes]
        return ActionResult(ok, f"Uninstall {'applied' if ok else 'incomplete'} for "
                            f"'{target or 'all'}' (config preserved).",
                            details=out, next_commands=["lhpc status"])

    @invalidates_snapshot
    def clean(self, target: str, apply: bool = False, purge: bool = False) -> ActionResult:
        """DESTRUCTIVE ("Clean all"): remove what LHPC owns of one stack: its sources (also with local changes), binary
        install and build trees, its config, secrets and saved state, its logs, state markers and ownership records.
        Node identities go too, so a reinstall is a new node.

        Refused while a component runs; `apply` needs `purge` as well. A source that another stack uses stays, and so do
        local.toml, secrets.toml and the other stacks."""
        if (_r := self._controller_refusal(target)) is not None:
            return _r
        from . import reslock, source_fs, source_registry
        stack = self.stack(target)
        if stack is None:
            return self._unknown_stack(target)
        sid = stack.id
        comp_ids = {c.id for c in stack.components}

        snap = self.build_snapshot()
        running = sorted(cid for ss in snap.stacks for cid, st in ss.components.items()
                         if cid in comp_ids and st.run_state in UP_STATES)
        if running:
            return ActionResult(False, f"Refusing to clean '{sid}': component(s) running.",
                                details=[f"  running: {', '.join(running)} — stop them first"],
                                next_commands=[f"lhpc stack stop {k} --yes" for k in instances.stop_keys(self, sid)])

        # The removal set; the apply computes the sources again under its locks.
        consumers = self._source_consumers()
        src_remove, src_keep = [], []
        orphans: list = []                       # ownership records of absent sources
        for c in stack.components:
            if c.source is None:
                continue
            path = c.source.path
            if path in {p for p, _ in src_remove} or path in {p for p, _ in src_keep} \
                    or path in orphans:
                continue
            try:
                kind = source_fs.leaf_kind(self._paths, self._paths.resolve_source(path))
            except PathContainmentError:
                kind = "special"
            if kind == "absent":
                if source_registry.read_record(self._paths, path) is not None:
                    orphans.append(path)
                continue
            remaining = sorted(self._live_consumers(path, consumers) - comp_ids)
            (src_keep if remaining else src_remove).append((path, remaining))
        cfg_dir = self._paths.under("config", "stacks")
        cfg_files = []
        try:
            for name, is_link in runtime_fs.scandir_nofollow(self._paths, cfg_dir):
                if not is_link and (name == f"{sid}.toml" or name.startswith(f"{sid}@")):
                    cfg_files.append(name)
        except PathContainmentError:
            pass
        # A component without a `source` (a fetched package) has its build tree outside the sources.
        build_roots = [c.build_root for c in stack.components
                       if c.build_root and not c.source]
        # Saved state outside every checkout (MeshCom's node image), each instance's too.
        state_roots = instances.instance_rels(self._paths, stack, sorted({c.state_root for c in stack.components if c.state_root}), 1)
        # The stack's own secrets and its generated config files, each instance's too.
        secret_files = instances.instance_rels(self._paths, stack, sorted({n for c in stack.components for n in c.secret_files}), 0, ("config", "secrets"))
        gen_prefix = "{runtime}/config/files/"
        gen_files = instances.instance_rels(self._paths, stack, sorted({c.config_file.path[len(gen_prefix):] for c in stack.components
                            if c.config_file and c.config_file.path.startswith(gen_prefix)
                            and "/" not in c.config_file.path[len(gen_prefix):]}), 0, ("config", "files"))
        # The links that pre_steps publish there (voice's launcher links).
        link_dsts = [commands.TEMPLATE.subst(str(st.get("dst", ""))) for c in stack.components
                     for st in c.pre_steps if st.get("kind") == "symlink"]
        link_files = sorted({d[len(gen_prefix):] for d in link_dsts
                             if d.startswith(gen_prefix) and "/" not in d[len(gen_prefix):]})
        log_prefixes = tuple({f"install-{sid}"} | {f"{op}-{cid}" for op in ("build", "test",
                             "start", "post") for cid in comp_ids}
                             | {f"web-{op}-{t}" for op in ("start", "restart") for t in comp_ids | {sid}})
        markers = [*self._interactive_markers(sid),           # each instance's
                   self._paths.under("state", "running", f"{sid}.band"),     # a band marker: only deleted
                   restart_required.marker_path(self._paths, sid),   # and each instance's, also a removed radio's
                   *sorted(restart_required.marker_path(self._paths, sid).parent.glob(f"{sid}@r*.json")),
                   # a stop intent left behind, its own or an instance's, would pass to the reinstall
                   self._stop_intent_path(sid), *sorted(self._paths.under("state", "stop-intent").glob(f"{sid}@r*.json"))]

        details = [f"  [remove] src/{p.split('/')[-1]}" for p, _ in src_remove]
        details += [f"  [keep — shared] src/{p.split('/')[-1]} still used by {', '.join(r)}"
                    for p, r in src_keep]
        details += [f"  [cleanup] orphaned ownership record for {p} (source already absent)"
                    for p in orphans]
        details += [f"  [remove] {r} (managed build artifact)" for r in build_roots]
        details += [f"  [remove] {r} (the stack's own saved state)" for r in state_roots]
        details += [f"  [remove] config/secrets/{n} (the stack's own secret)" for n in secret_files]
        if secret_files or state_roots:
            details.append("  (identities in these go for good: a reinstall is a new node, and "
                           "peers must forget the old one)")
        details += [f"  [remove] config/files/{n} (generated config)" for n in gen_files]
        details += [f"  [remove] config/files/{n} (launcher link)" for n in link_files]
        details += [f"  [remove] config/stacks/{n}" for n in cfg_files]
        details += [f"  [remove] logs matching {', '.join(sorted(log_prefixes))}*",
                    "  [remove] its components' post-start launchers + results in state/post",
                    "  [remove] state markers, ownership records",
                    "  (config/local.toml, config/secrets.toml, files the stack does not declare "
                    "and other stacks are untouched)"]
        if not apply:
            return ActionResult(
                True, f"CLEAN plan for '{sid}': DESTRUCTIVE — removes sources, config, saved "
                "state, identities, logs and history for this stack.", details=details,
                next_commands=[f"lhpc clean {sid} --purge --yes"],
                data={"changes": len(src_remove) + len(orphans) + len(cfg_files)
                      + len(build_roots) + len(state_roots) + len(secret_files)
                      + len(gen_files) + len(link_files) + 1})
        if not purge:
            return ActionResult(False, f"Refusing to clean '{sid}': destructive purge "
                                "requires the explicit purge confirmation.",
                                next_commands=[f"lhpc clean {sid} --purge --yes"])

        out, ok = [], True
        self._op_seam("clean-preflight")
        # Order: config lock, source recovery and the locks of every source path, the kept shared ones too (without a
        # path the stack id), running recheck, binary retirement, new source sets, source removal.
        all_paths = sorted({c.source.path for c in stack.components if c.source}
                           | set(orphans)) or [sid]
        try:
            # Lock order: the admission before the config lock.
            with (self._admission_guard("clean", sid), self._config_stable(exclusive=True),
                  self._source_operation_guard(all_paths, op="clean")):
                self._op_seam("clean-locked")
                # A Start after the first check: refuse, nothing is removed yet.
                snap = self.build_snapshot(fresh=True)   # not a cached read
                running = sorted(cid for ss in snap.stacks
                                 for cid, st in ss.components.items()
                                 if cid in comp_ids and st.run_state in UP_STATES)
                if running:
                    return ActionResult(
                        False, f"Refusing to clean '{sid}': component(s) started while "
                        "the clean was acquiring its locks.",
                        details=[f"  running: {', '.join(running)} — stop them first"],
                        next_commands=[f"lhpc stack stop {k} --yes" for k in instances.stop_keys(self, sid)])
                if (_mp := self._meshcore_plugins_refusal(f"clean '{sid}'", comp_ids | {sid})):
                    return _mp
                # The binary is retired after the recheck: earlier, it could delete a running stack's binary and then
                # refuse. `force`: an edited file or an unsafe receipt must not keep it.
                if self.binary_receipt_state(sid)[0] != "absent":
                    _br = self.binary_retire(sid, force=True, locked=True)
                    out.append(f"  [binary] {_br.summary}")
                    ok = _br.ok and ok
                # No identity rescue here, unlike update and uninstall: a purge removes the identity too.
                # The source sets again, under the locks.
                consumers = self._source_consumers()
                src_remove, src_keep = [], []
                orphans = []
                for c in stack.components:
                    if c.source is None:
                        continue
                    path = c.source.path
                    if path in {p for p, _ in src_remove} \
                            or path in {p for p, _ in src_keep} or path in orphans:
                        continue
                    try:
                        kind = source_fs.leaf_kind(self._paths,
                                                   self._paths.resolve_source(path))
                    except PathContainmentError:
                        kind = "special"
                    if kind == "absent":
                        if source_registry.read_record(self._paths, path) is not None:
                            orphans.append(path)
                        continue
                    remaining = sorted(self._live_consumers(path, consumers)
                                       - comp_ids)
                    (src_keep if remaining else src_remove).append((path, remaining))
                # 1) sources: local changes may go, but without an ownership and identity proof the removal is refused.
                inst = self._installer()
                for path, _ in src_remove:
                    comp = next(c for c in stack.components
                                if c.source and c.source.path == path)
                    removed, lines = self._remove_source_leaf(path, comp, consumers, inst,
                                                              allow_dirty=True)
                    out.extend(lines)
                    if not removed:
                        ok = False
                        continue
                    if not source_registry.remove_record(self._paths, path):
                        out.append(f"  [fail] {path}: source removed, but the ownership "
                                   "record could not be dropped — re-run clean to retry")
                        ok = False
                ok = self._depart_kept_paths(src_keep, comp_ids, out) and ok
                # Build trees of components without a source, and saved state. What is not a directory is refused.
                for rel in (*build_roots, *state_roots):
                    try:
                        leaf = self._paths.under(*rel.split("/"))
                        st = runtime_fs.stat_leaf_nofollow(self._paths, leaf)
                        if st is None:                # absent — or an unsafe parent, which
                            source_fs.rmtree_at(self._paths, leaf)   # raises here, not skipped
                            out.append(f"  [removed] {rel} (already absent)")
                            continue
                        if not stat.S_ISDIR(st.st_mode):
                            raise PathContainmentError(f"not a directory: {rel}")
                        source_fs.rmtree_at(self._paths, leaf)
                        out.append(f"  [removed] {rel}")
                    except (OSError, PathContainmentError) as exc:
                        out.append(f"  [fail] {rel}: {exc}")
                        ok = False
                for path in orphans:
                    if source_registry.remove_record(self._paths, path):
                        out.append(f"  [cleaned] orphaned ownership record for {path}")
                    else:
                        out.append(f"  [fail] {path}: orphaned ownership record could "
                                   "not be removed")
                        ok = False
                # 2) the stack's own secrets + generated config, then per-stack config files
                for rel in ([("secrets", n) for n in secret_files]
                            + [("files", n) for n in gen_files]):
                    try:
                        leaf = self._paths.under("config", *rel)
                        gone = runtime_fs.stat_leaf_nofollow(self._paths, leaf) is None
                        runtime_fs.unlink(self._paths, leaf)
                        out.append(f"  [removed] config/{'/'.join(rel)}"
                                   + (" (already absent)" if gone else ""))
                    except (OSError, PathContainmentError) as exc:
                        out.append(f"  [fail] config/{'/'.join(rel)}: {exc}")
                        ok = False
                for name in link_files:
                    try:
                        runtime_fs.unlink_link(self._paths, self._paths.under("config", "files", name))
                        out.append(f"  [removed] config/files/{name}")
                    except (OSError, PathContainmentError) as exc:
                        out.append(f"  [fail] config/files/{name}: {exc}")
                        ok = False
                for name in cfg_files:
                    try:
                        runtime_fs.unlink(self._paths, cfg_dir / name)
                        out.append(f"  [removed] config/stacks/{name}")
                    except (OSError, PathContainmentError) as exc:
                        out.append(f"  [fail] config/stacks/{name}: {exc}")
                        ok = False
                # 3) markers (a missing one is fine)
                for m in markers:
                    try:
                        runtime_fs.unlink(self._paths, m)
                    except (OSError, PathContainmentError) as exc:
                        out.append(f"  [fail] {m.name}: {exc}")
                        ok = False
                out.append("  [removed] state markers")
                # 4) logs, except an active job's
                protected = {j.get("log") for j in self.active_jobs() if j.get("log")}
                removed_logs = 0
                try:
                    entries = runtime_fs.scandir_nofollow(self._paths,
                                                          self._paths.under("logs"))
                except PathContainmentError:
                    entries = []
                for name, is_link in entries:
                    if is_link or name in protected:
                        continue
                    stem = name.removesuffix(".prev.log").removesuffix(".log")   # + the cap's older half
                    if any(stem == p or stem.startswith(p + "-") for p in log_prefixes):
                        try:
                            runtime_fs.unlink(self._paths,
                                              self._paths.under("logs", name))
                            removed_logs += 1
                        except (OSError, PathContainmentError):
                            ok = False
                            out.append(f"  [fail] logs/{name}")
                out.append(f"  [removed] {removed_logs} log file(s)")
                # 5) post-start launchers and results of this stack's components: `<comp>-<pid>-<ns>.py|.result.json` by
                # name (lifecycle._launch_uid), `required-<hash>.result.json` by its recorded component. An unreadable
                # one is kept: it may be another stack's.
                uid_re = re.compile(rf"(?:{'|'.join(map(re.escape, sorted(comp_ids)))})"
                                    r"-\d+-\d+\.(?:py|result\.json)")
                removed_post = 0
                try:
                    post_dir = self._paths.under("state", "post")
                    post_entries = runtime_fs.scandir_nofollow(self._paths, post_dir)
                except (OSError, PathContainmentError):
                    post_entries = []
                for name, is_link in post_entries:
                    if is_link:
                        continue
                    stt = runtime_fs.stat_leaf_nofollow(self._paths, post_dir / name)
                    if stt is None or not stat.S_ISREG(stt.st_mode):
                        continue                  # regular files only
                    ours = bool(uid_re.fullmatch(name))
                    if not ours and re.fullmatch(r"required-[0-9a-f]{16}\.result\.json", name):
                        try:
                            meta = json.loads(runtime_fs.read_text_regular(
                                self._paths, post_dir / name, max_bytes=65536)).get("meta") or {}
                            ours = meta.get("comp") in comp_ids
                        except (OSError, PathContainmentError, ValueError, AttributeError):
                            ours = False
                    if ours:
                        try:
                            runtime_fs.unlink(self._paths, post_dir / name)
                            removed_post += 1
                        except (OSError, PathContainmentError):
                            ok = False
                            out.append(f"  [fail] state/post/{name}")
                out.append(f"  [removed] {removed_post} post-start file(s) in state/post")
        except AdmissionRefused as _adm:
            return admission_refusal(_adm)
        except SourceTxnBlocked as blocked:
            return ActionResult(False, f"Clean blocked for '{sid}': {blocked}",
                                next_commands=["lhpc status"])
        except reslock.ResourceBusy as busy:
            return ActionResult(False, f"Clean blocked for '{sid}': {busy}",
                                next_commands=["lhpc status"])
        out += [f"  [kept — shared] src/{p.split('/')[-1]} (used by {', '.join(r)})"
                for p, r in src_keep]
        return ActionResult(ok, f"Clean {'applied' if ok else 'INCOMPLETE'} for '{sid}'.",
                            details=out, next_commands=["lhpc status"])
