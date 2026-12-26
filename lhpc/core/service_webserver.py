"""nginx/TLS/mTLS console + per-stack web-UI proxy operations for ControllerService.

Mixin: these methods run on a ControllerService instance (state/constants live on the facade).
Adapters must import lhpc.core.services, never this module."""
from __future__ import annotations

import dataclasses as _dc
import datetime
import functools
import hashlib
import json
import os
import shlex
import stat
import time

from cryptography import x509

from . import (
    commands,
    firewall,
    instances,
    proxy_rerender,
    reslock,
    runtime_fs,
    updater_units,
    webserver_restart,
)
from . import config as _config
from . import listeners as _listener_inv
from . import meshcore_identity as _mci
from . import meshcore_mode as _mm
from . import openhop_store as _openhop_store
from . import pki as _pki
from . import webserver as _ws
from .config import (
    STACKWEB_MODES,
    WEBSERVER_ACCESS_MODES,
    WEBSERVER_SCHEMES,
    ConfigError,
    StackWebConfig,
    WebserverConfig,
)
from .model import UP_STATES, web_pages
from .paths import PathContainmentError
from .reslock import LockOpenError, ResourceBusy
from .service_base import ActionResult
from .service_system import clock_refusal, clock_verified
from .snapshot_memo import invalidates_snapshot
from .validators import ValidationError
from .webserver import port_exposure

# How long an Apply from the console waits for the restart watcher to claim the request and for the listeners to match,
# and how often it looks. Module-level so that tests can shrink them.
_RESTART_WATCH_WAIT_S = 15.0
_RESTART_WATCH_POLL_S = 0.5


# An unsaved web page's default proxy port is PAGE_PORT_BASE + k + 133 x (n - 1) on radio rN (commands.rid_port), where
# k is its kind's index here. Append a new kind, never insert one: an index that moves changes default ports.
PAGE_PORT_BASE = 8444
PAGE_KINDS = ("graywolf", "meshcom", "meshcore", "meshtastic", "reticulum", "meshcore-meshcore-node")

CERT_UNREADABLE = "installed certificate unreadable; not replaced"
KEY_UNREADABLE = "server key unreadable; not replaced (the way out: lhpc webserver tls-renew)"

_SAVE_ERRORS = (ValidationError, _config.ConfigError, PathContainmentError, OSError)


def _not_saved(what: str, exc: Exception) -> ActionResult:
    """The answer to a save that raised one of `_SAVE_ERRORS`: wrong settings, or settings that cannot be written now
    (a busy lock, a full or read-only disk)."""
    if isinstance(exc, (_config.ConfigLockBusy, PathContainmentError, OSError)):
        return ActionResult(False, f"{what} not saved — {exc}")
    return ActionResult(False, f"invalid {what}: {exc}")


def _san_names(dns, ips) -> tuple:
    """The canonical, sorted name set of a certificate or a target: "DNS:<name>" / "IP:<addr>"."""
    return tuple(sorted({f"DNS:{d}" for d in dns if d} | {f"IP:{i}" for i in ips if i}))


@_dc.dataclass(frozen=True)
class Replacement:
    """One replacement of the installed server certificate: the old one's fingerprint and names, and the names the new
    one will carry. `digest` binds the operator's consent to it: another old certificate or other names give another
    digest."""
    old_fp: str
    old_names: tuple
    new_names: tuple

    @property
    def digest(self) -> str:
        blob = "|".join([self.old_fp, ",".join(self.old_names), ",".join(self.new_names)])
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def sentence(self) -> str:
        return (f"old {', '.join(self.old_names) or '(no names)'} (fp {self.old_fp[:16]}…) "
                f"→ new {', '.join(self.new_names)}")

    def as_dict(self) -> dict:
        return {"old_fp": self.old_fp, "old_names": list(self.old_names),
                "new_names": list(self.new_names), "digest": self.digest}


