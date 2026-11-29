"""Binary channel — resolution helpers and coverage predicates (B3).

The "binary" channel is a fourth SELECTOR beside pinned/dev/stable, never a persisted
preference: a stack that DECLARES `[stack.binary]` and runs on a supported target defaults to
it, and a valid receipt keeps subsequent updates on it. Everything else — the source planners,
`adopt_source`, provenance — keeps seeing only the three source selectors.

This mixin owns the cheap questions ("may this stack use binary?", "is it on binary NOW?",
"which components does the artifact cover?") so no caller has to reach into the receipt module
or re-derive manifest facts.
"""

from __future__ import annotations

import os

from . import binary_extras, platforms, source_registry
from . import binary_receipt as brx
from .web_client import COMPONENT as WEB_CLIENT

# The targets the builder publishes for, with the stacks it builds there (None: every stack that declares a binary); the
# index entry is checked against the target at install time too. A PC (Meshtastic is not built for x86) gets these two.
_TARGET_STACKS = {"aarch64-trixie": None, "amd64-trixie": ("daemon", "meshcom"), "amd64-resolute": ("daemon", "meshcom")}
_ARCH = {"aarch64": "aarch64", "arm64": "aarch64", **dict.fromkeys(platforms.X86_MACHINES, "amd64")}


