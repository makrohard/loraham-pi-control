"""Managed Firewall — controller service mixin (candidate derivation + status).

Turns the operator's saved lhpc configuration into the unprivileged CANDIDATE (the intent
half of the two-hash model), reads the root-written receipt into the three honest status
dimensions (declared / persistent / live-enforced), and renders the operator apply/reset
scripts. It runs no privileged command itself. The root helper changes the rules: run by the operator
with sudo, asked by LHPC over its socket (firewall_auto.py), or loading the applied rules at boot.
"""

from __future__ import annotations

import ipaddress
import json
import os
import stat

from . import ap_network, firewall_auto
from . import exposure_hints as _hints
from . import firewall as _fw
from . import listeners as _listener_inv
from . import open_ports as _op
from .commands import CommandError
from .config import ConfigError
from .service_base import ActionResult
from .snapshot_memo import invalidates_snapshot

# Marker a self-update writes (old process) so the freshly-restarted (new-code) process reconciles
# the firewall integration — see `_fw_mark_post_update` / `firewall_post_update_reconcile`.
_FW_POSTUPDATE_MARKER = "state/firewall-postupdate.pending"


class FirewallOpsMixin:
    # ---- endpoint -> firewall scope resolution ----------------------------------------------

    def _fw_listener_endpoints(self):
        """Every manifest TCP LISTENER endpoint with firewall metadata, paired with its owning
        stack+component. A TCP listener WITHOUT metadata is surfaced as `unmapped` (fail
        closed — no allow derived) so a newly added listener can never be silently exposed."""
        mapped, unmapped = [], []
        for stk in self.stacks():     # the manifest's, no status
            for comp in stk.components:
                for ep in comp.endpoints:
                    if ep.kind != "tcp" or ep.role != "listener":
                        continue
                    (mapped if ep.firewall else unmapped).append((stk, comp, ep))
        return mapped, unmapped

    def _fw_resolve_scope(self, stk, comp, ep, band=None, inst=None):
        """Resolve one endpoint into (endpoint_id, proto, family, addr, port, allow_cidrs,
        deny). Configured port/bind params OVERRIDE the static endpoint address (the MeshCom
        bridge's --port/--bind are the reason the static address is never authoritative). Bind
        family is derived from the resolved bind address so an IPv4-only listener never opens
        IPv6. `band` selects which per-band config to read
        (None = the stack's default band) — the candidate resolves EACH band, and the gate
        resolves the actual LAUNCH band, so a per-band bind/port is never silently mis-scoped."""
        meta = ep.firewall
        # TRUTHFUL auth: the published meshcom firmware is built with an EMPTY XR password, so a
        # binary-installed stack runs the bridge OPEN — the firewall model must not treat that
        # listener as password-protected (the checkbox warning depends on this being honest).
        _auth = meta.auth
        if _auth == "password" and self.binary_covers(comp.id):
            _auth = "none"
        band = self._config_band(stk.id, band or "")
        static_host, _, static_port = str(ep.address).rpartition(":")
        port = _fw.instance_port(self._fw_param_int(stk, comp, meta.port_param, band, static_port, inst), inst)
        bind = self._fw_param_str(stk, comp, meta.bind_param, band, "" if meta.allow_param else static_host, inst)
        allow = self._fw_param_str(stk, comp, meta.allow_param, band, "", inst)
        cidrs = _split_cidrs(allow)
        # STABLE id: the STATIC manifest port never changes even when the configured port does,
        # so a ticked direct-access checkbox survives a port change.
        eid = _safe_id(_fw.instance_eid(comp.id, static_port, inst))   # an instance's own id
        if meta.deny:
            # meshtasticd 4403/9443: binds 0.0.0.0 unconditionally, no knob — drop the port on
            # EVERY non-loopback address of BOTH families, regardless of the probe address.
            return {"id": eid, "proto": "tcp", "family": "dual", "addr": "*", "port": port,
                    "allow_cidrs": [], "deny": True, "auth": _auth, "loopback": False}
        if meta.bind_param and bind:
            # A bind-address listener (kiss --kiss-host, bridge --bind): exposure from the
            # RESOLVED bind; the source allow-list (if any) narrows it. A `::` socket of these
            # listeners also accepts IPv4 (bindv6only=0), unlike nginx's ipv6only `listen [::]`.
            family, addr = ("dual", "*") if (bind or "").strip() == "::" else _classify_bind(bind)
            return {"id": eid, "proto": "tcp", "family": family, "addr": addr, "port": port,
                    "allow_cidrs": cidrs, "deny": False, "auth": _auth, "loopback": _is_loopback(bind)}
        if meta.allow_param:
            # An allow-list listener with no bind knob (meshcore) or an empty one (kiss): binds 0.0.0.0 (IPv4)
            # once the list admits a non-loopback source, /0 too (no narrowing).
            from .webserver import cidr_set_is_public
            non_lo = [c for c in cidrs if not _cidr_is_loopback(c)]
            exposed = bool(non_lo) or cidr_set_is_public(str(allow).replace(",", " ").split())
            return {"id": eid, "proto": "tcp", "family": "ipv4", "addr": "*", "port": port,
                    "allow_cidrs": non_lo, "deny": False, "auth": _auth, "loopback": not exposed}
        family, addr = _classify_bind(static_host)
        return {"id": eid, "proto": "tcp", "family": family, "addr": addr, "port": port,
                "allow_cidrs": cidrs, "deny": False, "auth": _auth, "loopback": _is_loopback(static_host)}

    def _fw_param_int(self, stk, comp, name, band, default, inst=None):
        if not name:
            return _to_int(default, 0)
        v = self._resolved_param_value(stk.id, "run", comp.id, name, band, inst)
        return _to_int(v, _to_int(default, 0))

    def _fw_param_str(self, stk, comp, name, band, default, inst=None):
        # A firewall param may be a RUN param (kiss --kiss-host/--bind) OR a config-FILE param
        # (meshcore wifi.allow lives in the component's TOML) — resolve run first, then file, so
        # a file-param allow-list is never silently missed.
        if not name:
            return default
        for kind in ("run", "file"):
            v = self._resolved_param_value(stk.id, kind, comp.id, name, band, inst)
            if v not in (None, ""):
                return v
        return default

    # ---- candidate assembly -----------------------------------------------------------------

    def firewall_candidate(self, fwcfg=None) -> dict:
        """Build the current firewall-relevant candidate from saved config. Deny-default
        endpoints are always present (so their checkbox + warning render); non-loopback
        listeners get a selectable direct-access row; console + proxy ingress become
        proxy_ingress scopes following their configured bind + allowed CIDRs. `fwcfg` overrides
        the firewall section (a PROSPECTIVE FirewallConfig) so `firewall_configure` can build and
        validate the candidate BEFORE persisting anything. A ConfigError while the settings cannot be read."""
        cfg = self.config().strict()
        if fwcfg is None:
            fwcfg = cfg.firewall
        mode = fwcfg.mode
        selected = set(fwcfg.allow_endpoints or ())
        mapped, _unmapped = self._fw_listener_endpoints()

        endpoints = []
        for stk, comp, ep in mapped:                  # rows per instance and band: _fw.endpoint_rows
            bands = self.stack_bands(stk.id) or ("",)
            endpoints += _fw.endpoint_rows(stk, bands, lambda b, i, s=stk, c=comp, e=ep:
                                           self._fw_resolve_scope(s, c, e, band=b, inst=i), selected, self._paths)

        proxy = self._fw_proxy_ingress(cfg,
                                       ap_managed=bool(fwcfg.ap_enabled))
        ap = {"enabled": bool(fwcfg.ap_enabled),
              "interface": fwcfg.ap_interface or "",
              "cidr": fwcfg.ap_cidr or ""}
        extra = _op.to_extra_allow(_op.rows_of(fwcfg, self._system.etc_root))
        cand = {"schema": _fw.CANDIDATE_SCHEMA, "mode": mode, "endpoints": endpoints,
                "proxy_ingress": proxy, "ap": ap, "extra_allow": extra}
        return cand if fwcfg.enabled else {**cand, "off": True}

    def _fw_proxy_ingress(self, cfg, ap_managed: bool = False, preopen: bool = True):
        """External nginx ingress the firewall must ALLOW: the console when remote-exposed,
        and each enabled+remote stack proxy — each following its configured bind (0.0.0.0
        when remote) and allowed CIDRs. Loopback-only backends are NEVER opened here.

        PRE-OPENED page rows (`preopen`, the candidate's): while the console is remote, every
        other page gets one row at its allocated port (`_page_ports`) with the console's networks,
        so exposing a page to them after its radio's apply needs no further apply. The gates pass
        `preopen=False`: they ask what nginx binds, never what is merely opened.

        AP-MANAGED (Lite) boxes emit these UNSCOPED (empty allow_cidrs -> one unrestricted
        accept per port): the box roams between its own AP subnet and joined WLANs, and a
        subnet-scoped nft rule would lock the operator out of the console on every newly joined
        network — the privileged re-apply is a step field users cannot take (operator ruling). Reachability stays gated by the nginx CIDR allowlist + mTLS, both
        of which lhpc manages unprivileged — the same trust level as the already-unscoped
        SSH port, and stronger auth. It also makes the nft intent independent of the nginx
        allowlist, so joining a network never trips the firewall gate. Non-AP boxes
        (desktop/custom) keep full CIDR scoping."""
        out = []
        ws = cfg.webserver
        if ws.remote_exposed:
            # The console listens on its CONFIGURED bind — a concrete address (192.168.178.5)
            # must scope to THAT address, never every local address of the family.
            fam, addr = _classify_bind(ws.bind)
            out.append({"proto": "tcp", "family": fam, "addr": addr, "port": int(ws.port),
                        "allow_cidrs": [] if ap_managed
                        else _norm_cidrs(ws.allowed_cidrs, fam)})
        exposed = set()
        for swc in (cfg.stackweb or {}).values():
            if swc.enabled and swc.remote:
                # A remote stack proxy is rendered by nginx as `listen 0.0.0.0:<port>` (IPv4
                # wildcard) — independent of the console bind. Match that exactly.
                exposed.add(int(swc.port))
                out.append({"proto": "tcp", "family": "ipv4", "addr": "*", "port": int(swc.port),
                            "allow_cidrs": [] if ap_managed
                            else _norm_cidrs(swc.allowed_cidrs, "ipv4")})
        nets = _norm_cidrs(ws.allowed_cidrs, "ipv4")
        if preopen and ws.remote_exposed and (ap_managed or nets):
            # Fail closed: off an AP box, a console without IPv4 networks (no allowlist, /0, IPv6 only) pre-opens
            # nothing, so an empty list never reads "any"; nor is the console's or a listener's port pre-opened, even
            # where a hand-edited page port took one.
            from . import listeners
            if self._owners_unknown():
                return out                     # the listeners are unknown: no page is pre-opened (the view says why)
            reserved = {int(ws.port), *listeners.stack_listeners(self), *self._fw_page_port_conflicts()}
            out += [{"proto": "tcp", "family": "ipv4", "addr": "*", "port": port,
                     "allow_cidrs": [] if ap_managed else nets}
                    for port in self._page_ports().values() if port not in exposed and port not in reserved]
        return out

    def _fw_page_port_conflicts(self) -> dict:
        """{port: "port conflict: <why>"} for every saved page port that is not its page's alone: the
        console's, a stack listener's, or one two pages share (a hand edit; the saves refuse each). Such a
        port is never pre-opened (`_fw_proxy_ingress`); the Firewall panel and `lhpc firewall` show the line."""
        from . import listeners
        cfg = self.config()
        owners, pages = ({} if self._owners_unknown() else listeners.stack_listeners(self)), {}
        for sid, swc in (cfg.stackweb or {}).items():
            if getattr(swc, "port", 0):
                pages.setdefault(int(swc.port), []).append(sid)
        out = {}
        for port, sids in sorted(pages.items()):
            why = (["it is the console's port"] if port == int(cfg.webserver.port) else []) + \
                  ([f"{', '.join(owners[port])} listens on it"] if port in owners else []) + \
                  (["the pages share it"] if len(sids) > 1 else [])
            if why:
                out[port] = (f"port conflict: page port {port} of {', '.join(sorted(sids))}: {'; '.join(why)} — not pre-opened "
                             "in the firewall (existing rules may still allow it); save the page on another port")
        return out

    # ---- status: three honest dimensions ---------------------------------------------------

    def firewall_status(self) -> dict:
        """GET-safe. Config dimension = saved intent vs the receipt's intent_hash. Boot +
        Live dimensions come from the root-written receipt (bounded, verified no-follow
        read). Green requires a fresh, current-boot, matching, VALID receipt — never
        declared+persistent alone. Foreign tables present => the reachability caveat."""
        try:
            candidate = self.firewall_candidate()
            intent, error = _fw.intent_hash(candidate), ""
        except Exception as exc:
            candidate, intent, error = None, "", str(exc) or type(exc).__name__
        receipt = self._fw_read_receipt()
        installed = self._fw_integration_present()
        mode = (candidate or {}).get("mode", "secure-default")

        st = {"installed": installed, "mode": mode,
              "config_ok": False, "boot_ok": False, "live_ok": False,
              "transitional": False, "helper_stale": False, "foreign": [], "reason": "", "operation_pending": False,
              "line": "",
              "level": "warn", "candidate": candidate, "intent_hash": intent, "settings_error": error}

        if not installed:
            # Every required artifact and the journal: an operation at work or interrupted (the status cannot tell which).
            ex = self._system.fs.exists
            pending = ex(_fw.JOURNAL_DEST) and all(ex(p) for p in self._fw_required_artifacts())
            st.update(reason="setup-required", operation_pending=pending, level="warn",
                      line=("Firewall: Operation incomplete — check again in a minute" if pending
                            else "Firewall: Verification unavailable — setup required"))
            return st
        if receipt is None:
            st.update(reason="no-receipt",
                      line="Firewall: Verification unavailable — setup required")
            return st

        st["foreign"] = receipt.get("foreign_tables") or []
        st["transitional"] = bool(receipt.get("transitional"))
        fresh = self._fw_receipt_fresh(receipt)
        # The INSTALLED helper stamps its own source revision into the receipt; one that does
        # not count (`rev_ok`) means an lhpc update replaced the helper but the operator has not
        # re-applied — the old helper's "verified" must NOT read as green (setup/update required).
        rev_ok = _fw.rev_ok(receipt.get("integration_rev"))
        st["config_ok"] = bool(intent) and receipt.get("intent_hash") == intent
        st["boot_ok"] = installed and self._fw_units_enabled()
        # The live rules themselves are verified when a fresh receipt reports 'verified' for the
        # current intent — INDEPENDENT of the helper revision. `live_ok` additionally requires a
        # revision that counts; when only the revision is stale we report 'update required' (the rules
        # are fine, the installed helper is a different build) rather than a false rule-mismatch.
        rules_verified = (fresh and receipt.get("verdict") == "verified"
                          and receipt.get("intent_hash") == intent)
        st["live_ok"] = rules_verified and rev_ok
        # A fresh verified receipt from another helper build, whatever the saved intent: the
        # re-apply notice keys on this, not on the pill's reason (`firewall_reapply_notice`).
        st["helper_stale"] = fresh and receipt.get("verdict") == "verified" and not rev_ok

        if st["config_ok"] and st["boot_ok"] and st["live_ok"] and candidate.get("off"):
            st.update(level="warn", reason="off", line="Firewall: Off — LHPC blocks nothing")
        elif st["live_ok"] and st["transitional"]:
            st.update(level="warn", reason="transition",
                      line=f"Firewall: Transition cleanup pending · {_mode_label(mode)}")
        elif st["config_ok"] and st["boot_ok"] and st["live_ok"]:
            extra = " · unwanted stack ports blocked" if mode == "compatibility" else ""
            unauth = _fw_allowed_unauth_ports(candidate)
            opened, anywhere = _op.status_part(self.config(), mode, self._system.etc_root)
            extra += opened
            if unauth:
                # The firewall IS applied and verified (Config/Boot/Live all true) — but the operator
                # allowed direct access to one or more UNAUTHENTICATED ports, so the policy opens an
                # unauthenticated service to the network. A plain green "Secure default" would
                # misrepresent that deliberately-opened hole, so name it and drop the pill to warn.
                st.update(level="warn", reason="active-unauth-allow",
                          line=f"Firewall: Active — {_mode_label(mode)}{extra} · allows "
                               f"unauthenticated {', '.join(unauth)} · Config ✓ · Boot ✓ · Live ✓")
            else:
                st.update(level="warn" if anywhere else "ok", reason="active",
                          line=f"Firewall: Active — {_mode_label(mode)}{extra} · "
                               f"Config ✓ · Boot ✓ · Live ✓")
        elif not st["config_ok"]:
            st.update(level="warn", reason="changes-pending",
                      line="Firewall: Changes pending · Config ✗ · "
                           f"Boot {'✓' if st['boot_ok'] else '✗'} · Live ?")
            if candidate and not candidate.get("off") and (self._fw_applied_candidate() or {}).get("off"):
                st["line"] = "Firewall: Still off — LHPC blocks nothing; switching on is not applied yet"
        elif st["config_ok"] and st["boot_ok"] and rules_verified and not rev_ok:
            # Rules match the current intent, but the INSTALLED helper is a different revision (a
            # stale helper after an lhpc update) — re-apply, don't chase a phantom rule mismatch.
            st.update(level="warn", reason="update-required",
                      line="Firewall: Update required — re-apply the firewall after the update "
                           "· Config ✓ · Boot ✓ · Live ?")
        else:
            st.update(level="bad", reason="unverified",
                      line="Firewall: Live rules missing or mismatched — "
                           "LHPC protection unverified · Live ✗")
        return st

    # ---- receipt read (hardened) ------------------------------------------------------------

    def _fw_read_receipt(self, path=None):
        """The receipt (`_read_root_json`) with its exact shape and protocol, or None (never
        green). A receipt the lhpc user could have forged must not be trusted."""
        path = _fw.RECEIPT_PATH if path is None else path   # late-bound: tests repoint RECEIPT_PATH
        r = _read_root_json(path, 64 * 1024)
        if r is None or r.get("protocol") != _fw.PROTOCOL_VERSION:
            return None
        # EXACT-SHAPE fail-closed: the receipt must carry EXACTLY the expected fields, each with
        # the right type — a receipt missing a mandatory field OR carrying an unknown one is
        # rejected structurally (never trusted for a green verdict).
        req = {"protocol": int, "integration_rev": str, "verdict": str, "detail": str,
               "intent_hash": str, "model_hash": str, "boot_id": str, "boottime": (int, float),
               "walltime": (int, float), "transitional": bool, "foreign_tables": list}
        if set(r) != set(req):
            return None
        for key, typ in req.items():
            v = r[key]
            if typ is int and isinstance(v, bool):        # bool is not int here
                return None
            if not isinstance(v, typ):
                return None
        return r

    def _fw_applied_candidate(self):
        """The applied evidence E of the gates (`_fw_gate_decision`): the candidate of the root-written
        snapshot the live firewall was applied with and is verified against this boot, or None.
        Trusted only when the snapshot reads like the receipt (`_read_root_json`), its intent and
        model hashes recompute to its own and the receipt's, the protocol matches, the helper
        revision counts and is the receipt's, and the receipt — fresh, verified, read again after the snapshot — is
        unchanged. A transitional snapshot counts; its rows come from its candidate only, never
        from the model's preserved old rules."""
        receipt = self._fw_read_receipt()
        if not (receipt and self._fw_receipt_fresh(receipt) and receipt["verdict"] == "verified"
                and _fw.rev_ok(receipt["integration_rev"])):
            return None
        snap = _read_root_json(_fw.SNAPSHOT_DEST, _fw.MAX_SNAPSHOT_BYTES)
        try:
            cand = snap["candidate"]
            ok = (snap["protocol"] == _fw.PROTOCOL_VERSION
                  and snap["integration_rev"] == receipt["integration_rev"]
                  and _fw.intent_hash(cand) == snap["intent_hash"] == receipt["intent_hash"]
                  and _fw.model_hash(snap["model"]) == snap["model_hash"] == receipt["model_hash"])
        except (TypeError, KeyError, ValueError):   # no snapshot, a key missing, an invalid candidate
            return None
        return cand if ok and self._fw_read_receipt() == receipt else None

    def _fw_transition(self):
        return _read_root_json(_fw.TRANSITION_DEST, _fw.MAX_SNAPSHOT_BYTES)

    # ---- the changes LHPC applies itself (firewall_auto.py) --------------------------------

    def firewall_auto_ready(self) -> bool:
        return firewall_auto.ready(self)

    def firewall_auto_refusal(self, st=None) -> str:
        return firewall_auto.refusal(self, st)

    @invalidates_snapshot
    def firewall_auto_pass(self, background=False) -> str:
        return firewall_auto.run_pass(self, background)

    def _fw_start_would_apply(self, st, listeners) -> bool:
        """For the dry run of a start: the start itself would ask for the saved settings, the helper has not refused
        them, and they cover what the start binds."""
        cand = st.get("candidate")
        return (cand is not None and not st.get("config_ok") and self.firewall_auto_ready()
                and not self.firewall_auto_refusal(st)
                and (cand.get("off") or all(_fw_has_row(sc, cand, cand) for sc in listeners)))

    def firewall_log_tail(self, lines=300):
        """(path, tail_lines) of the firewall check log — the GET-safe diagnostic the root
        helper appends to /run/lhpc-firewall/firewall.log (bounded no-follow read; the root
        units otherwise log only to root journald). ('', []) when absent."""
        path = _fw.RECEIPT_PATH.rsplit("/", 1)[0] + "/firewall.log"
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return "", []
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 256 * 1024:
                return path, []
            data = os.read(fd, 256 * 1024).decode("utf-8", "replace")
        except OSError:
            return path, []
        finally:
            os.close(fd)
        return path, data.splitlines()[-lines:]

    def firewall_has_log(self) -> bool:
        return os.path.exists(_fw.RECEIPT_PATH.rsplit("/", 1)[0] + "/firewall.log")

    def _fw_receipt_fresh(self, receipt) -> bool:
        """Fresh iff same boot AND CLOCK_BOOTTIME age within the window. Boot-relative time
        is suspend-inclusive and NTP-immune, so neither a clock jump nor a resume can fake
        freshness."""
        import time as _t
        if receipt.get("boot_id") != self._fw_boot_id():
            return False
        try:
            age = _t.clock_gettime(_t.CLOCK_BOOTTIME) - float(receipt.get("boottime"))
        except (TypeError, ValueError):
            return False
        return 0 <= age <= _fw.FRESH_WINDOW_S

    def _fw_boot_id(self):
        try:
            with open("/proc/sys/kernel/random/boot_id") as f:
                return f.read().strip()
        except OSError:
            return ""

    # ---- integration presence (root artifacts) ----------------------------------------------

    def _fw_unit_paths(self):
        return (f"/etc/systemd/system/{_fw.LOADER_UNIT}",
                f"/etc/systemd/system/{_fw.CHECKER_UNIT}",
                f"/etc/systemd/system/{_fw.CHECKER_TIMER}")

    def _fw_required_artifacts(self):
        """The artifacts that MUST all be present for a healthy 'present' integration: the root
        helper, the accepted candidate, the ownership metadata, the accepted snapshot, and the
        three systemd units it needs. The transition record is OPTIONAL (present only mid-migration); the
        journal is normally ABSENT (its presence means an interrupted op — see below)."""
        return (_fw.HELPER_DEST, _fw.CANDIDATE_DEST, _fw.META_DEST, _fw.SNAPSHOT_DEST,
                *self._fw_unit_paths())

    def _fw_integration_state(self) -> str:
        """'absent' (nothing installed), 'present' (every required artifact present AND no
        interrupted-op journal), or 'partial' (some required artifact missing, OR a journal is
        present meaning recovery is pending / the state is unsafe). The gate and uninstall both
        fail closed on 'partial' so a half-installed or mid-recovery integration is never
        mistaken for absent (which would ungate nginx) or for a healthy install."""
        # Existence is read through the injected filesystem seam (the real backend IS
        # os.path.exists — backends.py) so a test can drive the classification with a
        # FakeSystem(paths=...) instead of monkeypatching the global os.path.exists.
        ex = self._system.fs.exists
        req_present = [ex(p) for p in self._fw_required_artifacts()]
        journal_present = ex(_fw.JOURNAL_DEST)
        any_artifact = any(req_present) or journal_present or ex(_fw.TRANSITION_DEST)
        if not any_artifact:
            return "absent"
        if all(req_present) and not journal_present:
            return "present"
        return "partial"

    def _fw_integration_present(self) -> bool:
        return self._fw_integration_state() == "present"

    def _fw_units_enabled(self) -> bool:
        """Whether the loader + check timer are enabled at boot — read GET-SAFE from the
        systemd WantedBy symlinks (a bounded filesystem check), NEVER a `systemctl` subprocess
        (the frozen GET discipline forbids blocking subprocesses on status reads). An enabled
        WantedBy unit has a symlink under the target's `.wants` directory."""
        wants = ("/etc/systemd/system/multi-user.target.wants/" + _fw.LOADER_UNIT,
                 "/etc/systemd/system/timers.target.wants/" + _fw.CHECKER_TIMER)
        # filesystem seam (real backend is os.path.exists); still NOT a `systemctl` subprocess.
        return all(self._system.fs.exists(w) for w in wants)

    # ---- consolidated security pill (dashboard summary) -------------------------------------

    # ---- presentation: does the VERIFIED firewall contain a LIVE listener? --------------------

    @staticmethod
    def listener_scopes(port, listeners) -> list:
        """Full scopes of the LIVE sockets on `port`, from /proc evidence. `[]` = nothing
        listening. The live socket — not saved config — is what decides reachability: a
        Start-without-saving, an out-of-band edit or plain drift can all leave the running
        process on a different address than the stored parameter says."""
        out = []
        for lsn in listeners or []:
            if getattr(lsn, "port", None) != port:
                continue
            ip = getattr(lsn, "ip", "")
            out.append({"proto": "tcp", "family": getattr(lsn, "family", ""),
                        "addr": "*" if ip in ("0.0.0.0", "::", "") else ip, "port": port})
        return out

    @staticmethod
    def scope_is_loopback(scope) -> bool:
        """Loopback ONLY for a concrete loopback address. A wildcard (`0.0.0.0`/`::`) is never
        loopback — and `::` in particular accepts IPv4 too under the default bindv6only=0."""
        import ipaddress as _ip
        addr = (scope or {}).get("addr", "")
        if addr in ("*", ""):
            return False
        try:
            return _ip.ip_address(addr).is_loopback
        except ValueError:
            return False                    # unparseable => never claim it is safe

    @staticmethod
    def _cidrs_restrict(cidrs) -> bool:
        """True when the allow-list genuinely narrows the source. Empty = no restriction, and a
        default route (prefixlen 0) is the whole internet."""
        from .webserver import cidr_set_is_public
        if not cidrs:
            return False
        for c in cidrs:                     # one unreadable entry => claim nothing
            try:
                _ip_check = str(c).strip()
                import ipaddress as _ip
                _ip.ip_network(_ip_check, strict=False)
            except (ValueError, TypeError):
                return False
        # SET coverage, not per-entry: `0.0.0.0/1 + 128.0.0.0/1` is the whole internet.
        return not cidr_set_is_public(cidrs)

    def firewall_containment(self, scopes, status=None) -> str:
        """`denied` | `restricted` | `open` | `unknown` for a set of live listener scopes.

        `unknown` means "prove nothing" — the caller keeps its conservative colour. It is the
        answer whenever the firewall is absent or unverified, or when no candidate rule fully covers
        the listener. A TRANSITIONAL ruleset still proves an early DROP (it precedes every transition
        rule), never a restriction or an open port (older transition_allow scopes may widen those).

        Coverage uses `scope_covers` (directional), never `_scopes_overlap` — overlap would let
        an IPv4-only rule vouch for a dual listener.

        MODE MATTERS. secure-default ends in DROP, so a CIDR allow really is a restriction. In
        compatibility the chain policy is ACCEPT and those CIDR allows are not installed as
        restrictions at all; only the explicit early DROP for an unselected endpoint contains
        anything there."""
        from .firewall import _scopes_overlap, firewall_verified, scope_covers
        if status is not None:
            st = status
        else:
            try:
                st = self.firewall_status()
            except Exception:
                return "unknown"            # never fail a render over a firewall read
        if not firewall_verified(st):
            return "unknown"
        cand = st.get("candidate") or {}
        if not scopes:
            return "unknown"
        compat = cand.get("mode") == "compatibility"
        endpoints = cand.get("endpoints") or []
        ingress = cand.get("proxy_ingress") or []
        extra = cand.get("extra_allow") or []

        verdicts = []
        for sc in scopes:
            hit = None
            for ep in endpoints:
                if not scope_covers(ep, sc):
                    continue
                if not ep.get("selected"):
                    # `selected=False` is NOT universally an early DROP. Only a deny_default
                    # endpoint is dropped ahead of the accepts; in secure-default an ORDINARY
                    # unselected endpoint just falls through to the chain policy, where a legal
                    # extra_allow may ACCEPT it first. Compatibility installs the explicit drop
                    # for any unselected endpoint. Claim `denied` only where it is provable.
                    hit = "denied" if (compat or ep.get("deny_default")) else "unknown"
                    break
                hit = "restricted" if (not compat and self._cidrs_restrict(ep.get("allow_cidrs"))) \
                    else "open"
            if hit is None:
                for ing in ingress:
                    if not scope_covers(ing, sc):
                        continue
                    hit = "restricted" if (not compat
                                           and self._cidrs_restrict(ing.get("allow_cidrs"))) \
                        else "open"
                    break
            if hit is None:
                return "unknown"            # nothing covers this live socket
            # extra_allow may overlap an ordinary endpoint and widen it; validation only stops it
            # bypassing a deny-default. A full early DROP still wins, but a claimed RESTRICTION
            # cannot survive an overlapping wider allow — refuse to compute the union here.
            if hit == "restricted" and any(_scopes_overlap(x, sc) for x in extra):
                hit = "unknown"
            verdicts.append(hit)
        if st.get("transitional") and not all(v == "denied" for v in verdicts):
            return "unknown"
        if "unknown" in verdicts:
            return "unknown"
        if all(v == "denied" for v in verdicts):
            return "denied"
        if "open" in verdicts:
            return "open"
        return "restricted"

    def security_pill(self, webservers=None, unread: bool = False) -> dict:
        """The word of the collapsed Webserver box, the WORST of the rows' ALREADY-FINAL levels, and `hints`: a line
        for each page or port that is not fine (`exposure_hints.lines`).

        It only aggregates. Every row's colour — including any firewall improvement — is decided
        once, where the row is built (`_dashboard_port_row` / `posture`), against the LIVE listener
        and the verified firewall. This function must not re-read or re-interpret firewall state:
        a second interpretation here would miss the transitional guard, disagree with
        compatibility-mode semantics, and give the dashboard two sources of security truth.

        GREEN: nothing unauthenticated is reachable beyond what the verified firewall provably
        contains. YELLOW: something no-auth is reachable but restricted, another program's port is
        reachable, or something could not be read (`unread`, a row that says so, no rows at all: the
        console always has one). RED: unauthenticated exposure whose containment is absent or unproven."""
        rows = webservers if webservers is not None else self.dashboard_webservers()
        found = [(level, kind, reason, w) for w in rows
                 for level, reason, kind in [_hints.row_reason(w)] if level != "ok"]
        if unread or not rows or any(w.get("unread") for w in rows):
            found.append(("warn", "unread", "unread", {}))
        worst = max((f[0] for f in found), key=_hints.RANK.__getitem__, default="ok")
        # Use the reason the ROW resolved. A port row is also yellow for a LAN-shaped allow-list or a live
        # wildcard with no verdict: asserting a restriction for those is the very over-claim this exists to prevent.
        label, title = _listener_inv.summary_words(worst, {reason for level, _k, reason, _w in found if level == "warn"})
        return {"level": worst, "label": label, "title": title,
                "hints": _hints.lines([(level, kind, w) for level, kind, _r, w in found])}

    # ---- exposure gating -------------------------------------------------------------------

    def _fw_gate_decision(self, listeners=(), ingress=(), st=None) -> str:
        """THE decision of every gated operation (stack start/restart, webserver apply and its
        deferred completion, the network watchdog, the nginx boot gate), behind their own absent /
        partial / nothing-remote / console-removal branches. `listeners` are the operation's
        non-loopback launch scopes (`_fw_prospective_stack_scopes`), `ingress` the nginx scopes it
        binds (`_fw_proxy_ingress`). Returns "" (allowed), "pending" (a saved change needs the apply)
        or "uncovered" (a listener the applied firewall has no row for).

        Without applied evidence (`_fw_applied_candidate`) the rule is the receipt's: the saved
        intent applied and live-verified, then every listener modeled exactly. With it, the operation
        passes when the saved candidate is valid, its mode and extra_allow are the applied ones, and
        every scope it binds has a row in the applied candidate with the same key (listener: id,
        proto, family, address, port and band; nginx: proto, family, address, port). Source CIDRs
        and the direct-access tick follow the applied firewall until the next apply (the maintainer's rule)."""
        applied = self._fw_applied_candidate()
        if st is None or applied is None:              # the fallback reads the receipt after the evidence:
            st = self.firewall_status()                # an error receipt that voided it never reads green
        if applied is None:
            if not (st.get("config_ok") and st.get("live_ok")):
                return "pending"
            modeled = st.get("candidate") or self.firewall_candidate()
            return "" if all(self._fw_scope_modeled(sc, modeled) for sc in listeners) else "uncovered"
        saved = st.get("candidate")                   # None: the saved candidate is invalid
        if saved and saved.get("off") and applied.get("off"):
            return ""                                 # switched off and applied: nothing is blocked
        if not saved or saved["mode"] != applied["mode"] or saved.get("off") != applied.get("off") or \
                _canon_rows(saved["extra_allow"]) != _canon_rows(applied["extra_allow"]):
            return "pending"
        if not all(_fw_has_row(sc, applied, saved) for sc in listeners):
            return "uncovered"
        rows = {_ingress_key(e) for e in applied["proxy_ingress"]}
        return "" if all(_ingress_key(sc) in rows for sc in ingress) else "pending"

    def _fw_nginx_decision(self, st=None) -> str:
        """`_fw_gate_decision` for what nginx binds with the saved config (console + exposed pages)."""
        return self._fw_gate_decision(ingress=self._fw_proxy_ingress(self.config(), preopen=False),
                                      st=st)

    def firewall_gate_activation(self, prospective_ports, action_hint="Apply the webserver again"):
        """The receipt gate for any operation that CREATES, WIDENS or MOVES a non-loopback
        listener. `prospective_ports` = the COMPLETE set of TCP ports the pending activation
        will bind non-loopback (console + every enabled remote proxy — never just the edited
        one). `action_hint` closes the refusal message with the operation to retry after the
        firewall is applied. Returns (allowed: bool, message: str, next_commands: list).

        - Integration ABSENT  -> allowed (no firewall installed: this gate does not apply).
        - Integration PARTIAL -> fail closed for a REMOTE listener (a broken/half-installed
          firewall cannot be trusted to protect one); a loopback-only activation still proceeds,
          since it activates nothing that needs protecting.
        - No prospective non-loopback listener at all -> allowed (exposure-reducing / local).
        - A remote listener would activate -> allowed when the firewall is live-verified for the
          CURRENT saved intent (config_ok + live_ok), or when the applied firewall already has a
          row for every scope nginx binds (`_fw_gate_decision`: a source-CIDR change takes effect
          with the next apply). Otherwise refuse.
        - EXCEPTION: removing the console's remote ingress, proven against the receipt by
          `_narrowing_is_console_removal_only()` — closing the console must not be blocked because
          some other stack's proxy keeps the prospective set non-empty. When allowed this way the
          message may still carry a WARNING (allowed=True with a non-empty message).

        After a failed `firewall_render()` no result names `firewall-apply.sh`, only the step that writes it.
        """
        if prospective_ports:
            self.firewall_auto_pass()          # first: an automatic apply at work reads as "partial"
        state = self._fw_integration_state()
        if state == "absent":
            return True, "", []
        if state == "partial":
            rendered = self.firewall_render()
            if not prospective_ports:
                # A half-installed integration cannot protect a REMOTE listener — but nothing
                # remote is activating here. Refusing a loopback-only config would strand an operator
                # who is REDUCING exposure (not even the console could be closed until the
                # firewall is repaired).
                return (True, "", []) if rendered.ok else (True, self._render_warning(rendered),
                                                           ["lhpc firewall --script"])
            return (False,
                    "Firewall integration is partially installed — refusing to activate a "
                    "remote listener until it is repaired."
                    + ("" if rendered.ok else f" Also: {rendered.summary}."),
                    self._fw_apply_commands(rendered))
        st = self.firewall_status()
        # When the saved intent is verified live and the nginx decision needs no further action, no apply
        # command is named. Otherwise regenerate the script before returning an apply command, including
        # when the last remote listener is being closed. The decision itself is `_fw_nginx_decision`'s.
        if st.get("config_ok") and st.get("live_ok") and not self._fw_nginx_decision(st):
            return True, "", []
        rendered = self.firewall_render()
        if not prospective_ports:
            # Nothing remote left to protect: a local-only activation is always allowed. The intent
            # still changed, hence the render above.
            return (True, "", []) if rendered.ok else (True, self._render_warning(rendered),
                                                       ["lhpc firewall --script"])
        # A change that OPENS nothing new must never be blocked. The gate exists to stop a port
        # binding ahead of a verified firewall — not to stop one being CLOSED (narrowing the
        # console must pass even while another stack's proxy keeps the prospective set non-empty).
        if self._narrowing_is_console_removal_only():
            if rendered.ok:
                return True, "", []
            # An exposure REDUCTION is never blocked — but say that firewall reconciliation could
            # not be written, or the operator is left with a stale script and no hint why.
            return True, self._render_warning(rendered), ["lhpc firewall --script"]
        if not self._fw_nginx_decision(st):           # the applied firewall already covers it
            return (True, "", []) if rendered.ok else (
                True, f"the firewall scripts could not be regenerated ({rendered.summary}) — "
                "re-render them before applying the firewall.", ["lhpc firewall --script"])
        return (False,
                "Firewall changes pending — the remote listener was NOT activated. Apply the "
                f"firewall first, then {action_hint}." + firewall_auto.refusal_note(self, st)
                + ("" if rendered.ok else f" The apply script could NOT be regenerated "
                                          f"({rendered.summary}) — do not run the stale one."),
                self._fw_apply_commands(rendered))

    @staticmethod
    def _render_warning(rendered) -> str:
        """The one wording for "the exposure change went through, the firewall scripts did not"."""
        return (f"exposure reduced, but the firewall scripts could not be regenerated "
                f"({rendered.summary}) — re-render them before applying the firewall.")

    def _fw_apply_commands(self, rendered) -> list:
        """The operator commands for a refused activation. `rendered`: this operation's own write of the
        scripts, None when it wrote none. After a failed write only the regeneration step is named."""
        if rendered is not None and not rendered.ok:
            return ["lhpc firewall --script"]
        return self._fw_apply_lines()

    def _fw_apply_lines(self) -> list:
        """The operator's apply sequence: the root script, the live check, then the Webserver
        Apply that activates the listeners the firewall was gating (a gate-deferred Apply also
        completes on its own; running it again is harmless). The script on disk may be old or missing when the
        command is run, so the first command writes it from the saved settings and runs it only then."""
        return [f"lhpc firewall --script > /dev/null && sudo bash {self._fw_script_paths()['firewall-apply.sh']}",
                "sudo systemctl start lhpc-firewall-check.service", "lhpc webserver apply"]

    def firewall_reapply_notice(self, st=None):
        """The one "re-apply the firewall before you reboot" notice, or None. It applies exactly
        when a fresh verified receipt carries a helper revision that does not count (`helper_stale`), whatever the
        saved intent: an LHPC update replaced the packaged helper and the installed one is still the
        old build, so Live is not green and the next boot's gate starts nginx loopback-only. Read by
        `lhpc doctor`, `lhpc firewall`, the dashboard and the boot gate. `st` reuses a status the
        caller already read. GET-safe: no writes."""
        if st is None:
            st = self.firewall_status()
        if not st.get("helper_stale"):
            return None
        remote = self._fw_remote_web_exposed()
        why = "the firewall helper changed in an LHPC update and has not been re-applied"
        text = (f"{why[0].upper()}{why[1:]} — re-apply the firewall before you reboot"
                + ("; until then a reboot starts the console LOOPBACK-ONLY (remote access off)."
                   if remote else "."))
        return {"why": why, "text": text, "remote": remote, "commands": self._fw_apply_lines()}

    def _narrowing_is_console_removal_only(self) -> bool:
        """True only when the ONE firewall-relevant change is REMOVING the console's remote
        ingress, proven against the root-owned receipt.

        It needs boot-bound evidence of what the firewall actually applies: only the receipt has
        that. `state/webserver.json` holds an intent (no boot binding, nothing activated), and
        bare port numbers ignore address, family and CIDRs, so stale evidence could let a new
        listener through. And it verifies the DELTA, not the state: only a removal may pass.

        So it rebuilds the candidate the firewall was last applied for — the current candidate
        plus the removed console ingress — and requires the receipt's own `intent_hash` to match it.
        Any other simultaneous change (proxy port/CIDR, added/removed proxy, mode, endpoint
        selection, SSH/AP/extra rules, a console port or CIDR change) alters that hash and refuses,
        with no extra comparison code and no new durable state."""
        from . import webserver as _ws
        ws = self.config().webserver
        if ws.remote_exposed:
            return False                       # console still remote -> not a removal
        receipt = self._fw_read_receipt()
        if receipt is None or not self._fw_receipt_fresh(receipt):
            return False                       # no receipt, wrong boot, or too old
        if receipt.get("verdict") != "verified":
            return False
        if not _fw.rev_ok(receipt.get("integration_rev")):
            return False
        # `transitional` is deliberately NOT disqualifying: firewall_status() treats a transitional
        # receipt as live-verified (with a warning), so demanding otherwise would block an exposure
        # REDUCTION — the failure this exception exists to remove.
        #
        # The desired bind is already loopback, so the previous one comes from the live listener:
        # the console may have been bound to a CONCRETE address, and the candidate scopes the rule
        # to exactly that address.
        live = _ws.listener_addresses(self._system, int(ws.port))
        if len(live) != 1:
            return False                       # absent or ambiguous -> refuse rather than guess
        # The same config with the console still remote on that address: its ingress, and the page
        # rows pre-opened beside it (`_fw_proxy_ingress`). /proc reports a wildcard as 0.0.0.0.
        import dataclasses
        cfg = self.config()
        was = dataclasses.replace(cfg, webserver=dataclasses.replace(ws, remote_exposed=True,
                                                                     bind=live[0]))
        try:
            cand = self.firewall_candidate()
            previous = {**cand, "proxy_ingress": self._fw_proxy_ingress(
                was, ap_managed=bool((cand.get("ap") or {}).get("enabled")))}
        except Exception:
            return False
        # `canonical_intent` sorts proxy_ingress and each CIDR list, so insertion order is
        # irrelevant. `intent_hash` RAISES on a malformed candidate — fail closed.
        try:
            want = _fw.intent_hash(previous)
        except (ValueError, TypeError, KeyError):
            return False
        return bool(want) and receipt.get("intent_hash") == want

    def firewall_boot_gate(self):
        """nginx ExecStartPre boot gate. Runs as the lhpc user before nginx binds. If firewall
        integration is installed, the desired config would expose a non-loopback listener, and
        the current-boot firewall receipt is NOT valid+matching (bounded wait for the loader to
        finish first), regenerate the ACTIVE nginx config LOOPBACK-ONLY so nginx never binds a
        remote port ahead of a verified firewall. The DESIRED intent lives in local.toml and is
        untouched. This gate does not write the applied record (state/webserver.json), so the remote
        config is never falsely marked applied. Settings that an earlier Apply had get a deferred
        Apply here (`_ws_reopens`). Returns an ActionResult whose `ok` the CLI
        maps to the exit code: True → nginx may start (verified, or safely loopback-only); False
        → FAIL CLOSED (the fallback could not be established, or the settings for it cannot be read, so nginx must NOT
        start rather than bind the promoted remote config)."""
        import time as _t

        from . import webserver as _ws
        from .config import WebserverConfig
        state = self._fw_integration_state()
        if state == "absent":
            return ActionResult(True, "firewall integration absent — no boot gate")
        cfg = self.config()
        if not (_ws.serves_beyond_box(self._paths) if cfg.unreadable else self._prospective_nginx_ports(cfg)):
            return ActionResult(True, "no remote listener desired — nothing to gate")
        # PARTIAL / unsafe (a required artifact missing, or an interrupted-op journal present):
        # the firewall cannot be trusted to protect a remote listener this boot, and a bounded
        # wait can never turn a half-installed integration green — go straight to loopback-only.
        # Only a fully 'present' integration is given the bounded wait for a verified receipt.
        st = {}
        if state == "present":
            deadline = _t.monotonic() + _fw.BOOT_GATE_WAIT_S
            while True:
                st = self.firewall_status()
                # nginx starts with the config on the disk. While the settings cannot be read, they do not tell which rules
                # it needs: those of the last apply must be live and verified.
                if self._fw_applied_candidate() if cfg.unreadable else not self._fw_nginx_decision(st):
                    return ActionResult(True,
                                        "firewall verified this boot — remote listener allowed")
                if _t.monotonic() >= deadline:
                    break
                _t.sleep(1.0)
        if cfg.unreadable:                         # the fallback would be made of the defaults, and stay on the disk
            return ActionResult(False, "firewall not verified this boot, and the settings cannot be read — refusing to "
                                f"start nginx with the remote config ({cfg.unreadable})",
                                next_commands=["systemctl --user restart lhpc-nginx.service"])
        # Fall back to a loopback-only ACTIVE config generated from the current desired config.
        ws = cfg.webserver
        loopback = WebserverConfig(bind="127.0.0.1", port=ws.port, access_mode=ws.access_mode,
                                   remote_exposed=False, allowed_cidrs=(), dns_sans=ws.dns_sans,
                                   ip_sans=ws.ip_sans, scheme=ws.scheme)
        ok, msg, conf = _ws.stage_and_validate(self._system, self._paths, loopback, ())
        if ok:
            _ws.promote_config(self._paths, conf)
            # NAME the dimension that refused (no receipt, stale receipt, changed intent,
            # half-installed integration): one message for every cause would not show why the gate
            # refused while `lhpc firewall` in the operator's shell says the opposite.
            try:                                   # wording only: never let it fail the gate
                note = self.firewall_reapply_notice(st) if state == "present" else None
            except Exception:
                note = None
            try:                                   # nor this: nginx starts all the same
                reopens = self._ws_reopens(cfg)
            except Exception:
                reopens = False
            then = ("it opens again by itself once the firewall is verified; the webserver Apply is optional" if reopens
                    else "re-apply the firewall, then the webserver")
            if note:
                return ActionResult(True, f"firewall not verified this boot ({note['why']}) — nginx "
                                    f"started LOOPBACK-ONLY; {then}", next_commands=note["commands"])
            why = (f"integration {state}" if state != "present"
                   else "; ".join(w for w in (
                       ("" if st.get("config_ok") else "saved firewall settings differ from the "
                        "applied ones"),
                       ("" if st.get("live_ok") else
                        f"live rules unverified ({st.get('reason') or 'no fresh receipt'})")) if w))
            return ActionResult(True, f"firewall not verified this boot ({why}) — nginx started "
                                f"LOOPBACK-ONLY; {then}")
        # FAIL CLOSED: could not establish the loopback-only fallback, so refuse to start nginx
        # (starting now would bind the promoted REMOTE config ahead of a verified firewall).
        return ActionResult(False, f"firewall boot gate: could not stage loopback fallback "
                            f"({msg}) — refusing to start nginx with the remote config")

    def _prospective_nginx_ports(self, cfg=None):
        """The complete non-loopback TCP port set `webserver_apply()` will activate: the
        console when remote-exposed + each enabled remote stack proxy. Loopback-only
        listeners are never in this set."""
        cfg = cfg or self.config()
        ports = set()
        if cfg.webserver.remote_exposed:
            ports.add(int(cfg.webserver.port))
        for swc in (cfg.stackweb or {}).values():
            if swc.enabled and swc.remote:
                ports.add(int(swc.port))
        return ports

    # ---- self-update integration ----------------------------------------------------------

    def _fw_remote_web_exposed(self) -> bool:
        """Whether nginx would bind a NON-loopback listener with the current config (console or a
        remote stack proxy). When false, a stale nginx unit can be migrated post-advance / on the
        next reboot without gating the update."""
        return bool(self._prospective_nginx_ports())

    def firewall_update_nginx_preflight(self):
        """Called right before self-update advances the checkout. If the managed firewall is
        installed AND remote web access is configured AND the nginx unit that carries the boot
        gate cannot be brought current THIS run, return an ActionResult to ABORT the update (never
        advance into a state where remote nginx could start ungated after reboot). Returns None to
        proceed. No-op when the firewall is absent or nothing is remotely exposed."""
        from . import updater_units
        if self._fw_integration_state() == "absent" or not self._fw_remote_web_exposed():
            return None
        integ = self.updater_integration()
        verdict = integ.get("per_unit", {}).get(updater_units.NGINX_UNIT)
        if verdict in (updater_units.OK, updater_units.COMPATIBLE):
            return None                    # unit current (or another release's) -> gate present
        owned_stale = verdict in (updater_units.MISSING, updater_units.MODIFIED_OURS)
        managed = bool(integ.get("managed"))
        # Foreign/ambiguous unit (cannot be safely replaced), OR a managed (bus-blocked) updater
        # that cannot daemon-reload the file it writes: the gated unit cannot take effect this run
        # while remote is exposed -> require an explicit repair before updating.
        if not owned_stale or managed:
            cmd = "lhpc self-update --repair-integration"
            why = "is foreign/ambiguous" if not owned_stale else "needs a daemon-reload this updater cannot do"
            return ActionResult(
                False,
                "Self-update stopped: the managed firewall is installed and remote web access is "
                f"configured, but the nginx unit carrying the firewall boot gate {why}. Run "
                f"`{cmd}` first, then re-run the update (remote access stays protected).",
                data={"firewall_integration_incomplete": True}, next_commands=[cmd])
        return None                                        # interactive + owned-stale -> migrate post-advance

    @invalidates_snapshot
    def firewall_update_after_advance(self) -> list:
        """After a successful self-update advance: bring the LHPC-owned nginx unit current on
        disk (interactive path also daemon-reloads; the bus-blocked managed path writes the file
        and reports that a reload/reboot is required). The scripts are rendered by
        `firewall_post_update_reconcile`, which keeps the marker while it fails. Returns operator
        notes. Never raises — an update is never failed by this best-effort follow-up."""
        from . import updater_units
        notes: list = []
        if self._fw_integration_state() == "absent":
            return notes
        try:
            integ = self.updater_integration()
            verdict = integ.get("per_unit", {}).get(updater_units.NGINX_UNIT)
            if verdict in (updater_units.OK, updater_units.COMPATIBLE) or updater_units.none_installed(
                    integ.get("per_unit") or {}):                           # the gate is in both; or no units at all
                return notes
            if verdict not in (updater_units.MISSING, updater_units.MODIFIED_OURS):
                notes.append("The nginx unit is not lhpc-owned — the firewall boot gate may be "
                             "missing. Run `lhpc self-update --repair-integration`.")
                return notes
            ud, root = self._user_unit_dir(), str(self._paths.runtime_root)
            try:
                updater_units.write_set(ud, root)          # atomically writes the gated unit (bus-free)
            except ValueError:
                notes.append("Could not replace the nginx unit (a conflicting unit is present). "
                             "Run `lhpc self-update --repair-integration`.")
                return notes
            if integ.get("managed"):                       # bus-blocked -> file written, reload/reboot needed
                notes.append("Updated the nginx unit file (firewall boot gate) — a daemon-reload "
                             "or reboot is required to load it.")
            else:                                          # interactive -> we have the bus
                self._system.runner.run(["systemctl", "--user", "daemon-reload"], timeout=20.0)
                notes.append("Updated the nginx unit (firewall boot gate) and reloaded systemd.")
        except Exception:
            pass
        return notes

    def _fw_mark_post_update(self) -> str:
        """Record (from the OLD process, right BEFORE a self-update advances the checkout) that the
        firewall integration must be reconciled: "" when recorded, else the cause. The
        reconciliation itself MUST run in the FRESH interpreter after restart — the current process
        imported the firewall/updater_units modules BEFORE the update, so regenerating scripts/units
        here would emit the PREVIOUS version's artifacts. Writing a plain marker carries no version
        dependency, and a marker left by an advance that then failed only re-renders once (the
        reconcile is idempotent)."""
        from . import runtime_fs
        try:
            runtime_fs.write_marker(self._paths,
                                    self._paths.under(_FW_POSTUPDATE_MARKER), "1")
        except Exception as exc:                       # containment / fs error
            return f"{_FW_POSTUPDATE_MARKER}: {type(exc).__name__}: {' '.join(str(exc).split())}"
        return ""

    @invalidates_snapshot
    def firewall_post_update_reconcile(self) -> list:
        """Run at web-console STARTUP in the freshly-restarted (new-code) process. If a self-update
        left the post-update marker, render the firewall scripts here and migrate the LHPC-owned
        nginx unit via `firewall_update_after_advance`, both from the CURRENT templates, then clear
        the marker — only once the scripts rendered, so a failed render is retried at the next
        start. Best-effort; returns operator notes for the startup log."""
        from . import runtime_fs
        if not self._marker_present(_FW_POSTUPDATE_MARKER):
            return []
        if _op.write_once(self._paths, self.config(), self._system.etc_root):   # the open ports' first write
            self._invalidate_config()
        try:
            rendered = self.firewall_render()              # scripts match the updated helper
        except Exception as exc:
            rendered = ActionResult(False, f"could not render firewall scripts: {exc}")
        notes = self.firewall_update_after_advance()
        if not rendered.ok:                                # marker kept: the next start renders again
            return [f"{rendered.summary} — run `lhpc firewall --script`.", *notes]
        try:
            runtime_fs.unlink(self._paths, self._paths.under(_FW_POSTUPDATE_MARKER))
        except Exception:
            pass
        return notes

    # ---- stack-start exposure gate ----------------------------------------------------------

    def _fw_prospective_stack_scopes(self, target, band="", inst=None):
        """The complete set of non-loopback listener SCOPES the START of `target` will bind,
        resolved from the ACTUAL launch plan: the LAUNCH band's SAVED per-band config (a start
        runs exactly the saved configuration — there are no per-launch values). Each scope is a
        full tuple (id/proto/family/addr/port/allow_cidrs/band) — never reduced to a bare port. A
        deny-default listener counts as exposed; loopback-only listeners are excluded. An
        UNMAPPED tcp listener (no firewall metadata) is included and flagged `_unmapped` so it
        can never match a modeled scope (fail-closed). Empty when the target owns no
        externally-binding listener."""
        order = self._run_order(target, inst)             # the copy's own backend decides what runs
        if not order:
            return []
        comp_ids = {c.id for _s, c in order}
        cfg_band = self._config_band(target, band)
        mapped, unmapped = self._fw_listener_endpoints()
        scopes = []
        for stk, comp, ep in mapped:
            if comp.id not in comp_ids:
                continue
            sc = self._fw_resolve_scope(stk, comp, ep, band=cfg_band, inst=inst)   # the copy's own scope
            if sc["loopback"] and not sc["deny"]:
                continue                                   # loopback-only -> nothing to expose
            scopes.append({"id": sc["id"], "proto": sc["proto"], "family": sc["family"],
                           "addr": sc["addr"], "port": int(sc["port"]),
                           "allow_cidrs": list(sc["allow_cidrs"]), "band": cfg_band})
        for _stk, comp, ep in unmapped:
            if comp.id not in comp_ids:
                continue
            host, _, sport = str(ep.address).rpartition(":")
            if _is_loopback(host):
                continue
            scopes.append({"id": _safe_id(f"{comp.id}.tcp-{sport}"), "proto": "tcp",
                           "family": "dual", "addr": "*", "port": _to_int(sport, 0),
                           "allow_cidrs": [], "band": cfg_band, "_unmapped": True})
        return scopes

    def _fw_scope_modeled(self, sc, candidate) -> bool:
        """True iff prospective launch scope `sc` EXACTLY matches a modeled candidate scope on
        endpoint id, protocol, family, address, port and band, with its applicable CIDRs covered.
        A modeled DROP (deny-default, or an unselected endpoint) covers any source; a modeled
        SELECTED allow must cover the launch's source CIDRs. A generic secure-default policy drop
        does NOT count — an unmodeled scope (unknown ephemeral bind/port, wrong-band, or unmapped
        listener) is never represented, so the gate refuses it."""
        if sc.get("_unmapped"):
            return False
        for e in candidate.get("endpoints", ()):
            if e["id"] != sc["id"]:
                continue
            eb = e.get("band", "")
            if eb and eb != sc["band"]:
                continue                                   # band-specific row for a different band
            if (e["proto"], e["family"], e["addr"], e["port"]) != \
               (sc["proto"], sc["family"], sc["addr"], sc["port"]):
                continue
            if e["deny_default"] or not e["selected"]:
                return True                                # modeled as a DROP -> firewall filters it
            return _cidrs_covered(sc["allow_cidrs"], e["allow_cidrs"])   # selected allow
        return False

    def firewall_gate_stack_start(self, target, band="", *, render=True, op="start", inst=None):
        """Exposure gate for a stack/component START. Absent firewall -> allow.
        Partial -> refuse. No non-loopback scope -> allow. Otherwise
        `_fw_gate_decision` over the launch scopes: a wrong-band remote scope or a listener the
        applied firewall has no row for is refused, so a listener never binds non-loopback
        without a verified drop/allow. Returns (allowed, message, commands); the commands of a refusal
        whose re-render failed do not name the apply script (`_fw_apply_commands`).

        `render=False` is the PLAN's call: same decision, no apply-script write. `op="restart"`
        only changes the sentence: the refusal comes before the restart's stop, so it says the
        running stack was left up."""
        if render:
            self.firewall_auto_pass()          # first: an automatic apply at work reads as "partial"
        state = self._fw_integration_state()
        if state == "absent":
            return True, "", []

        def _msg(reason, start_tail, remedy):
            if op == "start":
                return f"{reason} — {start_tail}"
            return f"{reason} — restart was not performed; the running stack was left up. {remedy}"

        if state == "partial":
            return (False,
                    _msg("Firewall integration is partially installed",
                         "refusing to start a non-loopback listener until it is repaired.",
                         f"Repair it first, then restart '{target}'."),
                    self._fw_apply_commands(self.firewall_render() if render else None))
        scopes = self._fw_prospective_stack_scopes(target, band, inst)
        if not scopes:
            return True, "", []                            # nothing non-loopback -> nothing to gate
        st = self.firewall_status()
        why = self._fw_gate_decision(listeners=scopes, st=st)
        if why and not render and self._fw_start_would_apply(st, scopes):
            return True, "", []
        # Keep the apply script current (mutation path) on a refusal and on a pass while the saved
        # intent differs from the applied one; the plan's dry run writes nothing.
        rendered = (self.firewall_render() if render and (why or not (st.get("config_ok")
                                                                      and st.get("live_ok")))
                    else None)
        if not why:
            return True, "", []
        cmds = self._fw_apply_commands(rendered)
        if why == "pending":
            return (False,
                    _msg("Firewall changes pending",
                         f"the listener was NOT started. Apply the firewall first, then start "
                         f"'{target}' again.",
                         f"Apply the firewall first, then restart '{target}'.")
                    + firewall_auto.refusal_note(self, st), cmds)
        return (False,
                _msg("The saved listener is not covered by the applied firewall",
                     "apply the firewall, then start.",
                     f"Apply the firewall first, then restart '{target}'.")
                + firewall_auto.refusal_note(self, st), cmds)

    # ---- settings view + configure --------------------------------------------------------

    def firewall_settings_view(self, st=None) -> dict:
        """Everything the Firewall settings section renders: mode, per-listener rows (stable
        id, resolved proto/port, deny flag, selection, whether it exposes non-loopback), the
        locked SSH + proxy-ingress rows, AP controls, foreign-firewall recommendation, and the
        three script paths for the cmdboxes. `st`: the page's own `firewall_status()`, if it has one. `apply_cmd` is
        always the command (the page's box); `auto_cmd` is the advice's (empty where the advice asks for no apply
        command)."""
        fwcfg = self.config().firewall
        st = self.firewall_status() if st is None else st
        cand, built = firewall_auto.shown_candidate(self, st)
        rows, seen_ids = [], set()
        for e in cand["endpoints"]:
            # One UI row per STABLE endpoint id — a stack whose per-band scopes diverge produces
            # multiple internal (id, band) rows, but the operator selects direct access by id.
            if e["id"] in seen_ids:
                continue
            seen_ids.add(e["id"])
            rows.append({"id": e["id"], "port": e["port"], "proto": e["proto"],
                         "family": e["family"], "deny": e["deny_default"],
                         "selected": e["selected"], "auth": e.get("auth", "none"), "cidrs": e["allow_cidrs"]})
        scripts = self._fw_script_paths()             # paths only — GET must not write files
        auto_line, auto_cmd = firewall_auto.advice(self, st)
        return {
            "enabled": fwcfg.enabled, "built": built,
            "auto_line": auto_line, "auto_cmd": auto_cmd, "can_apply": firewall_auto.can_apply(self, st),
            "off_note": firewall_auto.OFF_NOTE,
            "mode": cand["mode"], "form_text": _op.form_text(fwcfg, self._system.etc_root),
            "endpoints": rows,
            "proxy_ingress": cand["proxy_ingress"],           # locked/informational
            "port_conflicts": [] if not built else [
                *([f"{why} — no page port is pre-opened until that file reads"] if (why := self._owners_unknown()) else []),
                *self._fw_page_port_conflicts().values()],
            "open_ports": _op.rows_of(fwcfg, self._system.etc_root),
            "ap": cand["ap"],
            "status": st,
            "recommend_compatibility": bool(st.get("foreign")),
            "apply_cmd": self._fw_apply_lines()[0],
            "reset_cmd": f"sudo bash {scripts['firewall-reset.sh']}",
            "check_cmd": "sudo systemctl start lhpc-firewall-check.service",
            # Surfaced only while a transition is pending — completes a listener migration by
            # dropping the preserved old scopes (a normal apply keeps them until proven gone).
            "cleanup_cmd": (f"sudo bash {scripts['firewall-cleanup.sh']}"
                            if st.get("transitional") else ""),
            "installed": st.get("installed"),
            # A Webserver Apply the gate deferred: shown HERE because this is where the operator
            # is after running the firewall command; the watchdog completes it once verified.
            "webserver_apply_pending": self.webserver_apply_pending(),
            "webserver_apply_cmd": "lhpc webserver apply",
        }

    @invalidates_snapshot
    def firewall_configure(self, *, mode=None, enabled=None, allow_endpoints=None, open_ports=None,
                           ap_enabled=None, ap_interface=None, ap_cidr=None,
                           recommended=False, confirm_close_ssh=False) -> ActionResult:
        """Save `[firewall]` intent and regenerate the apply/reset scripts. `recommended` = the preset: switched on,
        secure-default, no direct access, only the switched-on SSH rows, AP rules only with an access point. `open_ports`
        REPLACES the rows; limiting or closing SSH needs `confirm_close_ssh`. Then `firewall_auto_pass` asks for the apply."""
        from . import config as _cfg
        if recommended:
            mode, enabled, allow_endpoints = "secure-default", True, []
            ap_enabled, ap_interface, ap_cidr = ap_network.recommended_rules(self)
        # FAIL CLOSED BEFORE saving: a checked AP without an explicit interface AND CIDR is
        # REJECTED (never silently downgraded to disabled). Validate inputs before any write.
        if ap_enabled and (not (ap_interface or "").strip() or not (ap_cidr or "").strip()):
            return ActionResult(False, "Access-Point mode requires both an interface and an "
                                "IPv4 CIDR — nothing was saved.")
        # Build the PROSPECTIVE config, validate the candidate, render+replace the scripts, and
        # commit config — ALL under ONE exclusive config lock, so concurrent requests can never
        # interleave (leaving one request's scripts beside another's config). Nothing is persisted
        # until validation passes; SCRIPTS FIRST (atomic temp+fsync+rename), CONFIG LAST.
        from . import validators
        from .config import FirewallConfig
        try:
            with _cfg.config_lock(self._paths):
                cur = self.config().firewall
                try:
                    if mode is not None and mode not in _cfg.FIREWALL_MODES:
                        raise validators.ValidationError(f"invalid firewall mode {mode!r}")
                    before = _op.rows_of(cur, self._system.etc_root)
                    rows = (_op.recommended_rows(before) if recommended else
                            _op.check(open_ports) if open_ports is not None else before)
                    p_cidr = (cur.ap_cidr if ap_cidr is None else
                              validators.cidr(ap_cidr, field="firewall.ap_cidr") if str(ap_cidr).strip() else "")
                except (validators.ValidationError, _op.OpenPortError) as exc:
                    return ActionResult(False, f"firewall settings invalid (not saved): {exc}")
                prospective = FirewallConfig(
                    mode=mode if mode is not None else cur.mode,
                    enabled=bool(enabled) if enabled is not None else cur.enabled,
                    allow_endpoints=(tuple(dict.fromkeys(str(e).strip() for e in allow_endpoints
                                                         if str(e).strip()))
                                     if allow_endpoints is not None else cur.allow_endpoints),
                    open_ports=tuple(rows),
                    ap_enabled=bool(ap_enabled) if ap_enabled is not None else cur.ap_enabled,
                    ap_interface=(str(ap_interface).strip() if ap_interface is not None
                                  else cur.ap_interface),
                    ap_cidr=p_cidr)
                try:
                    errs = _fw.validate_candidate(cand := self.firewall_candidate(fwcfg=prospective))
                except CommandError as exc:             # a stack port no save takes, from a file changed by hand
                    errs = [str(exc)]
                if errs:
                    return ActionResult(False, "firewall settings invalid (not saved): " + "; ".join(errs[:5]))
                if warn := _op.guard(confirm_close_ssh, cur, prospective, self._system.etc_root):
                    return ActionResult(False, warn)               # warn + confirm, BEFORE any write
                try:
                    self.firewall_scripts(candidate=cand)
                except OSError as exc:
                    return ActionResult(False,
                                        f"could not render firewall scripts (not saved): {exc}",
                                        next_commands=["lhpc firewall --script"])
                try:
                    _cfg.save_firewall_config(
                        self._paths, mode=mode, enabled=enabled, allow_endpoints=allow_endpoints,
                        open_ports=rows, ap_enabled=ap_enabled, ap_interface=ap_interface,
                        ap_cidr=ap_cidr, hold_lock=False)
                except (_cfg.ConfigError, OSError) as exc:
                    # The scripts already hold the PROSPECTIVE candidate: put back the ones of
                    # the SAVED config, so the shown apply command never applies an unsaved intent.
                    try:
                        self.firewall_scripts(candidate=self.firewall_candidate(fwcfg=cur))
                    except OSError:
                        return ActionResult(False, f"firewall config rejected: {exc} — the "
                                            "firewall scripts may hold the unsaved settings; "
                                            "re-render them before applying",
                                            next_commands=["lhpc firewall --script"])
                    return ActionResult(False, f"firewall config rejected: {exc}")
        except _cfg.ConfigLockBusy as exc:
            return ActionResult(False, f"firewall settings not saved — {exc}")
        self._invalidate_config()
        self.firewall_auto_pass()
        details = [f"{gap[0]} To switch them on:", f"  {gap[1]}"] if (gap := ap_network.rules_off(self, prospective)) else []
        st = self.firewall_status()
        if not st.get("live_ok"):
            details += ["Apply the firewall to activate the change:" + firewall_auto.refusal_note(self, st),
                        f"  {self.firewall_settings_view()['apply_cmd']}"]
        return ActionResult(True, "firewall settings saved", details=details)

    @invalidates_snapshot
    def firewall_render(self) -> ActionResult:
        """Regenerate the operator scripts from current config. Never silent on failure."""
        try:
            self.firewall_scripts()
        except (ConfigError, OSError) as exc:
            return ActionResult(False, f"could not render firewall scripts: {exc}",
                                next_commands=["lhpc firewall --script"])
        return ActionResult(True, "firewall scripts regenerated")

    # ---- script rendering -------------------------------------------------------------------

    def _fw_script_paths(self) -> dict:
        """Just the on-disk paths of the operator scripts — NO writes (GET-safe). The settings
        view and dashboard use these for the cmdboxes; the files themselves are written by
        `firewall_scripts()` during a mutation or a firewall pass."""
        base = self._paths.under("config/files/firewall")
        return {name: os.path.join(base, name)
                for name in ("firewall-apply.sh", "firewall-reset.sh", "firewall-cleanup.sh")}

    @invalidates_snapshot
    def firewall_scripts(self, candidate=None) -> dict:
        """Render the three operator scripts into the runtime config dir (never executed by lhpc). WRITES the
        files whose text changed: call only from a mutation or a pass, never a GET. `candidate` (a prospective
        one) lets `firewall_configure` render the PROSPECTIVE scripts without first persisting config."""
        if candidate is None:
            candidate = self.firewall_candidate()
        cj = json.dumps(candidate, sort_keys=True)
        texts = {"firewall-apply.sh": _fw.render_apply_script(cj),
                 "firewall-reset.sh": _fw.render_reset_script(),
                 "firewall-cleanup.sh": _fw.render_cleanup_script()}
        base = self._paths.under("config/files/firewall")
        os.makedirs(base, exist_ok=True)
        out = {}
        for name, text in texts.items():                    # all rendered in memory ABOVE first
            out[name] = path = os.path.join(base, name)
            if not firewall_auto.script_holds(self, path, text):
                _atomic_write_script(path, text)
        return out


