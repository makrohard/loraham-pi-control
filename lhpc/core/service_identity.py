"""Mixin of ControllerService: the operator identity, callsigns, identity resolution and enforcement.

Adapters import lhpc.core.services only. Split from service_params.py unchanged."""
from __future__ import annotations

from . import instances as _instances
from . import restart_required as _rr
from .service_base import ActionResult
from .snapshot_memo import invalidates_snapshot


class IdentityMixin:

    def operator_callsign_correction(self) -> str:
        """A VALIDATED base-callsign suggestion derived from a non-base stored global, or ""
        when no valid base can be derived (the card then shows a generic example instead —
        a printed remedy must never itself fail validation)."""
        from . import validators
        call = str(self.config().operator.callsign or "").strip()
        derived = call.split("-")[0].split("/")[0]
        try:
            return validators.callsign_base(derived)
        except validators.ValidationError:
            return ""

    def operator_callsign_legacy(self) -> bool:
        """True when a STORED global operator callsign is not a valid BASE callsign (a
        hand-edited value carrying an SSID/suffix): it does not inherit, and the global
        card shows the correction. Read-only."""
        from . import validators
        call = str(self.config().operator.callsign or "").strip()
        if not call:
            return False
        try:
            validators.callsign_base(call)
            return False
        except validators.ValidationError:
            return True

    @invalidates_snapshot
    def set_operator_identity(self, callsign: str | None = None) -> ActionResult:
        """THE ONE authoritative global-identity mutation. Under a single exclusive config
        critical section (`config_lock` — the same file starts hold SHARED via
        `_config_stable`, so a start either completes before we acquire, and is seen
        running, or waits and then reads the NEW global): reload fresh state, determine the
        RUNNING licensed stacks that inherit (judged on each stack's ACTUAL running band),
        then commit the `[operator]` patch AND every restart-required marker in ONE
        all-or-recoverable transaction — no partial result (the previous
        snapshot-before-lock + best-effort markers were racy, band-blind and non-atomic).
        An explicit empty string clears the global; other `[operator]` keys are preserved."""
        from . import config as _config
        from .validators import ValidationError
        from .validators import callsign_base as _v_call
        if callsign is None:
            return ActionResult(False, "nothing to set — pass --callsign")
        try:
            new_call = _v_call(callsign)
        except ValidationError as exc:
            return ActionResult(False, f"invalid operator identity: {exc}")
        local_path = self._paths.runtime_root / "config" / "local.toml"
        keep_unsafe: list = []
        try:
            with _config.config_lock(self._paths):
                # PENDING-JOURNAL RECOVERY FIRST: an interrupted earlier
                # transaction may have left local.toml partially written — reading/patching
                # it before recovery would resurrect rolled-back data or drop restored keys.
                # Everything below reads the RECOVERED state.
                if _config.recover_config_transaction(self._paths)[0] is _config.ConfigRecovery.BLOCKED:
                    return ActionResult(False, "a pending configuration transaction could "
                                        "not be recovered — nothing was changed "
                                        "(journal retained; see lhpc doctor)")
                self._invalidate_config()          # fresh, lock-consistent, recovered
                old_call = str(self.config().operator.callsign or "").strip()
                # Each instance's INHERITED value before vs after (inheritable_global of the old and the new call): comparing
                # the normalized new global against the RAW stored one flagged a merely re-saved SSID-bearing or
                # lowercase global (no effective identity change) as restart-required.
                affected: list = []                # (instance key, run_band)
                if new_call != old_call:
                    for st in self.stacks():
                        # ACTIVE = main running, OR the GUI fallback is what runs here and
                        # its interactive marker is presented (Voice on Lite: the main is
                        # gui-skipped, the operator runs the TUI — its shared config still
                        # carries the inherited callsign).
                        unknown = self.stack_running(st.id) and _instances.running_insts(self, st.id) is None
                        eb = self._effective_band(st.id, "") if unknown else ""   # unknown (DEC-W384de): the running
                        for i in _instances.saved_insts(self, st.id):            # band's instances are live (all if "")
                            active, run_band = (True, i.band) if unknown and i is not None and eb in ("", i.band) \
                                else self.active_config_consumer(st.id, inst=i)
                            rows = self.identity_resolution(st.id, run_band, i) if active else []
                            if not any(r["enforce"] == "licensed" and not r["explicit"] for r in rows):
                                continue           # not live, or nothing here inherits the global
                            # ...and only when what it INHERITS changes: an SSID-bearing or lowercase global
                            # re-saved unchanged leaves every effective identity identical (nothing to restart).
                            lic = next(r for r in rows if r["enforce"] == "licensed")   # G1-K8F-S4-1 N1: no _before
                            if self.inheritable_global(lic, new_call)[0] != self.inheritable_global(lic, old_call)[0]:
                                affected.append((_instances.key(st.id, i), run_band))
                # ONE transaction: the [operator] patch + every marker, all-or-recoverable.
                data = dict(_config._load_runtime_toml(self._paths, local_path))
                _config._patch_local_table(data, "operator", {"callsign": new_call})
                targets = [("local", local_path,
                            _config.render_local_tables(data), 0o600)]
                for k, run_band in affected:         # exactly the affected instances' own markers
                    _pre = self.restart_required(k)
                    if _pre is not None and _pre.get("unsafe"):
                        keep_unsafe.append(k)    # left byte-identical, and disclosed below
                        continue
                    targets.append(("state", _rr.marker_path(self._paths, k),
                                    self.restart_marker_payload(k, ["callsign (inherited global)"], run_band), 0o600))
                _config._apply_config_transaction_locked(self._paths, targets)
        except _config.ConfigRecoveryRequired:
            return ActionResult(False, "a pending configuration transaction could "
                                "not be recovered — nothing was changed "
                                "(journal retained; see lhpc doctor)")
        except _config.ConfigLockBusy as exc:
            return ActionResult(False, f"settings not saved — {exc}")
        except (OSError, _config.ConfigError) as exc:
            return ActionResult(False, f"could not save operator identity: {exc}")
        self._invalidate_config()
        notes = [f"  {sid}: ACTIVE with the old inherited callsign"
                 + (f" (band {rb})" if rb else "")
                 + " — restart it to apply the new one" for sid, rb in affected
                 if sid not in keep_unsafe]
        notes += [f"  WARNING: {sid}'s existing restart-required marker is unreadable/"
                  "malformed — left untouched (safe-side); it already demands attention"
                  for sid in keep_unsafe]
        return ActionResult(True, "operator identity saved",
                            details=[f"  callsign = {new_call or '(unset)'}", *notes],
                            next_commands=[f"lhpc stack restart {_instances.named(self, sid)}"
                                           for sid, _rb in affected])

    # Generic first-start identities: a saved value EQUAL to one of these is a
    # generated default that survived a form round-trip, not a deliberate identity — it must
    # not satisfy the deliberate-configuration requirement. (A user genuinely wanting one of
    # these names is indistinguishable from the default; the contract resolves that in favor
    # of refusing.)
    _IDENTITY_PLACEHOLDERS: tuple = ("LoRaHAM Pi", "LHPi", "pyMC", "N0CALL", "XX0XXX-00",
                                     "NODENAME", "SHORTNAME", "YOURCALL")

    def _is_identity_placeholder(self, value: str) -> bool:
        """Case-INSENSITIVE: `lhpi` is the same placeholder as `LHPi`, and a node must never
        advertise the very placeholder the rule exists to prevent. Node names are free text — only callsigns get upper-cased —
        so the comparison has to fold case itself."""
        return value.strip().casefold() in {p.casefold() for p in self._IDENTITY_PLACEHOLDERS}

    def _identity_fields(self, target: str, inst=None, *, mode_free: bool = False) -> list[dict]:
        """EVERY operator-identity field CALL/node enforcement guards (a stack may have more
        than one — Meshtastic requires both its long and short node names). Scoped to the
        target: a STACK target inspects every component; a direct COMPONENT target only that
        component. The daemon is exempt. Licensed fields sort first (the primary remedy).
        `field` is the Settings form field (`c_`/`f_` scheme) — the row a refused start sends
        the operator to."""
        if self._is_daemon_target(target):
            return []
        out: list[dict] = []
        for c in self._target_components(target):
            candidates = [("run", p) for p in c.run_params]
            candidates += [("file", p) for p in (c.config_file.params if c.config_file else ())]
            for kind, p in candidates:
                enforce = self._IDENTITY_ENFORCE.get(getattr(p, "validator", ""))
                if not enforce:
                    continue
                out.append({"comp": c.id, "name": p.name, "kind": kind, "enforce": enforce,
                            "validator": getattr(p, "validator", ""),
                            "label": p.label or p.name,
                            "field": self._config_field(target, kind, c.id, p.name),
                            "default": str(getattr(p, "default", "") or "")})
        from . import meshcore_mode as _mm
        if (not mode_free and any(r["comp"] == _mm.NODE_ID for r in out)     # mode_free: the licensed rows (no mode)
                and not _mm.chat_identity_required(self.meshcore_mode(inst))):
            # Repeater-only: no Companion runs, so the chat node's name is not an identity to
            # enforce (the repeater's own name is checked by `meshcore_mode.start_refusal`).
            out = [r for r in out if not (r["comp"] == _mm.NODE_ID and r["name"] == "node_name")]
        out.sort(key=lambda r: r["enforce"] != "licensed")
        return out

    def _identity_field(self, target: str) -> dict | None:
        """The PRIMARY identity field (compat: first licensed, else first node field); its one caller reads only a
        licensed row, which no MeshCore mode changes, so no mode is read (K8f S4-2, D3 B6)."""
        fields = self._identity_fields(target, mode_free=True)
        return fields[0] if fields else None

    def _identity_cmd(self, target: str, rec: dict, value: str, band: str = "", inst=None) -> str:
        """THE copyable `lhpc config` command for one identity field — key derived from the
        param model, addressed to the instance (K8, W308/W310: a band caller's band names its band's instance).
        Every displayed remedy (hints AND resolution problem text) renders through here, so
        a correction always targets the exact field and instance that was refused."""
        kind = "run" if rec["kind"] == "run" else "file"
        key = self._param_key(target, kind, rec["comp"], rec["name"])
        if band and not getattr(inst, "rid", "") and self.stack_bands(self.stack_of(target) or target):
            inst = _instances.store_inst(self, self.stack_of(target) or target, band, inst)
        return f"lhpc config {_instances.key(target, inst)} {key} {value}"

    def _identity_bundle_key(self, target: str, rec: dict) -> str:
        """The `save_config_bundle` key for one identity field — THE single spelling used by the
        extractor, the policy and the writer."""
        kind = "run" if rec["kind"] == "run" else "file"
        key = self._param_key(target, kind, rec["comp"], rec["name"])
        return key if kind == "run" else f"file_{key}"

    def _identity_config_hints(self, target: str, band: str = "", inst=None) -> list[str]:
        """The copy-pasteable remedies for a start refused over missing/invalid identities:
        ONE `lhpc config <stack> <field> <value>` per problem field — a fresh Meshtastic
        refusal prints BOTH node_name and node_short in the same attempt (first-problem-only
        would force two failed starts). Field names derive from the manifest/
        param model (`_param_key`), never a hand-kept map. For a licensed stack the optional
        global fallback rides along as a comment on the first line, never the lead."""
        # BAND-AWARE: the refusal that prints these is judged on the
        # running/launch band, so the remedy must target THAT band's store — a hint
        # without --band saved into the primary band and the same refusal repeated.
        rows = self.identity_resolution(target, band, inst)           # a listed copy's own values and target
        bad = [r for r in rows if r["problem"]] or rows
        if not bad:
            return [f"lhpc config {target}"]
        out = []
        for n, r in enumerate(bad):
            # SHELL-SAFE replace-me templates (<angle-bracket> placeholders
            # are shell redirection operators, and quoted ones reach validation literally).
            # Every placeholder is an UPPERCASE marked token the trailing comment names.
            example, what = {
                "callsign": ("YOURCALL-10", "YOURCALL-10 = your callsign (+optional SSID)"),
                "callsign_voice": ("YOURCALL", "YOURCALL = your callsign (or portable form)"),
                "callsign_meshcom": ("YOURCALL-99",
                                     "YOURCALL-99 = your callsign (+optional suffix)"),
                "node_short": ("SHORTNAME", "SHORTNAME = your short node name (max 4)"),
            }.get(r["validator"], ("NODENAME", "NODENAME = your node name"))
            cmd = self._identity_cmd(target, r, example, band, inst) + f"   # {what}"
            if n == 0 and r["enforce"] == "licensed":
                cmd += ("; or once for every licensed stack: "
                        "lhpc config operator --callsign YOURCALL")
            out.append(cmd)
        return out

    def inheritable_global(self, rec: dict, candidate: str | None = None) -> tuple:
        """`(value, reason)`: the global operator callsign AS THIS FIELD WOULD INHERIT IT, or
        `("", why)` when there is no global or this stack's protocol cannot carry it. THE single
        accept-decision of `identity_resolution` (what a stack effectively uses) and the
        save's inherited-value check —
        the Web pre-gate refused a licensed clear while the service persisted it first, so the
        same submission had two different persistence semantics. The reason is returned rather
        than swallowed so the caller can word its remedy without recomputing the failure."""
        from . import validators
        cand = (str(self.config().operator.callsign or "") if candidate is None
                else str(candidate)).strip()
        if not cand:
            return "", ""
        validate = validators._NAMED.get(rec["validator"])
        try:
            base = validators.callsign_base(cand)
            return (validate(base) if validate else base), ""
        except validators.ValidationError as exc:
            return "", str(exc)

    def identity_resolution(self, target: str, band: str = "", inst=None) -> list[dict]:
        """THE authoritative effective-identity resolution of the SAVED configuration — every
        consumer (start plan + apply gates, Settings views, CLI hints, TX tests) reads precedence
        from here. The explicit local value is the STORED one (`_stored_param_value`), never the
        manifest default: an empty local field MEANS "inherit" (licensed) or "missing"
        (unlicensed), and resolution must see that emptiness, not a substituted default.

        Per identity field: {**rec, "explicit", "effective", "source", "problem"} where
        `source` is "local" | "global" | "missing" and `problem` ("" = fine) is the
        actionable refusal text. Rules:
          * licensed: non-empty local -> local; else a configured global operator callsign
            -> inherited (validated by THIS stack's own validator — a global that this
            stack's protocol cannot carry is a named problem, never silently used);
            else missing.
          * unlicensed: local only — the global operator callsign is NEVER consulted; a
            generic default (LoRaHAM Pi/LHPi/pyMC/...) does not count as configured.
        The local field is never populated by inheritance — it stays empty and keeps
        meaning "inherit"."""
        from . import validators
        out = []
        global_call = str(self.config().operator.callsign or "").strip()
        for rec in self._identity_fields(target, inst):
            kind = "run" if rec["kind"] == "run" else "file"
            explicit = self._stored_param_value(target, kind, rec["comp"], rec["name"],
                                                band, inst).strip()
            validate = validators._NAMED.get(rec["validator"])
            row = dict(rec)
            row.update({"explicit": explicit, "effective": "", "source": "missing",
                        "problem": ""})
            if rec["enforce"] == "licensed":
                cand, src = (explicit, "local") if explicit else (global_call, "global")
                if not cand:
                    row["problem"] = (f"a callsign is required to start '{target}' — set "
                                      f"'{rec['name']}' (or the global operator callsign)")
                elif src == "global":
                    # The GLOBAL is a BASE callsign only. A stored value carrying an
                    # SSID/suffix (e.g. N0CALL-12) must NOT inherit — it would stamp the
                    # SAME SSID onto every licensed stack, the exact problem per-stack
                    # identities exist to solve. Reported with the correction, never
                    # silently used or rewritten (operator ruling). Every derived remedy is
                    # VALIDATED before it is printed (an N0CALL or 8-char value
                    # can produce a correction that itself fails validation).
                    inherited, why = self.inheritable_global(rec)
                    if inherited:
                        row["effective"], row["source"] = inherited, "global"
                    else:
                        remedies = []
                        try:                       # can this stack carry the stored value AS-IS?
                            if validate:
                                validate(cand)
                            remedies.append("keep per-stack SSIDs local ("
                                            + self._identity_cmd(target, rec, cand, band, inst)
                                            + ")")
                        except validators.ValidationError:
                            pass
                        # ONE base-correction rule, shared with the dashboard card. Never printed
                        # unless the derived value itself validates.
                        base = self.operator_callsign_correction()
                        remedies.append(
                            f"set the global to its base (lhpc config operator --callsign {base})"
                            if base else
                            "set the global to your bare base callsign (lhpc config operator "
                            "--callsign YOURCALL — YOURCALL = your own call)")
                        row["problem"] = (f"global operator callsign for '{rec['name']}': "
                                          f"{why} — " + " and ".join(remedies))
                else:
                    try:
                        row["effective"] = validate(cand) if validate else cand
                        row["source"] = "local"
                    except validators.ValidationError as exc:
                        row["problem"] = f"saved value for '{rec['name']}': {exc}"
            else:
                if not explicit or self._is_identity_placeholder(explicit):
                    row["problem"] = (f"'{rec['name']}' is required to start '{target}' — a "
                                      "local node identity (the global operator callsign is "
                                      "never used here)")
                else:
                    try:
                        row["effective"] = validate(explicit) if validate else explicit
                        row["source"] = "local"
                    except validators.ValidationError as exc:
                        row["problem"] = f"saved value for '{rec['name']}': {exc}"
            out.append(row)
        return out

    def _materialize_inherited_identity(self, target: str, band: str, inst=None) -> tuple[dict, dict]:
        """AFTER enforcement approved a start/restart: (run_values, file_values), API-keyed, with
        the EFFECTIVE value for every licensed identity field that inherits the global operator
        callsign — the ONE launch-time overlay on the saved configuration, never persisted (the
        local field stays empty and keeps meaning "inherit"). Without it the argv/config-file
        build reads the empty local value and the station launches WITHOUT the identity the
        refusal gate just approved."""
        p: dict = {}
        fo: dict = {}
        for r in self.identity_resolution(target, band, inst):
            if r["source"] != "global":
                continue
            kind = "run" if r["kind"] == "run" else "file"
            key = self._param_key(target, kind, r["comp"], r["name"])
            (p if kind == "run" else fo)[key] = r["effective"]
        return p, fo

    def effective_identity(self, target: str, band: str = "", inst=None) -> str:
        """The stack's primary effective identity value ("" when unresolvable) — for TX-test
        payloads and displays; never a hidden placeholder."""
        rows = self.identity_resolution(target, band, inst)
        return rows[0]["effective"] if rows else ""

    def enforce_identity(self, target: str, band: str = "", inst=None) -> tuple[bool, list, str]:
        """Whether `target` may start given its identity rules, judged on the SAVED configuration
        (the plan and the locked apply share it). Returns (ok, fields, message): `fields` is
        EVERY Settings field to highlight (Meshtastic has two required names) and `message`
        names every problem. Delegates entirely to `identity_resolution` — the one
        precedence/validation path all consumers share."""
        rows = self.identity_resolution(target, band, inst)
        bad = [r for r in rows if r["problem"]]
        if not bad:
            return (True, [r["field"] for r in rows], "")
        return (False, [r["field"] for r in bad], "; ".join(r["problem"] for r in bad))

    def _identity_note(self, idrec: dict | None, value: str) -> tuple:
        """`(hint, note)` for one identity row — ONE wording used by BOTH the Settings page and
        the Start/Restart panel. They had drifted, each being right about one thing: Settings
        only claimed "overrides the global" when a value was actually present, while the panel
        alone surfaced an unlicensed field's problem text. Both behaviours are kept here."""
        if not idrec:
            return "", ""
        value = (value or "").strip()
        if idrec["enforce"] != "licensed":
            return "", (idrec["problem"] if (idrec["problem"] and value) else
                        "local node identity — required; never the operator callsign")
        if idrec["source"] == "global" and not value:
            return (f"inherits global {idrec['effective']}",
                    f"empty = inherits the global operator callsign ({idrec['effective']})")
        if idrec["problem"]:
            return "", idrec["problem"]
        if not value:
            return "", ""
        # Only claim an override when there is actually a global to override.
        return "", ("overrides the global operator callsign"
                    if str(self.config().operator.callsign or "").strip() else "")