class BinaryChannelMixin:

    # ---- capability ------------------------------------------------------------------------

    def binary_spec(self, stack_id: str):
        """The stack's `[stack.binary]` declaration, or None when it has no binary channel."""
        st = self.stack(stack_id)
        return getattr(st, "binary", None) if st is not None else None

    def binary_target(self) -> str:
        """This box's artifact target id, '<arch>-<codename>' e.g. 'aarch64-trixie', 'amd64-resolute' ('' when unsupported).
        CPU, the arch's ELF interpreter and os-release are read through the system's fs seam (platforms.kernel_arch)."""
        arch = _ARCH.get(platforms.kernel_arch(self._system.fs))
        if not arch or not self._system.fs.exists(platforms.ELF_LOADER[arch]):
            return ""
        osrel = next((line.split("=", 1)[1].strip().strip('"') for line in
                      self._system.fs.read_text("/etc/os-release", 8192).splitlines()
                      if line.startswith("VERSION_CODENAME=")), "")
        return f"{arch}-{osrel}" if osrel else ""

    def binary_available(self, stack_id: str) -> tuple[bool, str]:
        """(available, reason). Declaration + platform only — no network, no index fetch, so
        this is safe on every GET/dashboard render."""
        spec = self.binary_spec(stack_id)
        if spec is None:
            return False, "no prebuilt binary is published for this stack"
        target = self.binary_target()
        if not target:
            return False, "this platform is not a supported binary target"
        if (stacks := _TARGET_STACKS.get(target, ())) is not None and stack_id not in stacks:
            return False, f"no binary is published for {target}"
        return True, ""

    def allowed_channels(self, stack_id: str) -> tuple[str, ...]:
        """Selectors this stack may be installed/updated with, binary first when available."""
        ok, _why = self.binary_available(stack_id)
        return ((self.BINARY_CHANNEL, *self.SOURCE_CHOICES)) if ok else self.SOURCE_CHOICES

    def default_channel(self, stack_id: str) -> str:
        """The channel a bare `install` uses (`update`: `stack_lane`). Binary WHERE
        AVAILABLE (a fresh Pi should not compile for hours), else `pinned` — not the branch tip —
        because a default install must land on a composition this release actually proved: the
        manifest pin. The image builder runs the
        same bare `auto-install`, so a fresh image ships the release's pins instead of whatever
        upstream happened to push that morning. `dev` stays available, as an explicit selector."""
        ok, _why = self.binary_available(stack_id)
        return self.BINARY_CHANNEL if ok else "pinned"

    def stack_lane(self, target: str) -> str:
        """A bare `update`'s lane (R1, CLI and web): `binary` while binary-installed and for a fetched release, else ""
        (`update` keeps each source on its own recorded selector; a source without a valid record: `pinned`)."""
        sid = self.stack_of(target) or target
        if target != WEB_CLIENT and sid and (self.fetched_version_state(sid) or self.on_binary_channel(sid)):
            return self.BINARY_CHANNEL
        return ""

    def channel_error(self, stack_id: str, channel: str) -> str:
        """"" when `channel` is usable for this stack, else the typed refusal reason."""
        if channel in self.SOURCE_CHOICES:
            return ""
        if channel != self.BINARY_CHANNEL:
            # Keep this wording — adapters and tests match on "invalid source".
            return (f"invalid source '{channel}' (choose "
                    f"{', '.join(self.allowed_channels(stack_id))})")
        ok, why = self.binary_available(stack_id)
        return "" if ok else f"binary channel unavailable for {stack_id!r}: {why}"

    # ---- current state ---------------------------------------------------------------------

    def binary_receipt_state(self, stack_id: str) -> tuple:
        """(state, receipt|None, reason) — the cheap four-state read (absent/valid/
        superseded/unsafe). Stacks without a binary declaration are always 'absent'."""
        if self.binary_spec(stack_id) is None:
            return "absent", None, ""
        # A receipt written INSIDE an open transaction is not authoritative yet: recovery may
        # still unwind it. Report unsafe until the transaction commits.
        from . import binary_install as _bi
        _j, _js = _bi.read_journal(self._paths)
        if _js == "unsafe":
            return "unsafe", None, ("a binary-install transaction is in an unreadable state — "
                                    "resolve state/binary/install.journal.json by hand")
        if _js == "valid" and _j is not None and _j.get("stack") == stack_id \
                and _j.get("state") != "committed":
            return "unsafe", None, (f"a binary install of {stack_id!r} is in progress or was "
                                    "interrupted — run it again to recover")
        return brx.receipt_state(self._paths, stack_id)

    def _receipt_backup(self, stack_id: str) -> tuple:
        """(the receipt's raw text a transaction journals before a change, refusal); None = no receipt, so the
        rollback removes the failed change's one. A receipt file that is there but whose text cannot be read
        refuses: taken for none, the rollback would delete it (G2-UPDCHAIN-A D2)."""
        raw = brx.read_raw(self._paths, stack_id)
        if raw is None and os.path.lexists(brx.receipt_path(self._paths, stack_id)):
            return None, "the installed binary receipt could not be read for its backup"
        return raw, ""

    def on_binary_channel(self, stack_id: str) -> bool:
        """True while the stack is installed from a binary artifact (receipt VALID)."""
        return self.binary_receipt_state(stack_id)[0] == "valid"

    def _binary_ready(self, comp) -> str | None:
        """The binary branch of the start readiness (`install_blocker`); None off it. It holds a
        component the stack's binary spec covers while the stack's receipt is valid or unsafe:
        "" = it may start, the receipt is valid and records it (no hashing at start; the hash
        check stays at install). An unsafe receipt or an interrupted transaction refuses, never a
        source fallback; a superseded or absent receipt is the source branch. A binary built from
        other commits than today's pins starts: a moved pin is an update, not a broken install."""
        sid = self.stack_of(comp.id) or comp.id
        spec = self.binary_spec(sid)
        if spec is None or comp.id not in spec.covers:
            return None
        state, rec, why = self.binary_receipt_state(sid)
        if state == "unsafe":
            return why or f"the binary install of {sid!r} is unsafe — resolve it first"
        if state != "valid":
            return None
        if comp.id in self._binary_missing(sid, rec):
            return self._binary_predates(sid, [comp.id])
        return ""

    def _binary_missing(self, sid: str, rec) -> list:
        """THE binary readiness rule (U8): the covered components the installed receipt records no commit for. The
        start refuses each (`_binary_ready`), freshness never calls such an install current (`binary_freshness`)
        and the install never keeps it (`_binary_current`): one rule, so the three cannot disagree."""
        spec = self.binary_spec(sid)
        return sorted(c for c in (spec.covers if spec else ()) if c not in rec.components)

    @staticmethod
    def _binary_predates(sid: str, cids) -> str:
        return (f"the installed binary predates {', '.join(cids)}: lhpc update {sid} when a published binary covers "
                "it, else install it from source")

    def binary_install_refusal(self, stack_id: str) -> bool:
        """True when this stack's last FAILED console install job was the typed refusal (no published
        binary this lhpc can install), from its job result only (no index fetch on a GET). Dismissing the
        job deletes that record, so a dismissed banner is gone with it."""
        from . import jobresult
        rec = jobresult.read_one(self._paths, f"install-{stack_id}.log")
        return bool(rec) and rec.get("state") == "failed" and "refusal" in rec

    def binary_capable(self, component_id: str) -> bool:
        """True when a binary artifact CAN provide this component (its stack's spec covers it),
        whatever channel it is on now: its build marker ships inside that artifact, so it stays
        the static text every controller reads the same way (see `_consumed_source_lines`)."""
        from . import build_plan
        return build_plan.artifact_capable(self.stack(self.stack_of(component_id)
                                                      or component_id), component_id)

    def binary_covers(self, component_id: str) -> bool:
        """True when this component's source/build is currently provided by a binary artifact.
        The single primitive every predicate/gate uses — never re-derive it."""
        sid = self.stack_of(component_id) or component_id
        spec = self.binary_spec(sid)
        if spec is None or component_id not in spec.covers:
            return False
        return self.on_binary_channel(sid)

    def _requirement_source(self, comp) -> str:
        """The install source `Requirement.holds_on` judges `comp` on: "binary" while a binary covers it, else its
        source's recorded selector ("pinned" without a valid record), else "" (no source: every requirement holds)."""
        if self.binary_covers(comp.id):
            return self.BINARY_CHANNEL
        src = getattr(comp, "source", None)
        return source_registry.recorded_selector(self._paths, src.path) if src is not None else ""

    # The remedy an artifact-managed runtime dependency needs — ONE string, so the dependency
    # report and the start refusal cannot drift apart (they did: the report said "not needed" for
    # exactly what the start gate refused to start without).
    ARTIFACT_MISSING_NOTE = ("binary-managed runtime dependency is missing — the artifact was "
                             "supposed to deliver it; reinstall the binary artifact")

    def binary_requirement_class(self, comp_id: str, req) -> str:
        """THE shared verdict for one requirement of one component: "blocker" | "irrelevant" |
        "artifact-missing". Used by BOTH `start_blocking_requirements()` and `deps.stack_report()`.

        A `provisioned` requirement is installed into the runtime root by the BUILD, and on the
        binary channel there is no build — but that does not make them all irrelevant:

          * PURE BUILD TOOLS (PlatformIO) are nothing the artifact ships and nothing the operator
            can act on -> "irrelevant". Blocking start on one is a dead end: MeshCom refused to
            start with "missing pio" on a box whose firmware came prebuilt.
          * Things the ARTIFACT delivers (the Meshtastic CLI venv, the QEMU binary) are real runtime
            prerequisites -> "artifact-missing". The manifest is explicit that a box lacking the CLI
            venv must be "refused up front instead of starting and silently failing to apply the
            region", and cheap receipt validation only restats PROOF paths, so deleting just that
            venv leaves the receipt valid — this classification is the only thing that notices.

        The receipt says which is which: a path the receipt OWNS was supposed to be delivered."""
        if not getattr(req, "provisioned", False) or not self.binary_covers(comp_id):
            return "blocker"
        state, rec, _why = self.binary_receipt_state(self.stack_of(comp_id) or comp_id)
        if state != "valid" or rec is None:
            return "irrelevant"                    # no artifact owns anything here
        owned = set(rec.files) | set(getattr(rec, "owned_dirs", ()) or ())
        root = str(self._paths.runtime_root).rstrip("/") + "/"
        path = self._lifecycle()._resolve_req_path(getattr(req, "check_file", "") or "")
        rel = path[len(root):] if path.startswith(root) else ""
        if rel and (rel in owned or any(rel.startswith(d.rstrip("/") + "/") for d in owned)):
            return "artifact-missing"
        return "irrelevant"

    def binary_artifact_repair(self, comp_id: str) -> str:
        """The one command that repairs an artifact-managed runtime dependency."""
        return f"lhpc install {self.stack_of(comp_id) or comp_id} --source binary --yes"

    def build_remedy(self, stack_id: str, comp_id: str = "", source_state=None) -> str:
        """THE command that makes an unbuilt component built — one string, so every refusal that names it agrees.

        On the binary channel there is no build: `lhpc build` is refused there, so pointing an
        operator at it is a dead end. A covered component that reads NOT built means the
        installed artifact no longer matches what the manifest describes (its recorded build
        inputs moved), and the repair is a reinstall of the artifact. Else `source_registry.stale_build_verb`.
        """
        if comp_id and self.binary_covers(comp_id):
            return self.binary_artifact_repair(comp_id)
        if comp_id and self.on_binary_channel(stack_id) and comp_id in {c.id for c in binary_extras.components(self, stack_id)}:
            return f"lhpc build {comp_id}"            # the stack build stays refused on the binary channel
        stack = self.stack(stack_id)
        verb = source_registry.stale_build_verb(self._paths, stack, comp_id, source_state)
        # A part nothing else of its stack needs (`skippable`) builds alone: a stack build rebuilds every part.
        return f"lhpc {verb} {comp_id if verb == 'build' and stack and stack.skippable(comp_id) else stack_id}"

    def install_remedy(self, stack_id: str, comp) -> str:
        """THE command that makes the absent source component `comp` startable: its stack's recorded source lane + the
        part's build (install adopts only); the bare form (default channel) on the binary channel or with no lane."""
        src = getattr((st := self.stack(stack_id)) and st.main_component, "source", None)
        lane = "" if src is None or self.on_binary_channel(stack_id) else \
            source_registry.recorded_selector(self._paths, src.path, default="")
        if not lane:
            return f"lhpc install {stack_id}"
        build = f" && {self.build_remedy(stack_id, comp.id)}" if comp.build_steps else ""
        return f"lhpc install {stack_id} --source {lane} --yes{build}"

    def _local_gpsd_needed(self) -> bool:
        """Is a gpsd on THIS box actually part of the configured position source?

        Read defensively: this sits on the start gate and on read-only dependency views, so a
        config problem must not raise here — and "no GPS configured" is the common case.
        """
        try:
            return bool(self.config().gps.local_gpsd)
        except (OSError, ValueError, AttributeError):
            return False

    def start_blocking_requirements(self, comp) -> list:
        """`missing_requirements(comp)` minus the ones a binary artifact makes IRRELEVANT, via the
        shared classifier. Returns `Requirement` objects unchanged for ordinary blockers; an
        artifact-managed one is returned with the binary remedy substituted, so `req_remediation()`
        and every downstream renderer keep working untouched."""
        import dataclasses as _dc
        miss = self._lifecycle().missing_requirements(comp)
        # A CONDITIONAL soft dependency must never block a start. `gpsd` is only real when the
        # configured position source is a gpsd on THIS box; with the source off, remote, or
        # reading a device directly there is nothing to install, and treating it as missing
        # made a whole stack refuse to start over a package it does not need.
        src = self._requirement_source(comp)          # a build tool / -dev probe skips on the binary lane
        miss = [r for r in miss
                if not (getattr(r, "gps", False) and not self._local_gpsd_needed()) and r.holds_on(src)]
        if not miss or not self.binary_covers(comp.id):
            return miss
        out = []
        for req in miss:
            verdict = self.binary_requirement_class(comp.id, req)
            if verdict == "irrelevant":
                continue
            out.append(req if verdict != "artifact-missing" else
                       _dc.replace(req, install=self.binary_artifact_repair(comp.id),
                                   note=self.ARTIFACT_MISSING_NOTE))
        return out

    def binary_block_reason(self, stack_id: str, action: str = "build") -> str:
        """Reason string for actions a binary-installed stack cannot do (build, host tests,
        HMAC changes), or "" when the action is fine."""
        if not self.on_binary_channel(stack_id):
            return ""
        return (f"{stack_id} is installed from a prebuilt binary — {action} needs the source "
                f"channel (install it with --source pinned first)")