# --- helpers (pure) ------------------------------------------------------------------------

def _read_uid_map():
    """Parse /proc/self/uid_map into a list of (ns_start, host_start, count) int triples. Returns
    None on ANY malformed / unreadable / empty map so callers FAIL CLOSED. Row format is three
    ints: '<ns_start> <host_start> <count>'."""
    try:
        rows = []
        with open("/proc/self/uid_map", encoding="ascii") as f:
            for line in f:
                if not line.strip():
                    continue
                parts = line.split()
                if len(parts) != 3:
                    return None
                ns_start, host_start, count = (int(x) for x in parts)
                if ns_start < 0 or host_start < 0 or count <= 0:
                    return None
                rows.append((ns_start, host_start, count))
    except (OSError, ValueError):
        return None
    return rows or None


def _overflow_uid():
    try:
        with open("/proc/sys/kernel/overflowuid", encoding="ascii") as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 65534


# The ONLY uid_map that proves we run in the INITIAL host user namespace, where st_uid is the real
# host uid. Any other map — including a NESTED "0 0 1" — is not the initial host, so a mapped uid 0
# in it does not prove initial-host root and must never be trusted as such.
_INITIAL_HOST_UID_MAP = [(0, 0, 4294967295)]


def _managed_unit_leaf(cgroup_text):
    """The systemd unit component (the LEAF of the cgroup-v2 path) from a '/proc/self/cgroup' text,
    or None when the text is not a single unambiguous '0::/…' line (cgroup v1 / multi-controller /
    empty => ambiguous => fail closed). The caller compares this for EXACT equality: a substring test
    would accept an attacker-chosen transient scope whose path merely CONTAINS the unit name."""
    lines = [ln.strip() for ln in cgroup_text.splitlines() if ln.strip()]
    if len(lines) != 1 or not lines[0].startswith("0::"):
        return None
    return lines[0][3:].rsplit("/", 1)[-1]