class WebserverOpsMixin:

    # ---- webserver: part of the controller, not a managed stack ----------

    def webserver_monitor(self, served_via_nginx: bool | None = None,
                          listeners=None, fw_status=None) -> ActionResult:
        """The Monitor view, read-only: the saved settings, the stored evidence, the PKI state, the proxies and the
        warnings. The listeners are read from /proc now, so the panel does not wait for a new verify.
        `served_via_nginx`: did this request come through nginx (the adapter looks for the X-LHPC-Peer header)?
        `listeners`, `fw_status`: the shared reads of a dashboard render."""
        config = self.config()
        cfg, known = config.webserver, "webserver" not in config.unread
        listeners = self._listeners(listeners)
        applied = _ws.read_applied(self._paths)
        ac = applied.get("console") or {}
        # After a saved port move the running nginx still holds the port it was applied with: probing only the saved
        # port would miss that listener. Settings that were not read have the default port: another program may hold it.
        ports = [int(cfg.port)]
        try:
            old = int(ac.get("port") or 0)
        except (TypeError, ValueError):
            old = 0
        if old and old != int(cfg.port):
            ports = [*ports, old] if known else [old]
        scopes = {p: _ws.listener_scope(self._system, p, listeners) for p in ports}
        live_port = next((p for p in ports if scopes[p] == "exposed"),
                         next((p for p in ports if scopes[p] == "loopback"), ports[0]))
        live_scope = scopes[live_port]
        # Does the verified firewall restrict the console's live listener to allowed sources? Then an unauthenticated
        # remote console is yellow and not red; None (not proven) leaves it red.
        contained = (self._listener_restricted(live_port, listeners, fw_status)
                     if live_scope == "exposed" else None)
        view = _ws.monitor_view(self._paths, cfg, live_listener_scope=live_scope,
                                served_via_nginx=served_via_nginx,
                                firewall_contained=contained,
                                applied_console=ac, live_port=live_port, unread=not listeners, unreadable=config.unreadable,
                                known=known)

        # The per-stack web-UI proxies are part of the config nginx loads — show them here too, with
        # the standing warning for any upstream that answers around this proxy.
        proxies = []
        for p in self._stack_web_proxies():
            v = self.stack_web_view(p.page_id, listeners=listeners, fw_status=fw_status,
                                    applied=applied)
            proxies.append({"stack_id": p.page_id, "port": p.swc.port, "mode": p.swc.mode,
                            "scheme": p.swc.scheme, "access_mode": p.swc.access_mode,
                            "upstream": p.upstream_address,
                            "bypassable": bool(v.get("bypassable"))})
        view["stack_proxies"] = proxies
        # monitor_view's warnings are {"level","text"} dicts (the template renders w.level/w.text) —
        # match that shape, or the panel shows an empty flash.
        for pr in proxies:
            if pr["bypassable"]:
                view.setdefault("warnings", []).append({
                    "level": "danger",
                    "text": (f"{pr['stack_id']}: its own port on {pr['upstream']} is listening on "
                             "all interfaces — reachable directly, bypassing this proxy's "
                             "authentication. Firewall it or accept the exposure.")})
        return ActionResult(True, "webserver monitor", data=view)

    def _listeners(self, listeners=None):
        """The caller's shared `tcp_listeners()` snapshot, else one read now; [] when /proc cannot be read."""
        if listeners is not None:
            return listeners
        try:
            return self._system.procfs.tcp_listeners()
        except Exception:
            return []

    def _listener_restricted(self, port, listeners=None, fw_status=None):
        """True when the verified firewall restricts the live listener on `port` to allowed sources, else None: a proven
        restriction may soften a pill, `denied`, `open` and `unknown` leave it alone here."""
        try:
            scopes = self.listener_scopes(int(port), self._listeners(listeners))
            return True if self.firewall_containment(scopes, fw_status) == "restricted" else None
        except Exception:
            return None

    def _upstream_bypassable(self, port, listeners=None, fw_status=None) -> bool:
        """Can a stack's own upstream port be reached around its proxy?

        Bound beyond loopback is not enough: an endpoint that the verified firewall drops is bound wide and still not
        reachable. So only `denied` says no. `restricted` says yes, for the allowed sources; `open` and `unknown` prove
        nothing and say yes. On loopback or without a listener there is nothing to bypass."""
        try:
            if not port:
                return False
            scopes = self.listener_scopes(int(port), self._listeners(listeners))
            if not scopes or all(self.scope_is_loopback(s) for s in scopes):
                return False
            return self.firewall_containment(scopes, fw_status) != "denied"
        except Exception:
            return True                     # cannot prove containment -> keep the warning

    def _ws_verify(self, cfg, proxies, *, probe_console: bool = False, console_serving: bool = False) -> dict:
        """This mixin's one call of `webserver.verify()`: it passes the firewall-aware bypass test. A verify does not
        advance the recorded applied policy; `_record_applied` does that."""
        return _ws.verify(self._system, self._paths, cfg, proxies, probe_console=probe_console,
                          bypassable=self._upstream_bypassable, console_serving=console_serving)

    def _record_applied(self, before, conf: str, policy) -> None:
        """Store the policy as the one nginx runs. Call it only once the config is promoted, nginx reloaded or
        (re)started, and the listeners match. A record that cannot be written does not fail the apply.

        nginx's config file must still be `conf`, the one this Apply made. When another Apply replaced it meanwhile, or
        it cannot be read, `before`, the record from before this Apply, goes, and one that is newer stays."""
        try:
            with _ws.live_lock(self._paths):
                try:
                    ours = _ws.live_config(self._paths) == conf
                except (OSError, ValueError, PathContainmentError):
                    ours = False
                if ours:
                    _ws.record_applied(self._paths, policy)
                elif _ws.read_applied(self._paths) == before:
                    _ws.drop_applied(self._paths)
        except Exception:
            pass

    # ---- Apply deferred by the firewall gate ---------------------------------------------------
    # The gate defers an Apply that the operator already confirmed, and a loopback-only start of nginx leaves one too
    # (`_ws_reopens`). The marker records it, so that the watchdog can run it once the firewall covers what nginx binds.
    # It goes as soon as the gate lets an apply run, whatever comes of it: a failed one is not retried in the background.
    # An apply refused for a port in use drops it too, before the gate is asked.
    # It names the policy whose Apply was deferred: a save made meanwhile needs its own Apply.

    def _ws_apply_pending_path(self):
        return self._paths.under("state", "webserver-apply-pending.json")

    def webserver_apply_pending(self) -> bool:
        """Is an Apply that the firewall gate deferred still waiting?"""
        try:
            return self._ws_apply_pending_path().is_file()
        except (OSError, PathContainmentError):
            return False

    def _ws_policy(self, proxies, config) -> dict:
        """What an Apply of `proxies` and `config` activates, in the form of the applied snapshot, plus `saved`: the
        settings of every saved page, its radio on or off."""
        return {**_ws.applied_snapshot_of(config.webserver, proxies),
                "saved": [_ws.page_policy(c) for c in config.stackweb.values() if c.enabled]}

    def _ws_confirmed(self, policy) -> bool:
        """May an Apply of `policy` run by itself (`proxy_rerender.confirmed`)? The evidence is the applied record or an
        Apply that the firewall gate deferred."""
        return any(proxy_rerender.confirmed(policy, old)
                   for old in (_ws.read_applied(self._paths), self._ws_apply_pending_policy()))

    def _ws_apply_pending_set(self, policy) -> bool:
        """Leave the deferred Apply of `policy`. False: it could not be written, so nothing completes it."""
        try:
            runtime_fs.atomic_write(self._paths, self._ws_apply_pending_path(),
                                    json.dumps({"policy": policy}), 0o600)
        except (OSError, PathContainmentError):
            return False
        return True

    def _ws_reopens(self, config) -> bool:
        """After a loopback-only start: leave a deferred Apply of the saved settings, for the maintenance pass to complete
        once the firewall is verified, when an Apply may run by itself. Whether it will."""
        policy = self._ws_policy(self._stack_web_proxies(config), config)
        return self._ws_confirmed(policy) and self._ws_apply_pending_set(policy)

    def _ws_apply_pending_policy(self) -> dict | None:
        """The deferred policy, or None when the marker is missing or unreadable."""

        try:
            rec = json.loads(runtime_fs.read_text_regular(
                self._paths, self._ws_apply_pending_path(), max_bytes=1 << 16) or "")
        except (OSError, ValueError, PathContainmentError):
            return None
        return rec.get("policy") if isinstance(rec, dict) else None

    def _ws_apply_pending_clear(self) -> None:
        try:
            self._ws_apply_pending_path().unlink(missing_ok=True)
        except OSError:
            pass

    @invalidates_snapshot
    def webserver_apply_complete_pending(self):
        """The watchdog's completion of a deferred Apply: once the firewall gate allows it (`_fw_nginx_decision`), run
        the apply the operator confirmed and return its result. None: nothing waits, the firewall is not ready, or a
        setting was saved since; then the marker goes and that policy waits for its own Apply."""
        if not self.webserver_apply_pending():
            return None
        config = self.config().strict()               # the defaults would look like a newer save and drop the marker
        proxies = self._stack_web_proxies(config)
        if not self._ws_confirmed(self._ws_policy(proxies, config)):
            self._ws_apply_pending_clear()
            return None
        if self._fw_nginx_decision():                  # the firewall does not cover it yet
            return None
        return self.webserver_apply(automatic=True)

    @invalidates_snapshot
    def webserver_verify(self, *, console_serving: bool = False) -> ActionResult:
        """Verify on request and store the evidence (`webserver.verify`). It checks the config an Apply would promote,
        so the stack proxies are included."""
        ev = self._ws_verify(self.config().webserver, self._stack_web_proxies(),
                             probe_console=True, console_serving=console_serving)
        failed = [k for k, v in ev["checks"].items() if v == "failed"]
        ok = not failed
        summary = "webserver verified" if ok else f"verification found issues: {', '.join(failed)}"
        if "server_chain" in failed:
            # The actual reason, and a way out only where one exists (tls-renew writes, apply serves).
            why = ev["checks"].get("server_chain_reason", "")
            summary += f" — server certificate chain: {why}"
            if why == _pki.CHAIN_NOT_ISSUED:
                summary += "; run `lhpc webserver tls-renew`, then `lhpc webserver apply` to serve it"
        details = []
        if ev["checks"].get("pki_provisional") == "yes":
            details.append("  NOTE: the PKI was created without a verified clock; the running console re-dates "
                           "the server certificate and CRL once the clock is verified — see `lhpc doctor`")
        for sid in ev["checks"].get("upstream_bypass_stacks", []):
            details.append(f"  WARNING: {sid}'s upstream port is listening on all interfaces — "
                           "reachable directly, bypassing this proxy's authentication.")
        return ActionResult(ok, summary, details=details, data=ev)

    @invalidates_snapshot
    def webserver_init(self, *, dns_sans=None, ip_sans=None, confirm=False) -> ActionResult:
        """First setup: both CAs, the server certificate and an empty CRL. With a CA already there it needs `confirm`:
        new CAs make every issued certificate invalid.

        Not clock-gated: firstboot runs it before the console exists, on a box that may have no RTC, NTP or GPS fix, so
        a refusal would leave it without a console. Under an unverified clock the material gets the fixed window
        (pki.PROVISIONAL_VALIDITY), and a marker is written before the first PKI file; the watchdog re-dates the server
        certificate and the CRL once the clock is verified. The clock is judged once: one that gets verified halfway
        must not leave a half-provisional PKI."""
        st = _pki.pki_status(self._paths)
        if (st["server_ca"].get("present") or st["client_ca"].get("present")) and not confirm:
            return ActionResult(False, "PKI already exists — recreating the CAs is DESTRUCTIVE "
                                "(invalidates all issued client/server certificates). Confirm to "
                                "proceed.", next_commands=["lhpc webserver init --confirm-recreate"])
        try:
            with self._pki_lock("init"):
                # Re-check under the lock: two fresh inits can both pass the no-PKI check above,
                # and the second would otherwise wait, then run force=True over the CAs the
                # first just created -- a destructive recreate nobody confirmed.
                st = _pki.pki_status(self._paths)
                if (st["server_ca"].get("present") or st["client_ca"].get("present")) and not confirm:
                    return ActionResult(False, "PKI already exists (created concurrently) — "
                                        "recreating the CAs is DESTRUCTIVE. Confirm to proceed.",
                                        next_commands=["lhpc webserver init --confirm-recreate"])
                # Save the names first: the trusted-host check and `tls-renew` use the saved ones. Under the lock and after the
                # re-check, as a refused init must leave the config as it was. A save that fails stops here, before any PKI file.
                try:
                    with _config.config_lock(self._paths):      # names saved by another request meanwhile stay
                        self._invalidate_config()
                        cfg = self.config().webserver
                        dns = list(cfg.dns_sans if dns_sans is None else dns_sans)
                        ips = list(cfg.ip_sans if ip_sans is None else ip_sans)
                        if not dns and not ips:
                            dns, ips = ["localhost"], ["127.0.0.1"]     # the advertised https://127.0.0.1:8443/
                        _config.save_webserver_config(self._paths, dns_sans=dns, ip_sans=ips, hold_lock=False)
                except Exception as exc:
                    return ActionResult(False, f"webserver init aborted — could not persist SANs to config ({exc}); no PKI was created or replaced")
                self._invalidate_config()
                clock_ok, _why = clock_verified()
                validity = None if clock_ok else _pki.PROVISIONAL_VALIDITY
                if not clock_ok:
                    # No record, no material: what is not marked provisional would not be re-dated.
                    try:
                        _pki.mark_provisional(self._paths)
                    except Exception as exc:
                        return ActionResult(False, "webserver init aborted — could not record "
                                            f"the unverified clock ({exc}); no PKI was created "
                                            "or replaced")
                _pki.init_server_ca(self._paths, force=True, validity=validity)
                _pki.init_client_ca(self._paths, force=True, validity=validity, box=self.box_name())
                _pki.issue_server_cert(self._paths, dns_sans=dns, ip_sans=ips,
                                       days=cfg.server_cert_days, validity=validity)
                _pki.reset_client_state(self._paths, validity=validity)     # new client CA
                if clock_ok:
                    _pki.clear_provisional(self._paths)   # a verified re-init supersedes a marker
        except ResourceBusy as exc:
            return self._pki_busy(exc)
        except (_pki.PKIError, PathContainmentError, OSError) as exc:
            return ActionResult(False, f"webserver init failed: {exc}")
        if not clock_ok:
            return ActionResult(True, "webserver PKI initialized (two CAs + server cert + CRL) "
                                "with a provisional date: the clock is not verified; the console "
                                "re-dates the server certificate and CRL once it is",
                                next_commands=["lhpc webserver verify", "lhpc webserver apply", "lhpc doctor"])
        return ActionResult(True, "webserver PKI initialized (two CAs + server cert + CRL)",
                            next_commands=["lhpc webserver verify", "lhpc webserver apply"])

    # ---- one lock for the PKI writers --------------------------------------------------------
    # The watchdog rebuilds the CRL from a background thread: without a lock it could overwrite a revocation committed
    # meanwhile with the index and CRL it had loaded before. The lock goes around the whole service call; pki.py takes
    # none, so `reissue` (revoke + issue) cannot block itself. Busy: an operator is told, the watchdog skips the pass.
    def _pki_lock(self, operation: str, target: str = ""):
        return reslock.operation_lock(self._paths, "pki", operation, target)

    @staticmethod
    def _pki_busy(exc) -> ActionResult:
        holder = getattr(exc, "holder", None) or {}
        what = holder.get("operation") or "another PKI operation"
        return ActionResult(False, f"PKI operation busy — {what} is in progress; retry shortly")

    # ---- replacing the installed certificate ---------------------------------------------------
    def _replacement_for(self, ip: str, target_dns, target_ips, *, any_name: bool = False):
        """(state, Replacement or None, reason) for the installed `server.crt`:
            "absent"     no certificate yet: a first issuance replaces nothing;
            "unreadable" it does not read: the caller refuses;
            "covered"    no replacement is due (the Replacement still has the installed names);
            "due"        a replacement is due.
        Due = it lacks the LAN address `ip`, or, with `any_name` (the WLAN join), any of the target's names."""
        state, val = _pki.server_cert_names(self._paths)
        if state == "absent":
            return "absent", None, ""
        if state == "unreadable":
            return "unreadable", None, val
        dns, ips, fp = val
        old, new = _san_names(dns, ips), _san_names(target_dns, target_ips)
        due = bool(set(new) - set(old)) if any_name else bool(ip) and ip not in ips
        return ("due" if due else "covered"), Replacement(fp, old, new), ""

    def _installed_names(self) -> tuple:
        """(dns, ips) of the installed certificate, or ((), ()) when it is absent or unreadable."""
        state, val = _pki.server_cert_names(self._paths)
        return (tuple(val[0]), tuple(val[1])) if state == "names" else ((), ())

    def _exposure_target(self, cfg, ip: str, submitted=None) -> tuple:
        """(dns, ips) the certificate must carry. The Settings Apply passes the submitted lists: a name removed there
        stays removed. CLI expose and the WLAN join submit none, so no name is dropped: the saved ones plus the
        installed ones. The LAN address is added either way."""
        if submitted is not None:
            dns, ips = submitted
        else:
            idns, iips = self._installed_names()
            dns, ips = (*cfg.dns_sans, *idns), (*cfg.ip_sans, *iips)
        return (tuple(dict.fromkeys(d for d in dns if d)),
                tuple(dict.fromkeys(i for i in (*ips, ip) if i)))

    def _reissue_trigger_ips(self, config_ips) -> tuple:
        """The IP names that decide whether an exposure reissues: the installed certificate's when it reads, else
        `config_ips`."""
        state, val = _pki.server_cert_names(self._paths)
        return tuple(val[1]) if state == "names" else tuple(config_ips or ())

    @staticmethod
    def _replacement_preview(rep: Replacement, what: str) -> ActionResult:
        """A due replacement without consent: NOTHING was written; the consent is bound to `digest`."""
        return ActionResult(False, f"{what} REPLACES the server certificate — nothing was saved yet",
                            details=[f"  {rep.sentence()}"],
                            data={"reason": "certificate-replacement", "replacement": rep.as_dict()})

    @staticmethod
    def _unreadable_refusal(why: str) -> ActionResult:
        return ActionResult(False, f"{CERT_UNREADABLE} — nothing was saved",
                            details=[f"  {why}", "  the way out: lhpc webserver tls-renew"],
                            next_commands=["lhpc webserver tls-renew"])

    # ---- exposure: gate the certificate, not the exposure ------------------------------------
    def _exposure_reissue_decision(self, target_ip_sans, accept_unverified: bool):
        """(ip, refusal or None), before any config write: this host's LAN address, and whether the clock refuses the
        reissue that exposing needs.

            the address is in `target_ip_sans`, or none was found -> no gate
            it is missing, the PKI is provisional -> no gate here: `_expose_add_san_and_reissue` picks the dates
            it is missing otherwise               -> the clock gate

        Hand this same `ip` to `_expose_add_san_and_reissue`: on a box with several addresses a second look could find
        another one than the gate judged."""
        ip = _ws.local_ip()
        if not ip or ip in set(target_ip_sans or ()):
            return ip, None
        if _pki.provisional_pending(self._paths):
            return ip, None
        return ip, self._clock_gate("expose this box remotely (it reissues the server "
                                    "certificate)", accept_unverified)

    @invalidates_snapshot
    def webserver_configure(self, *, confirm_public=False, **fields) -> ActionResult:
        """Save the given settings (`lhpc webserver configure`). A save that opens the console beyond this box without
        client authentication needs `confirm_public`; without it nothing is saved."""
        try:
            with _config.config_lock(self._paths):         # the check and the save see the same settings
                self._invalidate_config()
                saved = self.config().webserver
                wanted = _dc.replace(saved, **{k: v for k, v in fields.items() if v is not None})
                if _ws.open_without_auth(wanted) and not _ws.open_without_auth(saved) and not confirm_public:
                    missing = self._exposure_missing(_ws.plan_exposure(wanted), confirm=True, confirm_public=False,
                                                     cidr_flag="")
                    return ActionResult(False, "cannot open the console without client authentication — unmet "
                                        "requirement(s):", details=[f"  - {m}" for m in missing])
                _config.save_webserver_config(self._paths, hold_lock=False, **fields)
        except _SAVE_ERRORS as exc:
            return _not_saved("webserver config", exc)
        self._invalidate_config()
        return ActionResult(True, "webserver configuration saved (desired; run apply, then verify)",
                            next_commands=["lhpc webserver apply", "lhpc webserver verify"])

    @invalidates_snapshot
    def webserver_configure_apply(self, *, bind=None, port=None, scheme=None, access_mode=None,
                                  dns_sans=None, ip_sans=None, allowed_cidrs=None,
                                  confirm=False, confirm_public=False,
                                  accept_unverified: bool = False,
                                  replace_digest: str | None = None, restart_later: bool = False) -> ActionResult:
        """The console's Settings "Apply": save the fields and activate them. `remote_exposed` follows `bind`. A remote
        bind needs `confirm`, and `confirm_public` too for a public range, no client authentication or http; replacing
        the installed certificate needs that replacement's `replace_digest`. Without them nothing is saved. Else the
        fields are saved, a remote bind gets its certificate step (`_expose_add_san_and_reissue`), and
        `webserver_apply` runs."""
        cur = self.config().webserver
        e_bind = cur.bind if bind is None else bind
        try:
            e_port = cur.port if port is None else int(port)
        except ValueError:
            return ActionResult(False, f"invalid webserver config: port {port!r} is not a number")
        e_scheme = cur.scheme if scheme is None else scheme
        e_access = cur.access_mode if access_mode is None else access_mode
        e_cidrs = tuple(cur.allowed_cidrs) if allowed_cidrs is None else tuple(allowed_cidrs)
        e_dns = tuple(cur.dns_sans) if dns_sans is None else tuple(dns_sans)
        e_ip = tuple(cur.ip_sans) if ip_sans is None else tuple(ip_sans)
        remote = not _ws._is_loopback_bind(e_bind)          # remote_exposed follows the bind
        probe = WebserverConfig(bind=e_bind, port=e_port, scheme=e_scheme, access_mode=e_access,
                                remote_exposed=remote, allowed_cidrs=e_cidrs,
                                dns_sans=e_dns, ip_sans=e_ip)
        plan = _ws.plan_exposure(probe)
        if plan["problems"]:
            return ActionResult(False, "cannot apply webserver configuration", details=plan["problems"])
        if plan["remote"]:
            if plan["danger"] == "elevated" and not confirm_public:
                what = ("a public source range (0.0.0.0/0)" if plan["public"]
                        else "no client authentication" if plan.get("no_auth")
                        else "an unencrypted (http) listener")
                return ActionResult(False, f"remote exposure with {what} needs elevated confirmation",
                                    details=["re-run with the elevated confirmation to proceed"])
            if not confirm:
                return ActionResult(False, "remote exposure needs explicit confirmation",
                                    details=["re-run with confirmation to proceed"])
        # A remote Apply may reissue the server certificate, which dates PKI material. The gate runs before the config
        # write: a saved exposure whose certificate was refused is a half-applied change.
        lan_ip, state, rep = "", "absent", None
        if remote:
            lan_ip, refused = self._exposure_reissue_decision(self._reissue_trigger_ips(e_ip),
                                                              accept_unverified)
            if refused is not None:
                return refused
            if lan_ip:
                state, rep, why = self._replacement_for(lan_ip, e_dns, (*e_ip, lan_ip))
                if state == "unreadable":
                    return self._unreadable_refusal(why)
        fields = {"bind": e_bind, "port": e_port, "scheme": e_scheme, "access_mode": e_access,
                  "remote_exposed": remote, "allowed_cidrs": list(e_cidrs), "dns_sans": list(e_dns),
                  "ip_sans": list(e_ip)}
        if state == "due":
            if replace_digest != rep.digest:
                return self._replacement_preview(rep, "Applying")
            go_on, san_notes = self._expose_add_san_and_reissue(
                lan_ip, accept_unverified, submitted=(e_dns, e_ip), expected_digest=rep.digest,
                save=fields)
            if not go_on:
                return ActionResult(False, san_notes[0].strip(), details=san_notes[1:])
        else:
            try:
                _config.save_webserver_config(self._paths, **fields)
            except _SAVE_ERRORS as exc:
                return _not_saved("webserver config", exc)
            self._invalidate_config()
            san_notes = (self._expose_add_san_and_reissue(lan_ip, accept_unverified,
                                                          submitted=(e_dns, e_ip))[1]
                         if remote else [])
        return self._apply_saved(lambda ar: ActionResult(ar.ok, ar.summary, details=[*san_notes, *ar.details],
                                                         next_commands=ar.next_commands, data=ar.data), restart_later)

    # ---- per-stack web-UI reverse proxies -------------------------------------------------

    def stack_web_pages(self, stack_id: str) -> tuple:
        """The stack's proxied web pages (`model.web_pages`); empty without a web UI.

        A page exists while the stack is stopped and in every MeshCore mode, so its proxy can be configured before the
        mode is switched; until the upstream runs nginx answers 502. `page_mode_note` says when the mode does not serve
        it."""
        s = self.stack(stack_id)
        return tuple(web_pages(s, paths=self._paths)) if s is not None else ()

    def page_mode_note(self, page) -> str:
        """One sentence when the page's upstream does not run in the saved MeshCore mode, else ""."""
        if page.stack_id != _mm.STACK_ID:
            return ""
        comp = self.stack(page.stack_id).component(page.component_id)

        def served(mode: str) -> bool:
            if page.component_id in _mm.CLIENT_IDS:
                return _mm.clients_available(mode)              # the Web UI needs the Companion
            return any(e.address == page.address for e in instances.endpoints_for(_mm.expected_endpoints(comp, mode), inst))

        rid = page.page_id.partition("@")[2]                     # the page's radio: its own addresses and mode
        inst = (instances.copy_of(self, _mm.STACK_ID, rid)[0] or commands.Instance(rid)) if rid else None
        mode = self.meshcore_mode_display(inst)
        if not mode or served(mode):
            return ""
        modes = " and ".join(m for m in _mm.MODES if served(m))
        return (f"Not served in the current mode ({mode}): this upstream runs in the {modes} "
                f"modes — change it in the stack's Settings (Mode), then restart the stack.")

    def web_pages(self) -> list:
        """Every proxied page on the box in manifest order, which the nginx blocks and the applied snapshot keep.
        Default ports go by another order, `_page_positions`."""
        return [p for s in self.stacks() for p in self.stack_web_pages(s.id)]

    def _page_positions(self, pages=None) -> list:
        """Page ids in the order in which `_stack_webs_candidates` gives out default ports: radio by radio, in each the
        stacks' first pages before any further ones, then by id. A port given to an earlier page is taken for the later
        ones."""
        def at(p):                               # (radio number, further page, id); no radio = 0
            rid = p.page_id.partition("@")[2]
            return commands.rid_number(rid) if rid else 0, not p.primary, p.page_id
        return [p.page_id for p in sorted(self.web_pages() if pages is None else pages, key=at)]

    def web_page(self, page_id: str):
        """The page that the id names (`<page>@<rid>`), or None."""
        return next((p for p in self.web_pages() if p.page_id == page_id), None)

    def stack_web_eligible(self) -> list:
        """Page ids that can be proxied (derived from the manifest, never hardcoded), in
        manifest order."""
        return [p.page_id for p in self.web_pages()]

    def _page_keys(self, page, saved=None) -> list:
        """The ids `page` has saved settings under, the one in use first; its own id when nothing is saved. A stack with
        fixed ports has one page for whichever radio it runs on, so the settings saved under any radio are that page's:
        enabled ones first, then the lowest radio. `saved`: the settings to look in, else those of `config()`."""
        if not instances.fixed_ports_only(self.stack(page.stack_id)):
            return [page.page_id]
        saved = self.config().stackweb if saved is None else saved
        found = [(not c.enabled, commands.rid_number(rid), key) for key, c in saved.items()
                 for base, _, rid in [key.partition("@")] if base == page.page_id.partition("@")[0] and commands.is_rid(rid)]
        return [key for *_, key in sorted(found)] or [page.page_id]

    def _page_settings(self, page):
        """The page's saved settings (`_page_keys`), or None."""
        return self.config().stackweb.get(self._page_keys(page)[0])

    def _stack_web_proxies(self, config=None) -> list:
        """The `StackWebProxy` list for nginx rendering — only pages with a port set (enabled),
        in manifest order. `config`: the caller's, so that it goes on with the settings it has read."""
        out, saved = [], (config or self.config()).stackweb
        for p in self.web_pages():
            swc = saved.get(self._page_keys(p, saved)[0])
            if swc is not None and swc.enabled:
                out.append(_ws.StackWebProxy(swc, p.address, p.scheme, p.deny_paths, p.deny_notice, p.page_id))
        return out

    def _stack_listen_scope(self, swc, listeners=None) -> str:
        """Where a proxy's own nginx port listens now, from /proc: "exposed" (beyond loopback), "loopback", or "absent"
        (not proxied, not applied, or nginx down).

        It can differ from the saved `mode`: after a save without Apply the old listener is still there, and the pages
        must show what a browser can reach."""
        if swc is None or not getattr(swc, "enabled", False) or not getattr(swc, "port", 0):
            return "absent"
        return _ws.listener_scope(self._system, swc.port, listeners)

    def ui_credentials_list(self, stack_id: str, inst=None) -> list:
        """`ui_credentials` of every component of the stack with a password file, each with the component's name: the
        stack's Password sections. They do not depend on web pages: a backend that holds the login of another
        component's UI has its section too. The MeshCom stack gets a row for its HMAC password
        (`config/secrets/xr_pw`), which is changed through the HMAC actions and not by editing the file: the firmware
        takes it in at build."""
        st = self.stack(stack_id)
        out = []
        for c in (st.components if st else ()):
            creds = self.ui_credentials(stack_id, c.id, inst) if c.ui_password_file else {}
            if creds:                                   # {} = no login in the current mode
                out.append({"component_id": c.id, "name": c.name, "instance": f"{stack_id}@{inst.rid}" if inst and inst.rid else "", **creds})
        hmac_on = self.hmac_status(stack_id)
        if hmac_on is not None:
            comp = self._hmac_component(stack_id)
            row = {"component_id": comp.id, "name": comp.name, "hmac": True, "enabled": hmac_on,
                   "user": "(HMAC)", "path": "", "exists": False, "value": None, "reason": "",
                   "edit_command": "", "note": ""}
            if hmac_on:
                path, exists, value, reason = self._read_stored_password(
                    ("config", "secrets", "xr_pw"))
                row.update(path=str(path) if path else "", exists=exists, value=value,
                           reason=reason)
            else:
                # A binary-installed stack cannot enable HMAC (the published firmware is built
                # with an empty password): say THAT, not "Enable it first".
                row["reason"] = self.hmac_binary_block(stack_id)
            out.append(row)
        return out

    # What reading a stored password can raise. The exception's text is not shown: it could hold a path or a value.
    _PW_READ_ERRORS = (OSError, PathContainmentError, ValueError, UnicodeError)

    def _read_stored_password(self, parts, normalize=None):
        """Read a stored password file -> (path, exists, value, reason).

        `Paths.under` keeps the path inside the runtime root. The file must be a regular one, not a link, without rights
        for group or others, at most 4 KiB and UTF-8. The value is its first line, stripped and run through `normalize`
        (the openHop rule for the repeater password). Anything else gives the value None and a reason; a missing file
        has none."""

        try:
            path = self._paths.under(*parts)
        except (PathContainmentError, ValueError):
            return None, False, None, "the stored password file lies outside the runtime root"
        st = runtime_fs.stat_leaf_nofollow(self._paths, path)
        if st is None:
            return path, False, None, ""
        if not stat.S_ISREG(st.st_mode):
            return path, True, None, "the stored password file is not a regular file"
        if st.st_mode & 0o077:
            return path, True, None, ("the stored password file is readable by others "
                                      f"({st.st_mode & 0o777:#o}) — chmod 600 it")
        try:
            text = runtime_fs.read_text_regular(self._paths, path, max_bytes=4096)
        except self._PW_READ_ERRORS:
            return path, True, None, "the stored password file could not be read"
        if "\ufffd" in text:                          # undecodable bytes (decoded with 'replace')
            return path, True, None, "the stored password file is not UTF-8 text"
        first = text.splitlines()[0].strip() if text.strip() else ""
        if normalize is not None:
            first = normalize(first)
        if not first:
            return path, True, None, "the stored password file holds no usable password"
        return path, True, first, ""

    def ui_credentials(self, stack_id: str, component_id: str = "", inst=None) -> dict:
        """A stack's web-UI login for its page. The page shows the stored password; the value must not go into a marker,
        a log, a flash, an ActionResult or a JSON API.

        `user`, `path`, `exists`, `value` (None when there is none to show), `reason` (why; "" while the file is
        missing), `edit_command` (for the operator to run on the box) and the component's `note`; {} when no component
        declares a login. With `component_id` that component's file alone counts: a proxied page must show the login of
        the component behind it, not a sibling's."""

        st = self.stack(stack_id)
        inst = instances.store_inst(self, stack_id, "", inst) if st else inst      # the instance whose settings count
        for c in (st.components if st else ()):
            if component_id and c.id != component_id:
                continue
            if not c.ui_password_file:
                continue
            if (_oh := _openhop_store.password_view(self, c, inst)) is not None:
                return _oh                                  # openHop's own file
            normalize = _mci.password_normalizer(c.ui_password_file)
            path, exists, value, reason = self._read_stored_password(
                tuple(p for p in (inst.subst(c.ui_password_file_template) if inst and inst.rid and c.ui_password_file_template
                             else c.ui_password_file).split("/") if p), normalize)
            return {"user": c.ui_user or "admin",
                    "path": str(path) if path else "",
                    "exists": exists,
                    "value": value,
                    "reason": reason,
                    "edit_command": ("nano " + shlex.quote(str(path))) if (path and exists) else "",
                    "note": c.ui_password_note}
        return {}

    def _page_live_proxy(self, page, swc, listeners=None, applied=None) -> dict:
        """The live proxy of one page, one rule for its Webserver panel, the Home box and the card's web link. A saved
        port becomes real at Apply, so the applied one is probed too. The proxy is reported while it has a listener:
        `eff` is the saved policy, or the applied record while a disabled proxy still listens. `pending`: a saved mode,
        port or Disable that the live listener does not match yet."""
        listeners = self._listeners(listeners)
        ap = _ws.applied_proxy(_ws.read_applied(self._paths) if applied is None else applied, swc.stack_id,
                               any_radio=instances.fixed_ports_only(self.stack(page.stack_id)))
        listen_scope, live_port = self._stack_listen_scope(swc, listeners), swc.port
        try:
            old_port = int(ap.get("port") or 0)
        except (TypeError, ValueError):
            old_port = 0
        if listen_scope != "exposed" and old_port and old_port != swc.port:
            old_scope = _ws.listener_scope(self._system, old_port, listeners)
            if old_scope != "absent":
                listen_scope, live_port = old_scope, old_port
        live, eff = listen_scope != "absent", swc
        if live and not swc.enabled:
            eff = _dc.replace(swc, mode=ap.get("mode") or swc.mode, port=live_port,
                              scheme=ap.get("scheme") or swc.scheme, access_mode=ap.get("access_mode") or swc.access_mode,
                              allowed_cidrs=tuple(ap.get("allowed_cidrs") or swc.allowed_cidrs))
        pending = (swc.enabled and (listen_scope == "absent" or swc.remote != (listen_scope == "exposed")
                                    or live_port != swc.port)) or (live and not swc.enabled)
        known = "stackweb" not in self.config().unread         # else `swc` is a default: nothing is pending against it
        return {"ap": ap, "listen_scope": listen_scope, "live_port": live_port, "live": live, "eff": eff, "known": known,
                "pending": bool(known and pending), "pending_disable": bool(known and live and not swc.enabled)}

    def stack_web_views(self, stack_id: str, listeners=None, fw_status=None,
                        applied=None) -> list:
        """One `stack_web_view` per proxied page of the stack, in manifest order; [] without a web UI. The listeners and
        the applied snapshot are read once for all pages."""
        pages = self.stack_web_pages(stack_id)
        if not pages:
            return []
        listeners = self._listeners(listeners)
        if applied is None:
            applied = _ws.read_applied(self._paths)
        return [self.stack_web_view(p.page_id, listeners=listeners, fw_status=fw_status,
                                    applied=applied) for p in pages]

    def stack_web_view(self, page_id: str, listeners=None, fw_status=None,
                       applied=None, page=None) -> dict:
        """The Webserver panel of one proxied page, read-only.

        As on the console (`posture_for`), a live listener is coloured by the policy last applied, not by the saved one,
        and after a saved port move the old listener is looked for on the applied port. `listeners`, `fw_status`,
        `applied`: the shared reads of a render. `page`: the caller's, when its radio may no longer be listed."""
        page = page or self.web_page(page_id)
        if page is None:
            return {}
        address, upstream_scheme = page.address, page.scheme
        swc = self._page_settings(page) or StackWebConfig(stack_id=page_id)
        ws, mine = self.config().webserver, self._page_keys(page)
        used = {c.port for sid, c in self.config().stackweb.items()
                if sid not in mine and c.enabled}
        suggested, suggested_note = (swc.port, "") if swc.port else next(     # no saved port: the page's row of the
            ((p, w) for sid, p, _k, w in self._stack_webs_candidates() if sid == page_id), None) or \
            self._default_stack_web_port(page_id)                             # walk the bulk form and Apply use
        try:
            upstream_port = int(str(address).rsplit(":", 1)[1])
        except (IndexError, ValueError):
            upstream_port = 0
        listeners = self._listeners(listeners)
        scope = (_ws.listener_scope(self._system, upstream_port, listeners)
                 if upstream_port else "absent")
        lp = self._page_live_proxy(page, swc, listeners, applied)
        ap, listen_scope, live_port, live, eff = lp["ap"], lp["listen_scope"], lp["live_port"], lp["live"], lp["eff"]
        contained = (self._listener_restricted(live_port, listeners, fw_status)
                     if listen_scope == "exposed" else None)
        # Security: the live listener's applied policy, not a saved one.
        security = _ws.posture_for({"local": swc.mode == "local", "public": _ws.cidr_set_is_public(swc.allowed_cidrs),
                                    "access_mode": swc.access_mode,
                                    "has_cidrs": bool(swc.allowed_cidrs), "scheme": swc.scheme},
                                   ap, listen_scope if listeners else None, firewall_contained=contained)
        shown = eff.enabled
        plan = _ws.plan_stack_exposure(swc, ws.port, used)
        return {
            # The page and the component behind it (`_page_keys`: the ids its policy is saved under).
            "page_id": page_id, "stack": page.stack_id, "component_id": page.component_id,
            "name": page.name, "label": page.label, "primary": page.primary, "rid": page_id.partition("@")[2], "heading": page.heading,
            "mode_note": self.page_mode_note(page),
            "cfg": swc, "saved": swc in self.config().stackweb.values(), "upstream_address": address,
            "upstream_scheme": upstream_scheme, "upstream_port": upstream_port,
            "upstream_scope": scope, "suggested_port": suggested, "suggested_note": suggested_note,
            "modes": STACKWEB_MODES, "access_modes": WEBSERVER_ACCESS_MODES,
            "schemes": WEBSERVER_SCHEMES, "plan": plan,
            # The port that ANSWERS, so a saved-but-unapplied move never advertises a dead URL.
            "urls": _ws.stack_ui_urls(eff, live_port if live else None),
            # Is the raw upstream port genuinely reachable AROUND this proxy? Off-loopback alone
            # is not enough — a deny-default endpoint the VERIFIED firewall drops bypasses nothing.
            "bypassable": self._upstream_bypassable(upstream_port, listeners, fw_status),
            # EFFECTIVE listen scope of the proxy port + whether it disagrees with the desired mode
            # (i.e. an Apply is still pending to make the live listener match the saved intent).
            "listen_scope": listen_scope, "unread": not listeners,
            "live_port": live_port, "live": live,
            "pending": lp["pending"],
            # Saved Disable, listener still up: the truthful state until Apply removes it.
            "pending_disable": lp["pending_disable"],
            # The two summary pills: the security, and what runs.
            # Running: "offline" (the upstream does not listen), "local-only" (it does, nginx does not proxy it) or
            # "proxied".
            "posture": {
                **security,
                "run": "offline" if scope == "absent" else (
                    "local-only" if listen_scope == "absent" else "proxied"),
                "run_level": "off" if scope == "absent" else (
                    "warn" if listen_scope == "absent" else "ok"),
            },
            # The console's warnings, for this proxy. With a live listener `bind` is the applied one: name the socket
            # that exists.
            "warnings": _ws.exposure_warnings(
                remote=eff.remote, access_mode=eff.access_mode, allowed_cidrs=eff.allowed_cidrs,
                bind=(ap.get("bind") if (ap and listen_scope in ("exposed", "loopback"))
                      else ("0.0.0.0" if eff.remote else "127.0.0.1")),
                port=live_port, live_scope=listen_scope if listeners else None, posture=security,
                name=page.label, known=lp["known"]) if shown else [],
        }

    def dashboard_webservers(self, served_via_nginx: bool | None = None,
                             fw_status=None) -> list[dict]:
        """Rows of the home page's webserver box: the console, then each stack's web pages and raw TCP ports. Of a stack
        that is not started only what still listens has a row (`home_rows`). The adapter adds the address the request
        came in on. A page without a proxy has `direct_port` and `direct_scheme`; a `kind="port"` row has `exposure`
        (level and label) and `logs_component` for its log link."""
        try:
            # ONE /proc/net/tcp read for the whole REQUEST (shared with the component pins)
            snap = self._request_memo(("tcp-listeners",), self._system.procfs.tcp_listeners)
        except Exception:
            snap = []
        if fw_status is None:
            try:
                # One firewall read for all rows: firewall_status() re-reads the receipt and re-hashes the intent, which
                # costs on a Zero 2W. The dashboard route hands in its own read.
                fw_status = self.firewall_status()
            except Exception:
                fw_status = None                            # -> containment "unknown", conservative
        # ONE /proc cmdline scan at most, and only if a row actually needs it: `cmdlines()` lists
        # /proc and reads a file per PID, and most rows are fixed-port endpoints that never ask.
        argv_cache: dict = {}

        def _argvs():
            if not argv_cache:
                try:
                    argv_cache.update(self._system.procfs.cmdlines() or {})
                except Exception:
                    pass
                argv_cache.setdefault(-1, [])               # mark as attempted
            return argv_cache
        mon = self.webserver_monitor(served_via_nginx=served_via_nginx,
                                     listeners=snap, fw_status=fw_status).data or {}
        # A console that nothing serves does not count, but only when that is proven: the listeners were read, and this
        # request did not come through nginx.
        scope = mon.get("live_scope")
        # nginx runs but what it was applied with is not known: it may hold a port that nobody looks for.
        unknown = not snap or bool(served_via_nginx and not _ws.read_applied(self._paths))
        rows: list[dict] = [{"kind": "console", "name": "LHPC", "posture": mon.get("posture"),
                             "listen_scope": scope,
                             "in_summary": scope != "absent" or bool(served_via_nginx),
                             "unread": unknown,
                             # After a saved port move the old port, where the listener still is.
                             "port": mon.get("live_port") or mon.get("desired", {}).get("port"),
                             "logs_component": None}]
        by_id = {ss.stack.id: ss for ss in self.build_snapshot().stacks}
        for stk in self.stacks():
            ss = by_id.get(stk.id)
            # A stack with no snapshot entry or no main component reads as not started.
            comps = ss.components if ss is not None else {}
            mst = comps.get(stk.main_component.id) if stk.main_component is not None else None
            started = mst is not None and mst.run_state in UP_STATES   # not started: only what still listens (home_rows)
            insts = instances.running_insts(self, stk.id) if started else None
            configured, evidence = instances.listener_insts(self, stk, insts, started, {lis.port for lis in snap})
            pages = self.stack_web_pages(stk.id)               # one row per proxied page, with its component's state
            stack_rows = [{**self._dashboard_web_row(stk, page, snap, fw_status), "comp_state": cs.run_state.value if cs else ""}
                          for page in pages for cs in [comps.get(page.component_id)]]
            stack_rows += instances.off_list_page_rows(self, stk, configured, stack_rows, snap, fw_status)
            stack_rows += instances.listener_rows(self, stk, comps, snap, fw_status, _argvs, pages, configured, evidence, stack_rows)
            rows.extend(_ws.home_rows(stack_rows, insts, started=started, unread=unknown))
        if unknown:                                            # then no page is proven absent
            rows = [r if r["kind"] == "port" else {**r, "in_summary": True} for r in rows]
        return rows

    @staticmethod
    def _is_raw_endpoint(ep) -> bool:
        """Does this endpoint get its own row for the direct listener?

        Client endpoints with a network address do; the KISS PTY is a device path, not an interface. An http or https
        one does when it declares no authentication to the managed firewall: Meshtastic's :9443 is as directly reachable
        as its :4403 API. Its page row is about the proxy, this row is about the listener itself."""
        if not getattr(ep, "client", False) or ":" not in ep.address:
            return False
        if ep.scheme not in ("http", "https"):
            return True
        meta = getattr(ep, "firewall", None)
        return meta is not None and getattr(meta, "auth", "") == "none"

    def _dashboard_web_row(self, stk, page, listeners=None, fw_status=None) -> dict:
        """The box row of one proxied page: the proxy's port and posture, or without a proxy the direct listen address
        (the adapter adds the host)."""
        v = self.stack_web_view(page.page_id, listeners=listeners, fw_status=fw_status, page=page) or {}
        swc = v.get("cfg")
        enabled = bool(swc and swc.enabled)
        # A listener that still exists after a saved Disable is reported until Apply removes it.
        live = v.get("listen_scope") not in (None, "absent")
        shown = enabled or live
        # The web UI's own port and where it listens. The adapter links to the request host only when it is exposed,
        # else to 127.0.0.1: a loopback-only web UI must not be a dead remote link.
        direct_port = str(v.get("upstream_port") or "")
        direct_scope = v.get("upstream_scope", "absent")
        # The port a browser can reach: after a saved port move without Apply nginx still holds the old one. Without a
        # live listener there is nothing to correct, so the saved port stands.
        listen_scope = v.get("listen_scope") if shown else None
        port = None
        if shown:
            port = (v.get("live_port") or swc.port) if listen_scope != "absent" else swc.port
        return {"kind": "stack", "name": page.label, "sid": stk.id, "pid": page.page_id,
                "anchor": page.anchor, "enabled": enabled, "live": live,
                "rid": page.page_id.partition("@")[2], "cfg": "", "component": page.component_id,
                "pending_disable": bool(v.get("pending_disable")),
                "mode_note": v.get("mode_note", ""),      # "" unless the mode hides the upstream
                "posture": v.get("posture") if shown else None,
                "port": port,
                # The proxy's LIVE listen scope (exposed|loopback|absent) — the adapter links to the
                # proxy socket only where it actually listens, so an enabled-but-local-only or inactive
                # proxy never renders a dead request-host link.
                "listen_scope": listen_scope,
                # A page that nothing serves does not colour the box, when that is proven (dashboard_webservers).
                "in_summary": listen_scope != "absent",
                "direct_port": direct_port, "direct_scheme": page.scheme,
                "direct_scope": direct_scope}

    def _endpoint_bind_host(self, stk_id: str, comp, ep, inst=None) -> str | None:
        """The component's configured bind host, from the endpoint's `bind_param`. Do not look for a `validator="bind"`
        parameter instead: that is the allow-list. KISS has both, `kiss_host` (where it listens) and `kiss_bind` (who
        may connect). None when the endpoint declares no `bind_param` or its value is empty."""
        meta = getattr(ep, "firewall", None)
        name = getattr(meta, "bind_param", "") if meta is not None else ""
        if not name:
            return None
        for kind, params in (("run", comp.run_params),
                             ("file", comp.config_file.params if comp.config_file else ())):
            for p in params:
                if p.name == name:
                    return self._resolved_param_value(stk_id, kind, comp.id, p.name, self._config_band(stk_id, "", inst), inst) or None
        return None

    def _bind_exposure(self, stk_id: str, comp, inst=None) -> tuple[str, str, bool]:
        """(level, label, has an allow-list) from the component's allow-list parameter (`validator="bind"`); the third
        drives the row's log link and restart marker.

        It says who may connect, not where the socket is: a loopback socket is unreachable off-box however broad the
        list is. So the caller combines it with the live listener."""
        for kind, params in (("run", comp.run_params),
                             ("file", comp.config_file.params if comp.config_file else ())):
            for p in params:
                if getattr(p, "validator", "") == "bind":
                    val = self._resolved_param_value(stk_id, kind, comp.id, p.name, self._config_band(stk_id, "", inst), inst)
                    level, label = port_exposure(val)
                    return level, label, True
        return "bad", "public", False

    def _endpoint_live_port(self, comp, ep, pids, get_argvs) -> tuple:
        """(port, verified): the port this endpoint's component listens on.

        With a `port_param` the manifest's port and the saved one are only wanted values: the running process keeps the
        one it was started with. So it is read from the component's live argv, by the RunParam's exact `arg` token
        (`--arg value` or `--arg=value`). Do not search a joined command line: a path or another flag's value would
        match by accident.

        Not verified: the parameter has no `arg`, a live PID's argv does not read, no live PID carries the flag, its
        value is not a number, or live PIDs name different ports. One PID with the flag is enough, a helper beside it
        may lack it. Guessing the saved port would put a firewall verdict on a socket that may not exist.

        Without a `port_param` or a live PID the manifest's port stands."""
        static = ep.address.rsplit(":", 1)[-1] if ":" in ep.address else ep.address
        static_port = int(static) if str(static).isdigit() else None
        meta = getattr(ep, "firewall", None)
        name = getattr(meta, "port_param", "") if meta is not None else ""
        if not name or not pids:
            return static_port, True
        arg = next((p.arg for p in comp.run_params if p.name == name and p.arg), "")
        if not arg:
            return static_port, False       # declared movable, but not observable from argv
        argvs = get_argvs() if callable(get_argvs) else (get_argvs or {})
        found: set = set()
        for pid in pids:
            toks = list(argvs.get(pid) or ())
            if not toks:
                return static_port, False   # a live PID whose argv we cannot read
            for i, t in enumerate(toks):
                if t == arg and i + 1 < len(toks):
                    found.add(toks[i + 1])
                elif t.startswith(arg + "="):
                    found.add(t.split("=", 1)[1])
        if len(found) != 1:
            return static_port, False       # flag absent, or the live PIDs disagree
        val = found.pop()
        return (int(val), True) if val.isdigit() else (static_port, False)

    def _dashboard_port_row(self, stk, comp, ep, listeners=None, fw_status=None, comp_state=None, get_argvs=None, inst=None, pages=()) -> dict:
        """The `kind="port"` box row of one TCP endpoint, whatever its scheme. Its colour is decided here;
        `security_pill` only aggregates the rows.

        1. Which port: `_endpoint_live_port`. An ambiguous one gives `live_scope="unverified"`, not green and not local.
        2. Which scope: the live socket on that port, as the saved config can disagree (Start without saving, an edit by
           hand). A live loopback socket is local however broad the allow-list is.
        3. Which colour: a live listener beyond loopback is red. The verified firewall improves that: `denied` is green
           `blocked by firewall`, `restricted` yellow `LAN`. The saved allow-list does not, as the process keeps its
           start-time one until it restarts; it colours an endpoint without a live listener.
        4. Whose socket: `listeners.port_holder`. A row on another process's socket is `foreign` and reads as
           `listeners.held_by_other` says. `security_pill` skips a port row without `in_summary`."""
        # With an `inst`: its own ports, bind host and processes. Its base ports are the caller's: the saved ones, or the
        # ones a listener was seen on.
        ep = instances.endpoints_for([ep], inst)[0] if inst is not None else ep
        level, label, has_bind = self._bind_exposure(stk.id, comp, inst)
        static = ep.address.rsplit(":", 1)[-1] if ":" in ep.address else ep.address
        live = comp_state is not None and comp_state.run_state in UP_STATES
        pids = instances.instance_pids(self, stk.id, inst, comp.id, get_argvs, comp_state.pids or ()) if live else []
        port, verified = self._endpoint_live_port(comp, ep, pids, get_argvs)

        holder = own_bind = ""                       # own_bind: the stack's own bind beyond loopback, in words
        bind_host = self._endpoint_bind_host(stk.id, comp, ep, inst)
        if bind_host is not None and not self.scope_is_loopback({"addr": str(bind_host).strip()}):
            # Configured non-loopback (or unparseable/`::`): never presented as local, even while it is down.
            own_bind = "LAN" if level == "ok" else label

        def row(port_shown, live_scope, level, label, warn_reason, hint=""):
            in_summary = live_scope != "absent"
            if holder == "other":
                hint, warn_reason, (level, label, in_summary) = "port-foreign", "foreign", _listener_inv.held_by_other(level, own_bind)
            return {"kind": "port", **_ws.raw_link(stk, comp, inst, pages), "sid": stk.id, "port": str(port_shown),
                    **_ws.bind_fields(self.listener_scopes(port, listeners), live_scope in ("loopback", "exposed")),
                    "scheme": ep.scheme or "tcp", "live_scope": live_scope,
                    "exposure": {"level": level, "label": label},
                    "warn_reason": warn_reason, "in_summary": in_summary, "hint": hint,
                    "foreign": holder == "other", "owner_unknown": holder == "unknown",
                    "restart_required": bool(self.restart_required(stk.id)) if has_bind else False,
                    "has_bind": has_bind, "logs_component": comp.id if has_bind else None}

        if not verified:
            # A RUNNING component whose live port cannot be pinned down. This is NOT "absent" —
            # something IS listening somewhere — and it is not safe either. Say so.
            return row(static, "unverified", "warn", "unverified", "review", "port-unpinned")

        scopes = self.listener_scopes(port, listeners) if port else []
        if not scopes:
            # Nothing listens on it: the row shows the saved settings.
            if level == "ok" and own_bind:
                level, label = "warn", own_bind
            return row(port or static, "absent", level, label, "")
        holder = _listener_inv.port_holder(self, port, listeners, get_argvs)
        if all(self.scope_is_loopback(s) for s in scopes):
            return row(port, "loopback", "ok", "local", "")
        # Live beyond loopback: the firewall decides the colour.
        verdict = self.firewall_containment(scopes, fw_status)
        if verdict == "denied":
            return row(port, "exposed", "ok", "blocked by firewall", "")
        if verdict == "restricted":
            return row(port, "exposed", "warn", "LAN", "restricted_noauth", "port-lan")
        if firewall.firewall_verified(fw_status):
            return row(port, "exposed", "bad", "public", "review", "port-open")
        return row(port, "exposed", "bad", "public · firewall not verified", "review", "port-unverified")

    def _owner_map(self) -> dict:
        """listeners.owner_map, once per request (a config write clears it, `_request_memo`)."""
        return self._request_memo(("owner-map",), lambda: _listener_inv.owner_map(self))

    def _owners_unknown(self) -> str:
        """"" when every port owner is known, else why not: a config file the map reads does not read (named)."""
        try:
            self._owner_map()
        except ConfigError as exc:
            return f"the stack listeners are unknown: {exc}"
        return ""

    def _default_stack_web_port(self, page_id: str, extra_taken=()) -> tuple:
        """(port, why): an unsaved page's default proxy port (PAGE_PORT_BASE above; no radio counts as r1), or the next
        free port above it when it is taken: by a listener, the console or a saved page (`_owner_map`), or by a port
        already given out (`extra_taken`). (None, why) for a kind without an index, a radio above r64 or no free port.
        Nothing is written here."""
        kind, _, rid = page_id.partition("@")
        if kind not in PAGE_KINDS:
            return None, f"{page_id}: page kind {kind!r} has no default port"
        try:
            derived = commands.rid_port(PAGE_PORT_BASE + PAGE_KINDS.index(kind), rid)
        except commands.CommandError as exc:
            return None, f"{page_id}: {exc}"
        if why := self._owners_unknown():
            return None, f"{page_id}: {why}"
        port = _listener_inv.free_port(self._owner_map(), derived, extra_taken)
        return (port, "") if port else (None, f"{page_id}: no free port at or above {derived}")

    def _page_ports(self) -> dict:
        """{page_id: port} of the walk (`_stack_webs_candidates`), for the page ports the firewall opens ahead
        (`_fw_proxy_ingress`). A page without a port has no entry."""
        return {sid: port for sid, port, _keeps, _why in self._stack_webs_candidates() if port}

    @staticmethod
    def _exposure_missing(plan, *, confirm, confirm_public, cidr_flag) -> list:
        """Every unmet requirement of an exposure in one list, so that one refusal names them all: the plan's problems
        (with the flag for a missing CIDR) and the confirmation it needs. `enable-remote-danger` is for a public range,
        no client authentication or remote http, `enable-remote` for the rest."""
        missing = []
        for p in plan["problems"]:
            missing.append(f"{p}: {cidr_flag}" if "source CIDR" in p else p)
        if plan["remote"]:
            if plan["danger"] == "elevated":
                if not confirm_public:
                    what = ("a public source range (0.0.0.0/0)" if plan["public"]
                            else "no client authentication" if plan["no_auth"]
                            else "an unencrypted (http) listener")
                    missing.append(f"elevated confirmation required ({what}): "
                                   "--confirm-phrase enable-remote-danger")
                    if plan["no_auth"]:
                        # Name the safer way too: the operator usually wants the listener authenticated, not the warning
                        # waived.
                        missing.append("or keep the client-certificate requirement instead: "
                                       "--auth local-open-remote-auth")
            elif not confirm:
                missing.append("confirmation required: --confirm-phrase enable-remote")
        return missing

    def _stack_web_saved_details(self, page_id: str, saved) -> list:
        """The lines shown after a page's proxy was saved: the warning when its upstream is reachable around the proxy,
        the proxy's URLs and whom it lets in. The single and the bulk save share them."""
        details: list = []
        view = self.stack_web_view(page_id)
        if view.get("bypassable"):
            details.append(
                f"  WARNING: {page_id}'s upstream port {view['upstream_port']} is listening on all "
                f"interfaces — it is reachable directly, bypassing this proxy's authentication.")
            details.append("  The managed firewall can close this port (Apps -> LoRaHAM Pi Control "
                           "-> Firewall), or accept the exposure.")
        if saved.enabled:
            details += [f"  {u}" for u in _ws.stack_ui_urls(saved)]
            if saved.remote:
                details.append(f"  lets in: {', '.join(saved.allowed_cidrs)}{', without a login' * (saved.access_mode == 'no-auth')}")
        return details

    @invalidates_snapshot
    def stack_web_configure(self, page_id: str, *, mode=None, port=None, scheme=None,
                            access_mode=None, cidrs=None, confirm=False,
                            confirm_public=False) -> ActionResult:
        """Save one page's proxy policy, with the two confirmations of `webserver_expose`. It is not active until
        `webserver_apply`. The page keeps one entry (`_page_keys`): others of it go in the same write."""
        try:
            port = None if port is None else int(port)
        except ValueError:
            return ActionResult(False, f"invalid web-UI config: port {port!r} is not a number")
        # One config_lock spans the choice of the entry, the checks and the write, as in the bulk save: a radio removed
        # meanwhile takes its entries along or moves them.
        try:
            with _config.config_lock(self._paths):
                self._invalidate_config()
                page = self.web_page(page_id)
                if page is None:
                    return ActionResult(False, f"'{page_id}' names no web UI to proxy",
                                        details=["proxied pages: " + (", ".join(self.stack_web_eligible())
                                                                      or "none")])
                ws = self.config().webserver
                current = self._page_settings(page) or StackWebConfig(stack_id=page_id)
                key, *others = self._page_keys(page)
                used = {c.port for sid, c in self.config().stackweb.items() if sid not in (key, *others) and c.enabled}
                probe = StackWebConfig(
                    stack_id=page_id,
                    mode=current.mode if mode is None else mode,
                    port=current.port if port is None else int(port),
                    scheme=current.scheme if scheme is None else scheme,
                    access_mode=current.access_mode if access_mode is None else access_mode,
                    allowed_cidrs=current.allowed_cidrs if cidrs is None else tuple(cidrs))
                if why := self._owners_unknown():
                    return ActionResult(False, f"cannot configure '{page_id}' web UI — unmet requirement(s):",
                                        details=[f"  - {why}"])
                plan = _ws.plan_stack_exposure(probe, ws.port, used, self._owner_map())
                missing = self._exposure_missing(plan, confirm=confirm, confirm_public=confirm_public,
                                                 cidr_flag="--cidr <net>  (e.g. --cidr 192.168.0.0/24)")
                if missing:
                    return ActionResult(False, f"cannot configure '{page_id}' web UI — unmet "
                                        "requirement(s):", details=[f"  - {m}" for m in missing])
                _config.save_stackweb_config(self._paths, key, mode=mode, port=port, scheme=scheme, hold_lock=False,
                                             access_mode=access_mode, allowed_cidrs=cidrs, drop=others)
        except _SAVE_ERRORS as exc:
            return _not_saved("web-UI config", exc)
        self._invalidate_config()
        details = self._stack_web_saved_details(page_id, probe)
        details.append("lhpc webserver apply           # render + validate + reload nginx")
        return ActionResult(True, f"web UI proxy for '{page_id}' saved (desired; run apply)",
                            details=details, next_commands=["lhpc webserver apply"])

    @invalidates_snapshot
    def stack_web_configure_apply(self, page_id: str, *, restart_later: bool = False, **kwargs) -> ActionResult:
        """The page panel's "Apply": save this proxy's policy, then run `webserver_apply`. A refused save (e.g. a
        missing confirmation) applies nothing."""
        r = self.stack_web_configure(page_id, **kwargs)
        if not r.ok:
            return r
        # A refused port: its lines alone, the page's address on that port would mislead.
        return self._apply_saved(lambda ar: ActionResult(ar.ok, ar.summary, details=[
            *(() if ar.data.get("reason") == "port-in-use" else r.details), *ar.details],
                                                         next_commands=ar.next_commands, data=ar.data), restart_later)

    def _stack_webs_candidates(self, pages=None) -> list:
        """Which port a bulk Apply uses for each page: the saved one (kept), else its default
        (`_default_stack_web_port`), not one given to an earlier page. The bulk form, its Apply and `_page_ports` share
        this, so the form shows the ports that an Apply assigns.
        [(page_id, port, keeps, why)] in `_page_positions()` order; port None with `why` when a page gets no default.
        `pages`: the caller's list, when it goes on with it: the node's radio can change between two reads."""
        pages = {p.page_id: p for p in (self.web_pages() if pages is None else pages)}
        out, assigned = [], []
        for sid in self._page_positions(pages.values()):
            swc = self._page_settings(pages[sid])
            port, why = int(getattr(swc, "port", 0) or 0), ""
            if not port:
                port, why = self._default_stack_web_port(sid, extra_taken=assigned)
                if port:
                    assigned.append(port)
            out.append((sid, port, bool(getattr(swc, "port", 0)), why))
        return out

    def _stack_webs_common(self) -> dict:
        """The policy the saved pages share, field by field; "" where they differ or nothing is saved. The bulk form
        preselects it. Without it the mode select would open on its first option, `local`, and an operator who only
        fills in CIDRs and the confirmation would take every exposed page back to loopback. `each`: every page's
        CIDRs, by which the form sees that one of them changed."""
        saved = [swc for p in self.web_pages() if (swc := self._page_settings(p))]
        if not saved:
            return {"mode": "", "scheme": "", "access_mode": "", "cidrs": "", "each": ""}
        def one(get):
            vals = {get(c) for c in saved}
            return vals.pop() if len(vals) == 1 else ""
        return {"mode": one(lambda c: c.mode), "scheme": one(lambda c: c.scheme),
                "access_mode": one(lambda c: c.access_mode),
                "cidrs": one(lambda c: ",".join(c.allowed_cidrs)), "each": " ".join(",".join(c.allowed_cidrs) for c in saved)}

    def stack_webs_overview(self) -> dict:
        """READ-ONLY context for the 'Stacks Web Proxies' bulk form (the shared candidate walk)."""
        pages = {p.page_id: p for p in self.web_pages()}
        return {"stacks": [{"sid": sid, "port": port, "keeps": keeps, "label": pages[sid].label}
                           for sid, port, keeps, _why in self._stack_webs_candidates(pages.values())],
                "modes": STACKWEB_MODES, "current": self._stack_webs_common(),
                "access_modes": WEBSERVER_ACCESS_MODES, "schemes": WEBSERVER_SCHEMES}

    @invalidates_snapshot
    def stack_webs_configure_apply(self, *, mode, scheme, access_mode, cidrs,
                                   confirm=False, confirm_public=False, restart_later: bool = False) -> ActionResult:
        """The bulk form's Apply: one proxy policy for every eligible page. Ports stay per page: a saved one is kept, a
        missing one gets its default (`_stack_webs_candidates`). The set is checked by the rules of a single save, and
        any problem refuses it all. Else it is saved in one locked write, and `webserver_apply` runs once."""
        eligible = self.stack_web_eligible()
        if not eligible:
            return ActionResult(False, "no stacks with a web UI to configure")
        # An unset field is refused, not defaulted: this rewrites every page at once, and the first mode (`local`) would
        # take exposed pages back to loopback because the operator did not touch a select.
        for field, value, allowed in (("mode", mode, STACKWEB_MODES),
                                      ("scheme", scheme, WEBSERVER_SCHEMES),
                                      ("access mode", access_mode, WEBSERVER_ACCESS_MODES)):
            if value not in allowed:
                return ActionResult(False, f"cannot configure the stack web UIs — choose "
                                    f"a{'n' if field[0] in 'ae' else ''} {field}",
                                    data={"reason": "invalid-choice", "field": field},
                                    details=[f"  - {field}: {value!r} is not one of "
                                             f"{', '.join(allowed)}"])
        cidrs = list(cidrs or [])
        # One config_lock spans the port walk, the checks and the write, on a freshly loaded config: otherwise a port
        # saved meanwhile would be set back to its old value. `webserver_apply` reads the config itself, after the lock.
        try:
            with _config.config_lock(self._paths):
                self._invalidate_config()          # every read below: fresh + lock-consistent
                ws = self.config().webserver
                cfgs = self.config().stackweb
                pages = self.web_pages()
                keys = {p.page_id: self._page_keys(p) for p in pages}
                keeps_port = {}
                candidates: dict = {}
                walk = self._stack_webs_candidates(pages)  # a page without a port refuses the whole set
                if unported := [why for _sid, port, _keeps, why in walk if not port]:
                    return ActionResult(False, "cannot configure the stack web UIs — unmet requirement(s):",
                                        details=[f"  - {why}" for why in unported])
                for sid, port, keeps, _why in walk:
                    keeps_port[sid] = keeps
                    candidates[sid] = StackWebConfig(stack_id=sid, mode=mode, port=port,
                                                     scheme=scheme, access_mode=access_mode,
                                                     allowed_cidrs=tuple(cidrs))
                # Saved pages outside this set (their stack is not eligible now) still hold their ports, as in a single
                # save.
                saved_other = {c.port for o, c in cfgs.items()
                               if not any(o in ks for ks in keys.values()) and c.enabled}
                if why := self._owners_unknown():
                    return ActionResult(False, "cannot configure the stack web UIs — unmet requirement(s):",
                                        details=[f"  - {why}"])
                missing_all: list = []
                for sid, probe in candidates.items():
                    others = saved_other | {c.port for o, c in candidates.items()
                                            if o != sid and c.enabled}
                    plan = _ws.plan_stack_exposure(probe, ws.port, others, self._owner_map())
                    missing = self._exposure_missing(
                        plan, confirm=confirm, confirm_public=confirm_public,
                        cidr_flag="--cidr <net>  (e.g. --cidr 192.168.0.0/24)")
                    missing_all += [f"{sid}: {m}" for m in missing]
                if missing_all:
                    return ActionResult(False, "cannot configure the stack web UIs — unmet "
                                        "requirement(s):",
                                        details=[f"  - {m}"
                                                 for m in dict.fromkeys(missing_all)])
                _config.save_stackweb_configs(self._paths, {
                    keys[sid][0]: {"mode": mode, "port": c.port, "scheme": scheme,
                                   "access_mode": access_mode, "allowed_cidrs": cidrs}
                    for sid, c in candidates.items()}, hold_lock=False,
                    drop=[k for ks in keys.values() for k in ks[1:]])
        except _SAVE_ERRORS as exc:
            return _not_saved("web-UI config", exc)
        self._invalidate_config()
        details = [f"  {sid}: port {c.port}{'' if keeps_port[sid] else ' (assigned default)'}" for sid, c in candidates.items()]
        for sid, c in candidates.items():
            details += self._stack_web_saved_details(sid, c)
        return self._apply_saved(lambda ar: ActionResult(
            ar.ok, f"common policy saved for {len(candidates)} stack web UI(s). {ar.summary}",
            details=[*(() if ar.data.get("reason") == "port-in-use" else details), *ar.details],      # as for one page
            next_commands=ar.next_commands, data=ar.data), restart_later)

    @invalidates_snapshot
    def webserver_expose(self, cidrs, *, access_mode=None, confirm=False,
                         confirm_public=False, accept_unverified: bool = False,
                         replace_certificate: bool = False,
                         replace_digest: str | None = None) -> ActionResult:
        """Save remote exposure; the listener moves at `webserver_apply`. It needs at least one CIDR, and the strong
        confirmation for a public range, no client authentication or http. When it would replace the installed server
        certificate, nothing is written without consent: `replace_digest` (the replacement that was shown) or
        `replace_certificate` (the one due when this call reads it; a change before the PKI lock refuses it)."""
        cidrs = list(cidrs or [])
        ws_now = self.config().webserver
        mode = access_mode or ws_now.access_mode
        # The scheme is the saved one: with the dataclass default, https, an http console would be judged as encrypted.
        probe = WebserverConfig(bind="0.0.0.0", port=ws_now.port, scheme=ws_now.scheme,
                                access_mode=mode, remote_exposed=True,
                                allowed_cidrs=tuple(cidrs))
        plan = _ws.plan_exposure(probe)
        missing = self._exposure_missing(plan, confirm=confirm, confirm_public=confirm_public,
                                         cidr_flag="--cidr <net>  (e.g. --cidr 192.168.0.0/24)")
        if missing:
            return ActionResult(False, "cannot enable remote exposure — unmet requirement(s):",
                                details=[f"  - {m}" for m in missing])
        lan_ip, refused = self._exposure_reissue_decision(self._reissue_trigger_ips(ws_now.ip_sans),
                                                          accept_unverified)
        if refused is not None:
            return refused
        state, rep = "absent", None
        if lan_ip:
            state, rep, why = self._replacement_for(lan_ip,
                                                    *self._exposure_target(ws_now, lan_ip))
            if state == "unreadable":
                return self._unreadable_refusal(why)
        fields = {"bind": "0.0.0.0", "remote_exposed": True, "allowed_cidrs": cidrs,
                  "access_mode": mode}
        if state == "due":
            digest = replace_digest or (rep.digest if replace_certificate else None)
            if digest is None:
                return self._replacement_preview(rep, "Exposing")
            go_on, san_notes = self._expose_add_san_and_reissue(
                lan_ip, accept_unverified, expected_digest=digest, save=fields)
            if not go_on:
                return ActionResult(False, san_notes[0].strip(), details=san_notes[1:])
        else:
            try:
                _config.save_webserver_config(self._paths, **fields)
            except _SAVE_ERRORS as exc:
                return _not_saved("exposure config", exc)
            self._invalidate_config()
            # The LAN address must be in the trusted hosts and in the certificate, or a remote browser gets a 400 and a
            # certificate name mismatch. The call below reads the config afresh: a `cfg` from before the save could drop
            # an address that another writer saved in between.
            san_notes = self._expose_add_san_and_reissue(lan_ip, accept_unverified)[1]
        return ActionResult(
            True, "remote exposure enabled (saved) — run apply to move the listener to "
            f"0.0.0.0:{self.config().webserver.port} (until then nginx listens as before)",
            details=[*san_notes,
                     "lhpc webserver apply           # restart nginx: new bind AND the reissued cert",
                     "lhpc webserver start-service   # if nginx is not running yet"],
            next_commands=["lhpc webserver apply"])

    def _expose_add_san_and_reissue(self, ip: str, accept_unverified: bool = False, *,
                                    submitted=None, expected_digest: str | None = None,
                                    save: dict | None = None) -> tuple:
        """The certificate step of an exposure. Returns (go on, detail lines): not when `save` (its own fields) was not
        written or a due replacement failed; without `save` the caller wrote them already and only the lines matter.

        `ip` is the address `_exposure_reissue_decision` judged; it is not looked up again.

        Under the PKI lock and before any write the replacement is worked out again (`_replacement_for`): an unreadable
        certificate is refused, a due replacement needs the digest the operator consented to. An issuance asks the clock
        gate again, unless it gets the fixed window. The server key decides too: absent makes a new one, present is
        kept, unreadable refuses.

        An issuance that fails after the save (e.g. no server CA) leaves the exposure saved and says so in the lines. A
        failed replacement stops there: an Apply would open the console with a certificate that lacks its address."""
        if not ip:
            return False, ["  SAN: this host's LAN address could not be determined — no SAN added; add "
                           "it by hand to [webserver] ip_sans, then: lhpc webserver tls-renew"]
        try:
            with self._pki_lock("expose-reissue"):
                self._invalidate_config()                    # FRESH from disk, not the memo: a writer
                cfg = self.config().webserver                # may keep local.toml's mtime unchanged
                dns, ips = self._exposure_target(cfg, ip, submitted)
                state, rep, why = self._replacement_for(ip, dns, ips)
                if state == "unreadable":
                    return False, [f"  certificate: {CERT_UNREADABLE} ({why})",
                                   "  the way out: lhpc webserver tls-renew"]
                # A consent is for one due replacement: with a digest anything else refuses (covered, absent, another
                # one due), and a due one without a digest refuses too.
                if (expected_digest is not None
                        and (state != "due" or rep.digest != expected_digest)) or (
                        state == "due" and expected_digest is None):
                    return False, ["  certificate: NOT replaced — the installed certificate, the names "
                                   "or the LAN address changed since the replacement was shown; "
                                   "nothing was saved by this step. Run it again to see the "
                                   "replacement now due."]
                issue = state == "due" or (state == "absent" and ip not in cfg.ip_sans)
                validity, key = None, ""
                if issue:
                    # As `init`: the fixed window only while the clock is unverified; under a verified
                    # clock the leaf is dated from it, even while the marker waits for normalisation.
                    if _pki.provisional_pending(self._paths) and not clock_verified()[0]:
                        validity = _pki.PROVISIONAL_VALIDITY
                    else:
                        refused = self._clock_gate("reissue the server certificate for the new SAN",
                                                   accept_unverified)
                        if refused is not None:
                            return False, [f"  SAN: {ip} was not added and the certificate was NOT "
                                           f"reissued — {refused.summary}"]
                    key = _pki.server_key_state(self._paths)[0]
                    if key == "unreadable":
                        return False, [f"  certificate: {KEY_UNREADABLE}"]
                if save or (tuple(cfg.dns_sans), tuple(cfg.ip_sans)) != (dns, ips):
                    try:
                        _config.save_webserver_config(
                            self._paths, **{**(save or {}), "dns_sans": list(dns), "ip_sans": list(ips)})
                    except Exception as exc:
                        return False, [f"  SAN: could not persist {ip} as an IP SAN ({exc}) — add it "
                                       "by hand, then: lhpc webserver tls-renew"]
                    self._invalidate_config()
                if not issue:
                    return True, [f"  SAN: {ip} is already "
                                  f"{'named by the installed certificate' if state == 'covered' else 'an IP SAN'}"
                                  " — certificate left untouched"]
                cfg = self.config().webserver                # FRESH again: the cert follows what is on disk
                try:
                    _pki.issue_server_cert(self._paths, dns_sans=list(cfg.dns_sans),
                                           ip_sans=list(cfg.ip_sans), days=cfg.server_cert_days,
                                           validity=validity, keep_key=(key == "present"))
                except Exception as exc:
                    if state == "due":
                        return False, [f"  saved, not applied: the certificate was NOT replaced ({exc})",
                                       "       run: lhpc webserver tls-renew   # then: lhpc webserver apply"]
                    return True, [f"  SAN: {ip} added to ip_sans, but the certificate was NOT reissued ({exc})",
                                  "       run: lhpc webserver init   # then: lhpc webserver tls-renew"]
                new = _pki.server_cert_names(self._paths)
        except ResourceBusy:
            if save:
                return False, ["  PKI operation busy — retry shortly; nothing was saved"]
            return False, [f"  SAN: {ip} could not be added — another PKI operation is in progress; "
                           "run: lhpc webserver tls-renew"]
        except LockOpenError as exc:                    # e.g. a full disk
            return False, [f"  the certificate was not changed ({exc})" + ("; nothing was saved" if save else "")]
        lines = [f"  SAN: {ip} added to ip_sans and the server certificate was reissued for it"
                 + (" (fixed provisional window)"
                    if validity is not None else "")]
        if state == "due":
            new_fp = new[1][2] if new[0] == "names" else "?"
            lines.append(f"  certificate REPLACED ({'the key kept' if key == 'present' else 'a new key'}): "
                         f"{rep.sentence()} (fp {new_fp[:16]}…)")
        return True, lines

    @invalidates_snapshot
    def webserver_disable_remote(self) -> ActionResult:
        try:
            _config.save_webserver_config(self._paths, bind="127.0.0.1", remote_exposed=False)
        except _SAVE_ERRORS as exc:
            return _not_saved("webserver config", exc)
        self._invalidate_config()
        stay = ", ".join(p.page_id for p in self._stack_web_proxies() if p.swc.remote)
        return ActionResult(True, "saved: remote access to the console off (bind 127.0.0.1); it stays reachable as before until you apply",
                            details=[f"  the apply leaves open to their networks: {stay}. Close one before it: lhpc webserver proxy <page> --mode local"] * bool(stay),
                            next_commands=["lhpc webserver apply", "lhpc webserver verify"])

    @invalidates_snapshot
    def webserver_reset_defaults(self) -> ActionResult:
        """Reset to the safe defaults (127.0.0.1:8443, https, access mode local-open-remote-auth, remote off, no CIDRs, every stack
        proxy disabled) and prove that nothing is exposed any more: validate that config, save and promote it, reload a running
        nginx. It succeeds only when the live listeners then show no remote one. It deletes no key, certificate, CRL or export."""
        try:
            with _config.config_lock(self._paths):              # another save waits: what is looked at here is what goes off
                self._invalidate_config()
                # What nginx may serve now: the saved ports, those of the last Apply and, when its record is lost, those held.
                config, applied = self.config(), _ws.read_applied(self._paths)
                console_ports = [config.webserver.port] + ([applied["console"]["port"]] if applied else [])
                disabled = [sid for sid, swc in config.stackweb.items() if swc.enabled]
                old_ports = {config.stackweb[sid].port: sid for sid in disabled}
                old_ports |= {p["port"]: p["stack_id"] for p in applied.get("proxies", [])}      # nginx may still serve these
                console_ports = sorted(_ws.held_ports(self._system, self._paths) - {*console_ports, *old_ports}) + console_ports
                port, kept = _ws.reset_port(self._system, self._paths, console_ports, self._owner_map)
                # Before the save: nginx refuses https on a box without a certificate, and the settings in use would be lost.
                # Without nginx nothing is served, and the defaults are saved all the same.
                defaults = {"bind": "127.0.0.1", "port": port, "scheme": "https", "access_mode": "local-open-remote-auth",
                            "remote_exposed": False, "allowed_cidrs": ()}
                ok, msg, conf = _ws.stage_and_validate(self._system, self._paths, _dc.replace(config.webserver, **defaults), ())
                if not ok and _ws.nginx_installed(self._system):
                    st = _pki.pki_status(self._paths)
                    way_out = "" if st["server_cert"].get("present") else "tls-renew" if st["server_ca"].get("present") else "init"
                    return ActionResult(False, "nothing was reset: loopback config invalid — remote access not proven off "
                                        f"({msg}){kept}" + (f"; run `lhpc webserver {way_out}`" if way_out else ""))
                # A remote stack proxy has its own `listen 0.0.0.0:<port>` block, so the proxies go in the same write. port=0
                # removes the block; mode and CIDRs stay for a later enable. The scheme goes into the same save as the
                # access mode: a saved http with a certificate mode is refused.
                _config.save_webserver_config(self._paths, **defaults, pages={sid: {"port": 0} for sid in disabled}, hold_lock=False)
        except (PathContainmentError, OSError) as exc:      # nginx has none of it
            self._invalidate_config()
            return ActionResult(False, f"reset not finished — {exc}; remote access is not proven off")
        self._invalidate_config()
        config = self.config()
        cfg = config.webserver
        proxies = self._stack_web_proxies(config)      # now empty of enabled entries
        ev = self._ws_verify(cfg, proxies)
        if not ok:
            return ActionResult(False, f"defaults saved; remote access not proven off ({msg}){kept}", data=ev)
        # Claim nothing while a saved proxy is still remote.
        remaining = [sid for sid, c in self.config().stackweb.items() if c.enabled and c.remote]
        detail = ([f"  disabled stack web-UI proxy: {sid}" for sid in disabled]
                  + [f"  STILL REMOTE (reset failed): {sid}" for sid in remaining])
        before, unwritten = _ws.write_config(self._paths, conf)
        if unwritten:
            return ActionResult(False, f"defaults saved, but {unwritten} — remote access not proven off{kept}", detail, ["lhpc webserver apply"], ev)
        if _ws.nginx_master_active(self._paths):
            state, rmsg = _ws.reload(self._system, self._paths)
            if state == "reloaded":
                # Read the console's listener again: `ev` is from before the reload. The end of remote access is claimed
                # only when neither a stack proxy nor the console still listens beyond loopback.
                def look():
                    # One read for both: the console's scope, and each disabled proxy whose old port is still bound
                    # off-loopback (nginx kept its old config), a remote listener whatever the config now says.
                    seen = self._listeners()
                    console = next((port for port in console_ports
                                    if _ws.listener_scope(self._system, port, seen) == "exposed"), cfg.port)
                    return (_ws.listener_scope(self._system, console, seen) if seen else "unknown", console,
                            [port for port, sid in old_ports.items() if sid not in remaining
                             and _ws.listener_scope(self._system, port, seen) == "exposed"])
                console_scope, console_port, live = look()
                if console_scope == "exposed" and not os.environ.get("INVOCATION_ID"):
                    # A reload cannot move a held 0.0.0.0:P to 127.0.0.1:P: the master keeps its OLD
                    # config, every stack proxy included. Restart, as `apply` does. Not from inside
                    # the managed web unit (no bus by design): there Apply completes it.
                    rstate, rmsg2 = _ws.restart(self._system, self._paths)
                    if rstate == "restarted":
                        detail.append("  nginx restarted to rebind the listener (a reload cannot)")
                        console_scope, console_port, live = look()
                    else:
                        detail.append(f"  nginx restart failed: {rmsg2}")
                detail += [f"  STILL LISTENING remotely: {old_ports[port]} (port {port})"
                           for port in live]
                remaining = remaining + live
                console_exposed = console_scope == "exposed"
                unread = console_scope == "unknown"
                proven = not (remaining or console_exposed or unread)
                ev["effective"] = {**ev.get("effective", {}),
                                   "listener_scope": console_scope,
                                   "remote_listener": "unknown" if unread else console_exposed,
                                   "remote_cessation_proven": proven}
                _ws.store_checks(self._paths, ev)
                if console_exposed:
                    detail.append(f"  console listener still exposed on port {console_port}")
                if proven:
                    # An activation like an apply: record the policy.
                    self._record_applied(before, conf, self._ws_policy(proxies, config))
                    return ActionResult(True, "webserver reset to defaults — remote exposure ceased "
                                        f"(loopback-only config reloaded and proven){kept}",
                                        details=detail, data=ev)
                if unread and not (remaining or console_exposed):
                    return ActionResult(False, "config reset and nginx reloaded, but the listeners can't be read — remote "
                                        f"access not proven off{kept}", details=detail, next_commands=["lhpc webserver verify"], data=ev)
                what = ("the console listener" if console_exposed and not remaining
                        else "a stack web-UI proxy" if remaining and not console_exposed
                        else "the console listener and a stack web-UI proxy")
                way_out = ("; Apply (`lhpc webserver apply`) restarts nginx to move it"
                           if console_exposed else "")
                return ActionResult(False, f"config reset and nginx reloaded, but {what} is STILL "
                                    f"bound remotely — remote access not proven off{way_out}{kept}", details=detail,
                                    next_commands=["lhpc webserver apply"] if console_exposed else [],
                                    data=ev)
            return ActionResult(False, f"reset requested; nginx reload failed — remote access "
                                f"not proven off ({rmsg}){kept}", details=detail, data=ev)
        ev["effective"] = {**ev.get("effective", {}), "remote_cessation_proven": False}
        _ws.store_checks(self._paths, ev)
        return ActionResult(False, "reset requested; nginx is not running — remote access "
                            f"not proven off (start/repair the service to prove it){kept}",
                            details=detail, next_commands=["lhpc webserver verify"], data=ev)

    # --- the clock gate ---------------------------------------------------------------------
    # A certificate outlives the boot that made it: one made under a wrong clock can be "not yet valid" for years and
    # lock the operator out of the console.
    #
    # Ask before any write, not when signing: `reissue_client_cert` revokes the old certificate first, so a refusal that
    # late would leave the operator with neither.
    #
    # It does not prove that the clock is right: a synchronised but wrong source passes.
    def _clock_gate(self, what: str, accept_unverified: bool = False) -> ActionResult | None:
        """None when the operation may go on, else the refusal.

        `accept_unverified` holds for this one call: it is not a stored setting, and not the confirmation that a
        destructive step needs."""
        if accept_unverified:
            return None
        ok, reason = clock_verified()
        if ok:
            return None
        return ActionResult(False, clock_refusal(reason, what))

    @invalidates_snapshot
    def webserver_tls_renew(self, accept_unverified: bool = False, *, serve: bool = False) -> ActionResult:
        """`serve` (the console): a running nginx is told to reload at once. A reload, not `webserver_apply`,
        which would also serve saved settings that wait for the operator's Apply."""
        refused = self._clock_gate("renew the server certificate", accept_unverified)
        if refused is not None:
            return refused
        try:
            with self._pki_lock("tls-renew"):
                self._invalidate_config()                       # the names as they are saved now
                cfg = self.config().webserver
                summ = _pki.issue_server_cert(self._paths, dns_sans=list(cfg.dns_sans), ip_sans=list(cfg.ip_sans), days=cfg.server_cert_days)
        except ResourceBusy as exc:
            return self._pki_busy(exc)
        except (_pki.PKIError, PathContainmentError, OSError) as exc:
            return ActionResult(False, f"server certificate renewal failed: {exc}")
        done = f"server certificate renewed (serial {summ['serial']})"
        if serve:
            status, why = _ws.reload(self._system, self._paths)
            if status == "failed":
                return ActionResult(False, f"{done}, but nginx still serves the old one: {why.rstrip('.')}. Press Apply on "
                                    "the Webserver page.", data=summ)
        # the command line runs no nginx command: there the new certificate waits for the Apply
        return ActionResult(True, done, next_commands=[] if serve else ["lhpc webserver apply"], data=summ)

    @invalidates_snapshot
    def webserver_cert_issue(self, label, passphrase, accept_unverified: bool = False) -> ActionResult:
        refused = self._clock_gate(f"issue a certificate for '{label}'", accept_unverified)
        if refused is not None:
            return refused
        cfg = self.config().webserver
        try:
            with self._pki_lock("cert-issue", label):
                summ = _pki.issue_client_cert(self._paths, label, days=cfg.client_cert_days,
                                              passphrase=passphrase)
        except ResourceBusy as exc:
            return self._pki_busy(exc)
        except Exception as exc:
            return ActionResult(False, f"client certificate issue failed: {exc}")
        return ActionResult(True, f"issued client certificate '{summ['label']}'",
                            details=[f"export: {summ['export']}",
                                     f"sha256: {summ['export_sha256']}",
                                     f"expires: {summ['not_after']}"], data=summ)

    @invalidates_snapshot
    def webserver_cert_reissue(self, label, passphrase, accept_unverified: bool = False,
                               old_serial: str = "") -> ActionResult:
        # `old_serial`: the certificate the caller asked about. With another one active by now it changes nothing.
        # Gate before the reissue, which revokes the old certificate first: a later refusal would leave the operator
        # with neither.
        refused = self._clock_gate(f"reissue the certificate for '{label}'", accept_unverified)
        if refused is not None:
            return refused
        cfg = self.config().webserver
        try:
            with self._pki_lock("cert-reissue", label):
                if old_serial and any(c["label"] == label and c["state"] == "active" and c["serial"] != old_serial
                                      for c in _pki.list_client_certs(self._paths)):
                    return ActionResult(False, f"'{label}' was renewed already; nothing was changed.")
                summ = _pki.reissue_client_cert(self._paths, label, days=cfg.client_cert_days,
                                                passphrase=passphrase)
        except ResourceBusy as exc:
            return self._pki_busy(exc)
        except Exception as exc:
            return ActionResult(False, f"reissue failed: {exc}")
        reloaded, how = self._reload_after_revoke()
        # A failed reload makes the result a partial failure, but the new bundle EXISTS: the caller
        # must still show its one-time passphrase (`bundle_created`).
        return ActionResult(reloaded, f"reissued client certificate '{summ['label']}'; {how}",
                            data={**summ, "bundle_created": True, "revocation_recorded": True,
                                  "reload_ok": reloaded})

    def webserver_cert_list(self) -> ActionResult:
        return ActionResult(True, "client certificates",
                            data={"certs": _pki.client_certs_with_expiry(self._paths)})

    @invalidates_snapshot
    def webserver_cert_revoke(self, label, accept_unverified: bool = False) -> ActionResult:
        # Revocation dates the CRL (lastUpdate/nextUpdate/revocationDate) from this clock, so it
        # mutates the PKI just as much as issuance does.
        refused = self._clock_gate(f"revoke '{label}'", accept_unverified)
        if refused is not None:
            return refused
        try:
            with self._pki_lock("cert-revoke", label):
                _pki.revoke_client_cert(self._paths, label)
        except ResourceBusy as exc:
            return self._pki_busy(exc)
        except Exception as exc:
            return ActionResult(False, f"revoke failed: {exc}")
        reloaded, how = self._reload_after_revoke()
        if reloaded:
            return ActionResult(True, f"revoked '{label}'; {how}",
                                data={"revocation_recorded": True, "reload_ok": True})
        return ActionResult(False, f"revocation RECORDED for '{label}', but {how}",
                            next_commands=["lhpc webserver apply"],
                            data={"revocation_recorded": True, "reload_ok": False})

    def _reload_after_revoke(self) -> tuple[bool, str]:
        """Reload the running proxy: nginx enforces a revocation once it reads the new CRL. Returns (reload signalled or
        no running proxy, what happened). A failed reload leaves the marker that `crl_refresh_if_expired` retries; a
        marker that cannot be written is said in the text, as the revocation is recorded and a second revoke would find
        no active certificate.

        `nginx -s reload` returning 0 means that the master took the signal: a connection already open with the old
        certificate may finish."""
        status, _msg = _ws.reload(self._system, self._paths)
        if status == "reloaded":
            return True, "the proxy was told to reload the new CRL (nginx -s reload succeeded)"
        if status == "repair_required":
            return True, "the proxy is not running; it loads the new CRL when it starts"
        try:
            runtime_fs.atomic_write(self._paths, self._paths.under("state", "crl-reload-pending"),
                                    "reload-pending\n", 0o600)
            retry = "the console retries the reload on its next pass"
        except Exception as exc:
            retry = f"NO automatic retry could be scheduled ({exc})"
        return False, ("the proxy reload FAILED, so the revoked certificate may still be accepted; "
                       f"{retry}. Do not revoke again: run `lhpc webserver apply` (in the console: "
                       "Webserver → Settings → Apply)")

    @invalidates_snapshot
    def webserver_cert_discard_export(self, label) -> ActionResult:
        # Edits client-index.json, so it races the same load/save cycle as a CRL rebuild.
        try:
            with self._pki_lock("discard-export", label):
                removed = _pki.discard_export(self._paths, label)
        except ResourceBusy as exc:
            return self._pki_busy(exc)
        except (_pki.PKIError, PathContainmentError, OSError) as exc:
            return ActionResult(False, f"export not discarded for '{label}': {exc}")
        return ActionResult(True, f"export {'discarded' if removed else 'already absent'} for '{label}'")

    def webserver_server_ca_bytes(self) -> bytes | None:
        """The server CA certificate (no key, so public) for the browser download, which phones can use; None when it
        does not read."""
        try:
            return runtime_fs.read_bytes(
                self._paths, self._paths.under("config", "tls", "server-ca", "ca.crt"))
        except (OSError, PathContainmentError):
            return None

    def webserver_cert_export_bytes(self, label) -> bytes | None:
        """The `.p12` bytes of an active label, or None. A web route asks `p12_allowed` first."""
        return _pki.read_export(self._paths, label)

    @staticmethod
    def _with_gate_note(res, gate_msg: str, gate_cmds) -> ActionResult:
        """Add an allowed gate's warning and its commands to the result. The gate can allow a smaller exposure and still
        report that the firewall scripts could not be regenerated; the operator must learn that the apply script is
        stale."""
        if not gate_msg:
            return res
        return _dc.replace(res, details=[gate_msg, *res.details],
                           next_commands=[*res.next_commands, *(gate_cmds or [])])

    @invalidates_snapshot
    def crl_refresh_if_expired(self) -> bool:
        """`_crl_refresh` for callers that only ask whether it acted: True for "acted"."""
        return self._crl_refresh() == "acted"

    def _crl_refresh(self) -> str:
        """Rebuild the client CA's CRL when it is stale, then reload nginx. "acted" (a rebuild, or a retried reload),
        "current" (no CRL, or one that is not stale) or "left" (stale or unreadable and not rebuilt now: the PKI is busy,
        an unverified clock cannot improve a provisional one, or an error; the next maintenance pass tries again).

        Stale: nextUpdate is past (with a verified clock: less than a week away), or lastUpdate is in the future (made
        under a wrong clock). With an expired or a future CRL nginx refuses every client certificate though nothing is
        revoked, e.g. when a box without NTP joins a WLAN and its clock jumps months ahead.

        A failed reload leaves a marker for the next pass: the rebuilt file is fresh, so its dates would not ask for
        another reload."""
        try:
            # Under an unverified clock the rebuild takes the fixed window, as PKI issuance does, and the watchdog
            # re-dates it once the clock is verified. Waiting for the clock would lock out a box that passes nextUpdate
            # without NTP or GPS.
            clock_ok, _why = clock_verified()

            pending = self._paths.under("state", "crl-reload-pending")
            p = self._paths.under("config", "tls", "client-ca", "crl.pem")
            if not p.exists():
                return "current"
            pem = runtime_fs.read_text_regular(self._paths, p, max_bytes=262144)
            if not pem:
                return "left"
            crl = x509.load_pem_x509_crl(pem.encode())
            nu = getattr(crl, "next_update_utc", None) or crl.next_update
            if nu.tzinfo is None:
                nu = nu.replace(tzinfo=datetime.UTC)
            lu = getattr(crl, "last_update_utc", None) or crl.last_update
            if lu.tzinfo is None:
                lu = lu.replace(tzinfo=datetime.UTC)
            now = datetime.datetime.now(datetime.UTC)
            # A CRL from the future has a nextUpdate even further out, so that check alone would keep it. With a
            # verified clock the CRL is renewed a week ahead.
            stale = nu - datetime.timedelta(days=7 if clock_ok else 0) <= now or lu > now

            # Retry only the reload while the file is good: reloading a stale CRL does not help.
            if pending.exists() and not stale:
                if self._nginx_reload_if_active():
                    self._safe_unlink(pending)
                return "acted"               # retried the reload
            if not stale:
                return "current"
            if not clock_ok and _pki.crl_is_provisional(self._paths):
                return "left"                # already provisional: a rebuild cannot improve it
            try:
                with self._pki_lock("crl-refresh"):
                    if clock_ok:
                        _pki.build_crl(self._paths)
                    else:
                        _pki.mark_provisional(self._paths)          # BEFORE the material
                        _pki.build_crl(self._paths, validity=_pki.PROVISIONAL_VALIDITY)
            except ResourceBusy:
                return "left"                # an operator holds the PKI; next pass retries
            if self._nginx_reload_if_active():       # nginx must re-read the fresh CRL
                self._safe_unlink(pending)           # a marker a revoke left is satisfied too
            else:
                runtime_fs.atomic_write(self._paths, pending, "reload-pending\n", 0o600)
            return "acted"
        except Exception:
            return "left"

    def _nginx_reload_if_active(self) -> bool:
        """Reload a running nginx so that it reads the certificate and CRL files again. Not `webserver_apply`: from a
        background worker that would push a saved policy live which the operator has not applied. True when nginx
        reloaded or is not running (the next start loads the files), False when the reload failed."""
        status, _msg = _ws.reload(self._system, self._paths)
        return status in ("reloaded", "repair_required")

    # ---- normalisation of a provisional PKI ---------------------------------------------------
    def pki_normalise_pending(self) -> bool:
        """True while the PKI was minted under an unverified clock and has not been normalised."""
        try:
            return _pki.provisional_pending(self._paths)
        except Exception:
            return False

    @invalidates_snapshot
    def pki_clock_normalise(self) -> str:
        """The watchdog's step: once the clock is verified, re-date a provisional server certificate and CRL. Returns
        "noop" (nothing to do), "waiting" (the clock is not verified, or the step failed), "busy" (the PKI lock is
        held), "reload-pending" (re-dated, but nginx did not reload) or "normalised".

        The marker goes last, so the next pass finishes one that was cut short; a file that is re-dated already is not
        made again. The CAs stay: a new client CA would invalidate every client certificate in a browser."""
        if not self.pki_normalise_pending():
            return "noop"
        clock_ok, _why = clock_verified()
        if not clock_ok:
            return "waiting"
        pending = self._paths.under("state", "crl-reload-pending")
        try:
            with self._pki_lock("clock-normalise"):
                cfg = self.config().webserver
                if _pki.server_cert_is_provisional(self._paths):
                    _pki.issue_server_cert(self._paths, dns_sans=list(cfg.dns_sans),
                                           ip_sans=list(cfg.ip_sans),
                                           days=cfg.server_cert_days, keep_key=True)
                if _pki.crl_is_provisional(self._paths):
                    _pki.build_crl(self._paths)
                if not self._nginx_reload_if_active():
                    runtime_fs.atomic_write(self._paths, pending, "reload-pending\n", 0o600)
                    return "reload-pending"                # marker stays; next pass reloads only
                self._safe_unlink(pending)
                _pki.clear_provisional(self._paths)      # LAST: only after everything took
                return "normalised"
        except ResourceBusy:
            return "busy"
        except Exception:
            return "waiting"

    def _apply_saved(self, result, restart_later: bool) -> ActionResult:
        """`webserver_apply` for settings just saved. `result` makes the caller's result of its result, and of the one a
        later restart ends with."""
        ar = self.webserver_apply(restart_later=True) if restart_later else self.webserver_apply()
        return webserver_restart.wrap(ar, result)

    @invalidates_snapshot
    def webserver_apply(self, automatic: bool = False, restart_later: bool = False, wait: bool = True) -> ActionResult:
        """Activate the saved config: render and validate it, promote it, reload the running nginx, verify. An invalid
        config is not promoted. Without a running nginx it starts none and says that the service needs a repair.

        A reload cannot move a listener that nginx holds between loopback and 0.0.0.0, the console's or a stack proxy's.
        When a listener does not match the saved exposure, nginx is restarted and checked again; a move that did not
        happen is reported as a failure.

        `restart_later`: the caller's own connection goes through nginx, so a restart would cut its answer off. When one
        is needed, the result is ok and `data["restart"]` holds the call that restarts, checks and returns the final
        result; the caller runs it once it has answered.

        `wait` False, for a web request that needs the result: a restart that would have to wait for the restarts of the
        last minute is refused (`webserver_restart.pause_refusal`)."""
        if not _ws.nginx_installed(self._system):
            return ActionResult(False, "nginx is not installed — required system dependency for "
                                "the production webserver", details=[_ws.NGINX_INSTALL_CMD],
                                next_commands=[_ws.NGINX_INSTALL_CMD])
        # One read of the saved settings: what is checked here is what nginx gets and what the record and the marker say,
        # whatever is saved meanwhile.
        config = self.config()
        proxies = self._stack_web_proxies(config)
        policy = self._ws_policy(proxies, config)
        if automatic and not self._ws_confirmed(policy):
            return ActionResult(False, "other web server settings are saved and not applied", data={"reason": "waits"})
        if (refused := self._ws_port_refusal(config.webserver, proxies)) is not None:
            self._ws_apply_pending_clear()            # a deferred Apply that is refused is not retried in the background
            return refused
        # With the managed firewall installed, a new or wider listener beyond loopback waits until it is protected. The
        # config is saved already: only the activation is gated.
        allowed, gate_msg, gate_cmds = self.firewall_gate_activation(
            self._prospective_nginx_ports(config))
        if not allowed:
            self._ws_apply_pending_set(policy)        # completed by the watchdog once verified
            return ActionResult(False, gate_msg, next_commands=gate_cmds,
                                data={"firewall_gate": "pending"})
        self._ws_apply_pending_clear()                # gate passed: the deferral is discharged
        # An allowed gate can still carry a warning: added here once, it is on every outcome.
        return webserver_restart.wrap(self._webserver_apply_after_gate(config.webserver, proxies, policy, restart_later,
                                                                       wait),
                                      lambda res: self._with_gate_note(res, gate_msg, gate_cmds))

    def _ws_port_refusal(self, cfg, proxies) -> ActionResult | None:
        """The refusal of an Apply or a start when another program listens where nginx is to listen
        (`webserver.port_in_use`), else None. It comes before the config is promoted."""
        if (hit := _ws.port_in_use(self._system, self._paths, cfg, proxies, self._owner_map)) is None:
            return None
        return ActionResult(False, f"Port {hit['port']} {hit['held']} in use by another program — nothing was applied",
                            details=[hit["whose"], hit["search"],
                                     "Stop that program or save another port, then try again."],
                            next_commands=[c for c in [hit["command"]] if c], data={"reason": "port-in-use", **hit})

    def _webserver_apply_after_gate(self, cfg, proxies, policy, restart_later: bool = False,
                                    wait: bool = True) -> ActionResult:
        """What `webserver_apply` does once the firewall gate allowed it. `policy`: what the record says of the two."""
        # Stage + validate BEFORE touching the live config; promote atomically only on success
        # (a failed nginx -t leaves the previous proven live config byte-for-byte intact).
        ok, msg, conf = _ws.stage_and_validate(self._system, self._paths, cfg, proxies)
        if not ok:
            return ActionResult(False, f"nginx config validation failed; previous proven configuration remains active ({msg})")
        applied, unwritten = _ws.write_config(self._paths, conf)
        if unwritten:
            return ActionResult(False, unwritten)
        # When nginx holds a listener on the other side (loopback or 0.0.0.0), a reload cannot bind the new address: it
        # keeps the old one and logs false errors. So when the last applied snapshot shows that the listener is ours
        # (the same port on the other side), skip the reload: the restart below moves it. In any doubt, reload.
        record = functools.partial(self._record_applied, applied, conf, policy)

        def _flipped(prev: dict, port, remote: bool) -> bool:
            return (prev.get("port") == int(port)
                    and _ws._is_loopback_bind(str(prev.get("bind", ""))) == remote)

        def _held_on_wrong_side(evd) -> bool:
            c, eff = evd["checks"], evd.get("effective", {})
            if (c.get("remote_listener_matches") != "ok" and eff.get("listener_scope") != "absent"
                    and _flipped(applied.get("console") or {}, cfg.port, cfg.remote_exposed)):
                return True
            want = {p.swc.stack_id: p.swc.remote for p in proxies}
            return any(p["listener_matches"] != "ok" and p["listener_scope"] != "absent"
                       and _flipped(_ws.applied_proxy(applied, p["stack_id"]), p["port"],
                                    want.get(p["stack_id"], False))
                       for p in evd.get("stack_proxies", []))

        ev = self._ws_verify(cfg, proxies)
        if not (_ws.nginx_master_active(self._paths) and _held_on_wrong_side(ev)):
            state, rmsg = _ws.reload(self._system, self._paths)
            ev = self._ws_verify(cfg, proxies)
            if state == "repair_required":
                return ActionResult(False, "config valid but the nginx service is not active — "
                                    "repair it from a shell",
                                    details=[rmsg], data=ev)
            if state == "failed":
                return ActionResult(False, f"nginx reload failed: {rmsg}", data=ev)
        # A reload that reports success can leave the old listener in place, the console's or a stack proxy's. When one
        # does not match, restart (which frees the sockets) and verify again.
        def _listeners_ok(evd) -> bool:
            c = evd["checks"]
            return (c.get("remote_listener_matches") == "ok"
                    and c.get("stack_listener_matches", "ok") == "ok")

        if _listeners_ok(ev):
            # Promoted, reloaded and the listeners match: record the policy. After a failure the old record stays.
            record()
            return ActionResult(True, "webserver configuration applied and nginx reloaded", data=ev)
        # The console's unit cannot reach the user bus (`InaccessiblePaths`): a compromised console must not command
        # systemd. So it asks the restart watcher: a request file, the path unit lhpc-nginx-restart.path, and a unit
        # whose Conflicts= and OnSuccess= stop and start nginx.
        if os.environ.get("INVOCATION_ID"):
            if (refused := webserver_restart.watcher_refusal(self)) is not None:
                return refused
            restart = functools.partial(self._apply_via_restart_watcher, cfg, proxies, record, _listeners_ok, wait)
        else:
            restart = functools.partial(webserver_restart.by_unit, self, cfg, proxies, record, _listeners_ok)
        return webserver_restart.later(self, restart, ev) if restart_later else restart()

    def _apply_via_restart_watcher(self, cfg, proxies, record, listeners_ok, wait: bool = True) -> ActionResult:
        """The console's way to move a listener: leave the restart request, then wait (bounded) until the restart
        service claimed it and a verify shows that the listeners match. A timeout with the request still there means that
        the watcher does not run; with the request claimed, the problem is in nginx. After three restarts within a minute
        the request waits first, or is refused without `wait`."""
        req = self._paths.under(*updater_units.NGINX_RESTART_REQUEST_REL)
        try:
            if not webserver_restart.leave_request(self._paths, wait):
                return webserver_restart.pause_refusal()
        except Exception as exc:
            return ActionResult(False, f"could not queue the front-end restart request: {exc}")
        deadline = time.monotonic() + _RESTART_WATCH_WAIT_S
        ev = None
        while time.monotonic() < deadline:
            time.sleep(_RESTART_WATCH_POLL_S)
            if req.exists():
                continue                            # not yet claimed by the watcher
            if not _ws.nginx_master_active(self._paths):
                continue                            # between declarative stop and OnSuccess start
            ev = self._ws_verify(cfg, proxies)
            if listeners_ok(ev):
                record()
                return ActionResult(
                    True, "webserver configuration applied; nginx restarted via the restart watcher", data=ev)
        if req.exists():
            # The watcher never claimed the request: it is dead or not enabled. Remove OUR stale
            # marker (nobody will consume it) and point at the integration remedy.
            try:
                runtime_fs.unlink(self._paths, req)
            except OSError:
                pass
            return ActionResult(
                False, "configuration applied, but the restart watcher never picked up the request "
                "(lhpc-nginx-restart.path inactive?) — the bind change did not take effect. Run "
                "`lhpc self-update --repair-integration`, or apply from an operator shell.",
                next_commands=["lhpc self-update --repair-integration", "lhpc webserver apply"],
                data=ev or {})
        # Claimed, but nginx (or the listeners) never came good: the integration worked — the
        # problem is on the nginx side. Nothing to remove; point at the nginx evidence.
        return ActionResult(
            False, "configuration applied and the restart watcher ran, but the listeners still do "
            "not match the desired exposure — inspect logs/lhpc-nginx-restart.log and the nginx "
            "error log (logs/nginx-error.log) / journal.",
            next_commands=["lhpc webserver logs"], data=ev or {})

    @invalidates_snapshot
    def webserver_run_restart_service(self) -> ActionResult:
        """ExecStart of `lhpc-nginx-restart.service`: claim the restart request (a rename that overwrites nothing) and
        remove it; without a request it does nothing. It does not touch nginx: the unit's Conflicts= stopped it, its
        OnSuccess= starts it. A restart can be repeated without harm, so a claim that a crashed run left is removed and
        the claim tried again."""
        req = self._paths.under(*updater_units.NGINX_RESTART_REQUEST_REL)
        inflight = self._paths.under(*updater_units.NGINX_RESTART_INFLIGHT_REL)
        webserver_restart.note_start(self._paths)          # before the claim: who sees the request gone, sees the start
        for attempt in (1, 2):
            try:
                runtime_fs.rename_leaf(self._paths, req, inflight, replace=False)
                break
            except FileNotFoundError:
                return ActionResult(True, "No nginx-restart request to service (stray start) — "
                                    "nothing consumed.", data={"noop": True})
            except FileExistsError:
                if attempt == 2:
                    return ActionResult(False, "Could not claim the restart request: a stale "
                                        "in-flight record persists.", data={"claim_failed": True})
                try:
                    runtime_fs.unlink(self._paths, inflight)   # crashed prior run's breadcrumb
                except OSError as exc:
                    return ActionResult(False, f"Could not clear a stale in-flight record: {exc}",
                                        data={"claim_failed": True})
            except Exception as exc:
                return ActionResult(False, f"Could not claim the restart request: {exc}",
                                    data={"claim_failed": True})
        try:
            runtime_fs.unlink(self._paths, inflight)
        except OSError:
            pass                                    # breadcrumb only; the restart still proceeds
        return ActionResult(True, "nginx-restart request consumed — systemd now starts a fresh "
                            "lhpc-nginx.", data={"consumed": True})

    @invalidates_snapshot
    def webserver_start_service(self) -> ActionResult:
        """The operator's start: validate and promote the nginx config, then enable and start the rootless nginx user
        unit. It refuses in a managed unit: the console starts no listener. The operator runs it once after `init`."""

        if os.environ.get("INVOCATION_ID"):
            return ActionResult(False, "refusing to start nginx from a managed unit — run "
                                "`lhpc webserver start-service` from an interactive operator shell")
        if not _ws.nginx_installed(self._system):
            return ActionResult(False, "nginx is not installed", details=[_ws.NGINX_INSTALL_CMD],
                                next_commands=[_ws.NGINX_INSTALL_CMD])
        config = self.config()
        proxies = self._stack_web_proxies(config)
        cfg = config.webserver
        # Only a config with TLS needs a server certificate: with http on the console and every proxy none is needed.
        if _ws.tls_required(cfg, proxies) and not _pki.pki_status(
                self._paths)["server_cert"].get("present"):
            return ActionResult(False, "no HTTPS server certificate — run `lhpc webserver init` "
                                "first", next_commands=["lhpc webserver init"])
        if (refused := self._ws_port_refusal(cfg, proxies)) is not None:
            return refused
        allowed, gate_msg, gate_cmds = self.firewall_gate_activation(
            self._prospective_nginx_ports(config))
        if not allowed:
            return ActionResult(False, gate_msg, next_commands=gate_cmds,
                                data={"firewall_gate": "pending"})
        return self._with_gate_note(self._start_service_after_gate(config, proxies),
                                    gate_msg, gate_cmds)

    def _start_service_after_gate(self, config, proxies) -> ActionResult:
        """What `webserver_start_service` does once the firewall gate allowed it."""
        cfg = config.webserver
        ok, msg, conf = _ws.stage_and_validate(self._system, self._paths, cfg, proxies)
        if not ok:
            return ActionResult(False, f"nginx config invalid — not starting ({msg})")
        applied = _ws.promote_config(self._paths, conf)
        was_running = _ws.nginx_master_active(self._paths)
        bound = _ws.NGINX_START_TIMEOUT_S
        r = self._system.runner.run(["systemctl", "--user", "enable", "--now", "lhpc-nginx.service"], bound)
        if getattr(r, "not_found", False) or r.returncode != 0:
            how = f"timed out after {bound:g} s" if getattr(r, "timed_out", False) else f"systemctl rc {r.returncode}"
            return ActionResult(False, f"could not enable/start lhpc-nginx.service ({how})",
                                details=[((r.stderr or r.stdout).strip().splitlines() or ["systemctl failed"])[-1]],
                                next_commands=["systemctl --user enable --now lhpc-nginx.service"])
        if was_running:
            # `enable --now` neither restarts nor reloads a running unit: restart it so the config
            # just promoted is the one serving (a restart also rebinds a moved listener).
            rstate, rmsg = _ws.restart(self._system, self._paths)
            if rstate != "restarted":
                return ActionResult(False, f"nginx restart failed: {rmsg}",
                                    next_commands=["systemctl --user restart lhpc-nginx.service",
                                                   "lhpc webserver logs"])
        ev = self._ws_verify(cfg, proxies)
        # As in apply: only a start whose listeners match is a success and records the policy.
        if not (ev["checks"].get("remote_listener_matches") == "ok"
                and ev["checks"].get("stack_listener_matches", "ok") == "ok"):
            scope = ev.get("effective", {}).get("listener_scope", "unknown")
            return ActionResult(False, f"nginx started but its listeners do not match the "
                                f"configuration (console listener '{scope}')",
                                next_commands=["lhpc webserver logs"], data=ev)
        self._record_applied(applied, conf, self._ws_policy(proxies, config))
        # From the console's own scheme and exposure: no fixed https, and not the bind address 0.0.0.0.
        urls = _ws.console_urls(cfg)
        return ActionResult(True, f"nginx enabled + started — console at {urls[0]}",
                            details=[f"  {u}" for u in urls[1:]], data=ev)

    def webserver_log_tail(self, source: str = "error", lines: int = 300):
        """(path, last lines) of nginx's error log, or with `source="access"` of its access log. Any other `source`
        gives the error log, so it cannot name another file. A link gives no lines."""
        const = _ws._ACC_LOG if source == "access" else _ws._ERR_LOG
        try:
            n = max(1, min(int(lines), 5000))             # clamp to a sane bounded range
        except (TypeError, ValueError):
            n = 300
        try:
            p = self._paths.under(*const)
        except PathContainmentError:
            return "", []
        if p.is_symlink() or (p.exists() and not p.is_file()):
            return str(p), []
        return str(p), runtime_fs.tail(self._paths, p, n)