def _own_cgroup_text():
    with open("/proc/self/cgroup", encoding="ascii") as f:
        return f.read()


# The lhpc-owned user units whose sandbox unmaps host root (an unprivileged user unit cannot get a
# mount namespace without a user namespace, so a root-owned receipt reads as the overflow uid there).
# EVERY unit that consults the receipt or the snapshot must be listed, or its verdict silently inverts:
#   * lhpc-web.service       — renders firewall status in the console
#   * lhpc-nginx.service     — ExecStartPre boot gate: may a remote listener bind this boot?
#   * lhpc-boot-restore.service — restarts stacks through the gated start(), whose exposure
#     gate refuses a non-loopback listener without a verified firewall
# Without the nginx unit the console falls back to loopback on every restart; without boot-restore every
# externally-listening stack is refused after a reboot. lhpc-selfupdate.service is deliberately NOT here: its preflight reads artifacts and config,
# never the receipt.
_MANAGED_SANDBOXED_UNITS = ("lhpc-web.service", "lhpc-nginx.service",
                            "lhpc-boot-restore.service")


def _in_managed_lhpc_unit():
    """Positive proof this process's systemd user unit is EXACTLY one of lhpc's own sandboxed units
    (`_MANAGED_SANDBOXED_UNITS`). The unit is the innermost cgroup-v2 component (the path leaf),
    matched for EQUALITY — never a substring: a user can name a transient scope so its cgroup path
    merely CONTAINS 'lhpc-web.service' (e.g. 'x-lhpc-web.service.scope' — systemd-run permits
    caller-chosen unit names). Containing names, prefix/suffix lookalikes, and an
    unreadable/ambiguous cgroup all fail closed."""
    try:
        text = _own_cgroup_text()
    except OSError:
        return False
    return _managed_unit_leaf(text) in _MANAGED_SANDBOXED_UNITS


def _owner_is_host_root(st_uid, *, canonical_path):
    """True ONLY when a file's owner is INITIAL-HOST root (uid 0).

    Both stat() ownership and /proc/self/uid_map are expressed relative to the CALLER's user
    namespace, and namespaces NEST. Translating st_uid by one uid_map level reaches only the immediate
    PARENT namespace, not the initial host: under nesting (outer 0->host 1000, inner 0->outer 0) an
    operator-owned file reads as uid 0 with a "0 0 1" map, and a one-level translate would wrongly
    trust it. So a mapped uid 0 is accepted ONLY when our uid_map is EXACTLY the initial-namespace
    identity map (0 0 4294967295); every other map (0 0 1, 0 1000 1, nested, multi-row) fails closed.

    LHPC's own sandboxed user units map only their own uid (e.g. 1000 1000 1) — an unprivileged user
    unit cannot get a mount namespace without a user namespace — so host root is unmapped and a root
    receipt shows the overflow (nobody) uid. Overflow identifies ANY unmapped owner, not uniquely
    root, so it is accepted ONLY under a positively-proven managed context: the exact single-user
    same-ID map (host 0 unmapped) AND a canonical path (receipt, snapshot, transition) AND our cgroup being
    one of lhpc's own units (`_MANAGED_SANDBOXED_UNITS`: the console, and the nginx front-end whose ExecStartPre
    gate decides whether a remote listener may bind). Anything else fails closed.

    KNOWN RESIDUAL (accepted, not fixed — deliberate). The uid_map / cgroup / overflow evidence is
    read via ordinary /proc pathname opens, which resolve through the CALLER's MOUNT namespace. A
    process that can already run code as the lhpc user AND craft a user+mount namespace could
    bind-mount a fake uid_map reading "0 0 4294967295" over /proc/self/uid_map, force the initial-host
    branch, and get an operator-owned fake receipt (which appears as uid 0 in its rootless map)
    accepted. Fully closing this needs openat2(RESOLVE_BENEATH|NO_XDEV|NO_SYMLINKS|NO_MAGICLINKS) from
    an fstatfs-verified procfs fd (kernel >=5.6), failing closed elsewhere. It is intentionally NOT
    done here because: (1) the web console — the routine consumer — is seccomp-blocked from creating
    or entering namespaces (RestrictNamespaces=true in lhpc-web.service), so ITS reads are always its
    real ones; (2) exploiting the remaining (non-web) path needs local code execution as the lhpc user
    (a web RCE, or the operator on a single-user box) — post-exploitation, not remote; (3) the receipt
    gate is defense-in-depth. Revisit if lhpc ever gains a real multi-user trust boundary.
    """
    uid_map = _read_uid_map()
    if uid_map is None:
        return False
    if uid_map == _INITIAL_HOST_UID_MAP:               # initial host ns: st_uid is the real host uid
        return st_uid == 0
    # Otherwise the only trust path is the managed web-console same-ID sandbox (root -> overflow).
    if not canonical_path or len(uid_map) != 1:
        return False
    ns_start, host_start, count = uid_map[0]
    host0_mapped = any(h <= 0 < h + c for (_n, h, c) in uid_map)
    return (ns_start == host_start and count == 1 and not host0_mapped
            and st_uid == _overflow_uid() and _in_managed_lhpc_unit())


def _read_root_json(path, max_bytes):
    """A JSON object from a root-written lhpc file, or None: a bounded O_NOFOLLOW read of a regular
    file owned by host root (`_owner_is_host_root`; its sandbox trust only for the canonical receipt,
    snapshot and transition paths, never a caller's path), with no group/other write, at most `max_bytes` read.
    O_NONBLOCK: a FIFO there must never hang a gate in its open (fstat then refuses it)."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        stx = os.fstat(fd)
        if not stat.S_ISREG(stx.st_mode):
            return None
        canonical = path in (_fw.RECEIPT_PATH, _fw.SNAPSHOT_DEST, _fw.TRANSITION_DEST)
        if not _owner_is_host_root(stx.st_uid, canonical_path=canonical):
            return None                                # not host-root-owned -> forgeable -> reject
        if stx.st_mode & (stat.S_IWGRP | stat.S_IWOTH) or stx.st_size > max_bytes:
            return None
        raw = os.read(fd, max_bytes + 1)
    except OSError:
        return None
    finally:
        os.close(fd)
    if len(raw) > max_bytes:                           # grew after the fstat: the bound is on what was read
        return None
    try:
        r = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    return r if isinstance(r, dict) else None


def _fw_allowed_unauth_ports(candidate):
    """Ports the firewall is configured to ALLOW for endpoints that carry NO authentication —
    allowing direct access there opens an unauthenticated service to the network. Endpoints in the
    candidate are already non-loopback listeners. Returns sorted unique port strings."""
    ports = {str(e["port"]) for e in (candidate or {}).get("endpoints", ())
             if e.get("selected") and e.get("auth", "none") == "none"}
    return sorted(ports, key=int)


def _atomic_write_script(path, text, mode=0o755):
    """Write an executable script through a same-directory temp file + fsync + atomic rename —
    never truncate the live file in place (an operator could be executing it). Returns `path`."""
    import tempfile
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        try:
            buf = memoryview(text.encode("utf-8"))
            while buf:                                  # os.write may write short
                buf = buf[os.write(fd, buf):]
            os.fsync(fd)
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)                              # never leave a .tmp-* behind
        except OSError:
            pass
        raise
    try:
        dfd = os.open(d, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
    return path


def _mode_label(mode):
    return "Secure default" if mode == "secure-default" else "Compatibility"


def _to_int(v, default):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return default


def _is_loopback(host):
    h = (host or "").strip()
    if h in ("127.0.0.1", "::1", "localhost"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _classify_bind(host):
    """(family, addr) for a resolved bind: wildcard -> ('dual'|'ipv4'|'ipv6', '*'); a concrete
    address -> its family + the address itself."""
    h = (host or "").strip()
    if h in ("", "0.0.0.0"):
        return ("ipv4", "*") if h == "0.0.0.0" else ("dual", "*")
    if h == "::":
        return ("ipv6", "*")
    try:
        ip = ipaddress.ip_address(h)
        return ("ipv4" if ip.version == 4 else "ipv6", h)
    except ValueError:
        return ("dual", "*")


def _split_cidrs(value):
    if not value:
        return []
    parts = [p.strip() for p in str(value).replace(",", " ").split()]
    return _norm_cidrs(parts)


def _cidr_is_loopback(cidr):
    try:
        return ipaddress.ip_network(str(cidr).strip(), strict=False).is_loopback
    except ValueError:
        return False


def _norm_cidrs(cidrs, family=None):
    """Normalize to CANONICAL CIDR strings (ALWAYS with a prefix — a bare address like
    `127.0.0.1` becomes `127.0.0.1/32`, which the renderer requires). A whole-internet prefix means no narrowing for
    its family: it and every other CIDR of that family are dropped. When `family` is ipv4/ipv6, CIDRs of the other
    family are dropped so a scope can never open the wrong family via its allow-list."""
    out, everyone = [], set()
    for c in cidrs or ():
        raw = str(c).strip()
        if not raw:
            continue
        try:
            net = ipaddress.ip_network(raw, strict=False)   # accepts a bare host as /32 or /128
        except ValueError:
            continue
        fam = "ipv4" if net.version == 4 else "ipv6"
        if int(net.prefixlen) == 0:                       # 0.0.0.0/0 or ::/0 -> no narrowing for its family
            everyone.add(fam)
        elif family not in ("ipv4", "ipv6") or fam == family:
            out.append((fam, net.with_prefixlen))
    return sorted({c for fam, c in out if fam not in everyone})


def _safe_id(text):
    import re
    t = re.sub(r"[^a-z0-9._-]", "-", text.lower())
    return t[:128] or "ep"


def _ingress_key(scope):
    return (scope["proto"], scope["family"], scope["addr"], scope["port"])


def _canon_rows(rows):
    """A list of candidate rows as an order-free comparable value."""
    return sorted(json.dumps(r, sort_keys=True) for r in rows)


def _fw_has_row(sc, applied, saved) -> bool:
    """True iff launch scope `sc` is covered by the applied candidate: the row the SAVED candidate holds
    for it now (its id and key, its band or band-agnostic) equals an applied row in every field but the
    two that follow the applied firewall until the next apply (the maintainer's rule), allow_cidrs and selected, and
    the band label (the rule nft holds is the scope's, not the band's). So any other change on one band
    (port, address, family, auth, deny) has no applied row, while the unchanged bands keep theirs. An
    unmapped listener never has one."""
    if sc.get("_unmapped"):
        return False

    def same(e):
        return {k: v for k, v in e.items() if k not in ("allow_cidrs", "selected", "band")}
    now = [e for e in saved["endpoints"] if e["id"] == sc["id"] and _ingress_key(e) == _ingress_key(sc)
           and (not e.get("band") or e["band"] == sc["band"])]
    return bool(now) and all(any(same(a) == same(e) for a in applied["endpoints"]) for e in now)


def _cidrs_covered(launch_cidrs, model_cidrs) -> bool:
    """True iff every source CIDR the LAUNCH would admit is covered by the MODEL's allow-list.
    An empty model allow-list means "allow from any source" (covers everything). A non-empty
    model with an empty launch (launch = any source) is NOT covered — an ephemeral widening to
    all sources must be refused. Each launch CIDR must be a subnet of some model CIDR."""
    model = _norm_cidrs(model_cidrs)
    if not model:
        return True                                        # model allows any source
    launch = _norm_cidrs(launch_cidrs)
    if not launch:
        return False                                       # launch admits any source; model restricts
    model_nets = [ipaddress.ip_network(c, strict=False) for c in model]
    for lc in launch:
        ln = ipaddress.ip_network(lc, strict=False)
        if not any(ln.version == mn.version and ln.subnet_of(mn) for mn in model_nets):
            return False
    return True
