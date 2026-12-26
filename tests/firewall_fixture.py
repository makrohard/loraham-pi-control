"""Shared firewall test helpers (a plain helper module, not a test module): the candidate builders, the helper's
programmable system seam, a simulated kernel table, the ownership metadata seed, the expected live listing of a
model, and a box (`Lab`) whose firewall files the real helper writes and the real controller reads."""

from __future__ import annotations

import json
import os
import time

import radios_fixture
from seams import entry_args, exe

from lhpc.core import config as cfgmod
from lhpc.core import firewall as fw
from lhpc.core import firewall_helper as fh
from lhpc.core import instances, radios
from lhpc.core import service_firewall as sf
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService


def _ep(**over):
    e = {"id": "meshtastic.api.tcp-4403", "proto": "tcp", "family": "ipv4",
         "addr": "0.0.0.0", "port": 4403, "allow_cidrs": [],
         "selected": False, "deny_default": True, "auth": "none", "band": ""}
    e.update(over)
    return e


def _candidate(**over):
    c = {
        "schema": fw.CANDIDATE_SCHEMA,
        "mode": "secure-default",
        "endpoints": [
            _ep(),
            _ep(id="kiss.tnc.tcp-8001", port=8001, deny_default=False, selected=True,
                allow_cidrs=["192.168.178.0/24"]),
        ],
        "proxy_ingress": [
            {"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 8443,
             "allow_cidrs": ["192.168.178.0/24"]},
        ],
        "ap": {"enabled": False, "interface": "", "cidr": ""},
        "extra_allow": [],
    }
    c.update(over)
    return c


class _FakeSys:
    """Programmable Sys seam. `nft -j list table` serves a listing the TEST precomputes for
    the exact model the operation will resolve (ownership id is pre-seeded),
    so live verification runs the REAL comparison code end to end."""

    def __init__(self):
        self.calls = []
        self.loaded_text = None
        self.listing = None                      # JSON text served AFTER a load (or if preexisting)
        # Model reality: a first apply sees NO table until it loads one. `preexisting=True` means
        # the table is present BEFORE any load (a foreign/re-apply/reset scenario). `nft -f` sets
        # `_loaded`. This lets op_apply's entry checks (mint-after-absence-proof; refuse an owned
        # table with a missing snapshot) see the correct pre-load state.
        self.preexisting = False
        self._loaded = False
        self.tables_listing = {"nftables": [{"table": {"family": "inet", "name": "lhpc"}}]}

    def run(self, argv, timeout=30.0, stdin_text=None):
        self.calls.append(argv)
        if argv[:3] == ["nft", "-c", "-f"]:
            return 0, "", ""
        if argv[:2] == ["nft", "-f"]:
            self.loaded_text = stdin_text
            self._loaded = True
            return 0, "", ""
        if argv[:4] == ["nft", "-j", "list", "table"]:
            if self.listing is None or not (self._loaded or self.preexisting):
                return 1, "", "Error: No such file or directory"
            return 0, self.listing, ""
        if argv[:4] in (["nft", "-j", "list", "ruleset"], ["nft", "-j", "list", "tables"]):
            # `tables_listing` is the whole ruleset (tables AND their chains); `list tables`
            # answers with the table entries of it only, as nft does.
            import json as _json
            entries = self.tables_listing.get("nftables", [])
            if argv[3] == "tables":
                entries = [e for e in entries if "table" in e]
            return 0, _json.dumps({"nftables": entries}), ""
        if argv[:2] == ["nft", "destroy"]:
            self.listing = None
            self._loaded = False
            return 0, "", ""
        if argv[0] == "systemctl":
            return 0, "", ""
        return 0, "", ""

    def boot_id(self):
        return "boot-1"

    def boottime(self):
        return 1234.5

    def walltime(self):
        return 1_784_900_000.0


def _seed_meta(etc, ownership="fixedid01"):
    import json as _json
    import os as _os
    _os.makedirs(etc, exist_ok=True)
    from lhpc.core import firewall_helper as fh
    fh.atomic_write(f"{etc}/firewall.meta.json",
                    _json.dumps({"protocol": fh.PROTOCOL_VERSION,
                                 "ownership_id": ownership}), 0o644)


def _expected_live_json(cand, ownership="fixedid01", **kw):
    import json as _json
    from lhpc.core import firewall_helper as fh
    m = fh.resolve_model(cand, ownership_id=ownership, **kw)
    listing = fh.expected_listing(m)
    for i, e in enumerate(listing):                       # simulate kernel handles
        for body in e.values():
            body["handle"] = i + 1
    return _json.dumps({"nftables": [{"metainfo": {"version": "1.1.3"}}, *listing]})


class _Nft:
    """The helper's `Sys` seam over a simulated kernel table: `nft -f` loads a text, `nft -j list
    table` lists exactly the model that text was rendered from (handles as the kernel adds them),
    so the helper's real live verification decides."""

    def __init__(self, models):
        self.models = models            # rendered nft text -> the model it came from
        self.loaded = None
        self.clock = 1234.5             # seconds since boot

    def run(self, argv, timeout=30.0, stdin_text=None):
        if argv[:3] == ["nft", "-c", "-f"]:
            return 0, "", ""
        if argv[:2] == ["nft", "-f"]:
            self.loaded = stdin_text
            return 0, "", ""
        if argv[:4] in (["nft", "-j", "list", "ruleset"], ["nft", "-j", "list", "tables"]):
            tables = [{"table": {"family": "inet", "name": "lhpc"}}] if self.loaded else []
            return 0, json.dumps({"nftables": tables}), ""
        if argv[:4] == ["nft", "-j", "list", "table"]:
            if self.loaded is None:
                return 1, "", "Error: No such file or directory"
            listing = fh.expected_listing(self.models[self.loaded])
            for i, entry in enumerate(listing):
                for body in entry.values():
                    body["handle"] = i + 1
            return 0, json.dumps({"nftables": [{"metainfo": {"version": "1.1.3"}}, *listing]}), ""
        if argv[:2] == ["nft", "destroy"]:
            self.loaded = None
            return 0, "", ""
        return 0, "", ""

    def boot_id(self):
        return "boot-1"

    def boottime(self):
        return self.clock

    def walltime(self):
        return 1_784_900_000.0


def nft_table(monkeypatch):
    """An empty simulated kernel table; from here on it knows the model behind each rendered text."""
    models, real_render = {}, fh.render_nft_text

    def render(model):
        text = real_render(model)
        models[text] = model
        return text
    monkeypatch.setattr(fh, "render_nft_text", render)
    return _Nft(models)


# --- a box after its hardware's apply ----------------------------------------------------------------------

R1, R2 = radios_fixture.RADIOS
R3 = radios.Radio("r3", "ch341", "ch341-rfm98pw-433", "433", usb_serial="CHE1W433")
_REAL_OWNER = sf._owner_is_host_root
_HOST = {n: getattr(fw, n) for n in ("HELPER_DEST", "CANDIDATE_DEST", "META_DEST", "SNAPSHOT_DEST", "TRANSITION_DEST",
                                     "JOURNAL_DEST", "LOCK_DEST")} | {"RECEIPT_PATH": fw._PFX + "/run/lhpc-firewall/check.json"}
_DESTS = ("HELPER_DEST", "CANDIDATE_DEST", "META_DEST", "SNAPSHOT_DEST", "TRANSITION_DEST", "JOURNAL_DEST",
          "LOCK_DEST", "RECEIPT_PATH")


class _Sys(_FakeSys):
    """The helper's system seam with THIS boot's id and clock, so its receipt is fresh for the controller."""

    def boot_id(self):
        with open("/proc/sys/kernel/random/boot_id") as f:
            return f.read().strip()

    def boottime(self):
        return time.clock_gettime(time.CLOCK_BOOTTIME)


class _HostFs(FakeSystem):
    """Existence of the firewall artifacts from the real files under the prefix; the systemd units are present."""

    def __init__(self, host):
        super().__init__(paths=set(f"/etc/systemd/system/{u}" for u in (fw.LOADER_UNIT, fw.CHECKER_UNIT,
                                                                           fw.CHECKER_TIMER)))
        self._host = str(host)

    def exists(self, path):
        return os.path.exists(path) if path.startswith(self._host) else super().exists(path)


class Lab:
    """One box: its runtime root, the firewall files under the prefix, and the helper that applies them."""

    def __init__(self, tmp_path, monkeypatch, rows):
        self.host = tmp_path / "host"
        for name in _DESTS:                         # the LHPC_FW_PATH_PREFIX layout, as the testlab sets it
            monkeypatch.setattr(fw, name, str(self.host) + _HOST[name])
        # The real integration readers (conftest's isolation answers "absent" for every service).
        monkeypatch.setattr(ControllerService, "_fw_integration_state", sf.FirewallOpsMixin._fw_integration_state)
        monkeypatch.setattr(ControllerService, "_fw_units_enabled", sf.FirewallOpsMixin._fw_units_enabled)
        self.etc, self.run = os.path.dirname(fw.SNAPSHOT_DEST), os.path.dirname(fw.RECEIPT_PATH)
        # The helper writes as root on a box; here the test user owns the files: read them as host root.
        monkeypatch.setattr(sf, "_read_uid_map", lambda: [(0, 0, 4294967295)])
        monkeypatch.setattr(sf, "_owner_is_host_root", lambda uid, *, canonical_path: _REAL_OWNER(
            0 if uid == os.getuid() else uid, canonical_path=canonical_path))
        self.root = tmp_path / "root"
        radios_fixture.write(self.root, rows)
        self.applied = None

    def svc(self):
        return ControllerService(system=_HostFs(self.host).system, paths=Paths(runtime_root=self.root))

    def radios(self, rows):
        radios_fixture.write(self.root, rows)

    def apply(self, sysx=None, cand=None):
        """The operator's `sudo bash firewall-apply.sh`: the helper applies `cand` (default: the saved candidate).
        Returns its rc."""
        cand = self.svc().firewall_candidate() if cand is None else cand
        if not os.path.exists(fw.META_DEST):
            _seed_meta(self.etc)
        for dest, text in ((fw.HELPER_DEST, fw.helper_source()), (fw.CANDIDATE_DEST, json.dumps(cand))):
            with open(dest, "w") as f:
                f.write(text)
        old = self.applied
        carried = {}     # the helper carries the transition record while the last apply was transitional
        if old is not None and self.snapshot().get("transitional") and os.path.exists(fw.TRANSITION_DEST):
            with open(fw.TRANSITION_DEST) as f:
                carried = json.load(f)
        t_allow, t_drop = fh._transition_sets(old, cand, carried)
        sysx = sysx or _Sys()
        sysx.preexisting = old is not None
        sysx.listing = _expected_live_json(cand, transition_allow=t_allow, transition_drop=t_drop)
        rc = fh.op_apply(sysx, fw.CANDIDATE_DEST, etc_dir=self.etc, run_dir=self.run)
        if rc == fh.EXIT_OK:
            self.applied = cand
        return rc

    def snapshot(self):
        with open(fw.SNAPSHOT_DEST) as f:
            return json.load(f)

    def write(self, path, obj, mode=0o644):
        with open(path, "w") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj, sort_keys=True))
        os.chmod(path, mode)


def _remote_console(lab, bind="0.0.0.0"):
    cfgmod.save_webserver_config(Paths(runtime_root=lab.root), bind=bind, port=8443, remote_exposed=True,
                                 allowed_cidrs=["192.168.178.0/24"])


# The rendered refusals (FW-HR: exact compares, rule 10)
NOT_COVERED = "The saved listener is not covered by the applied firewall — apply the firewall, then start."


def _apply_cmds(lab):
    """The commands a start refusal names (the rendered text)."""
    return [f"lhpc firewall --script > /dev/null && sudo bash {lab.root}/config/files/firewall/firewall-apply.sh",
            "sudo systemctl start lhpc-firewall-check.service", "lhpc webserver apply"]


def _box(tmp_path, monkeypatch, rows=(R1, R2), console=True):
    """r1 + r2 configured (and the console remote), the firewall applied: the box after its hardware's apply."""
    lab = Lab(tmp_path, monkeypatch, rows)
    if console:
        _remote_console(lab)
    assert lab.apply() == fh.EXIT_OK
    assert lab.svc()._fw_integration_state() == "present"                 # anchor: every gate below really decides
    return lab


def _start(svc, sid, rid, apply=False):
    inst, why = instances.copy_of(svc, sid, rid)
    assert inst is not None, why
    return svc.start(sid, inst=inst, apply=apply)


def _gate(svc, sid, rid, render=False):
    inst, why = instances.copy_of(svc, sid, rid)
    assert inst is not None, why
    return svc.firewall_gate_stack_start(sid, inst=inst, render=render)


def _kiss(svc, values, rid="r1"):
    inst, _why = instances.copy_of(svc, "kiss", rid)
    cfgmod.update_stack_config(svc._paths, "kiss", values, inst=inst)
    svc._invalidate_config()


def _nginx_stubs(monkeypatch, svc):
    applied = []
    monkeypatch.setattr("lhpc.core.webserver.nginx_installed", lambda system: True)
    monkeypatch.setattr(svc, "_webserver_apply_after_gate",
                        lambda *_: (applied.append(1), ActionResult(True, "applied"))[1])
    return applied


def _boot(monkeypatch, svc):
    """The nginx boot gate with no wait: its summary, and the bind it promoted (None = it kept the remote config)."""
    promoted = {}
    monkeypatch.setattr(fw, "BOOT_GATE_WAIT_S", 0)
    monkeypatch.setattr("lhpc.core.webserver.stage_and_validate",
                        lambda system, paths, cfg, proxies: (promoted.__setitem__("bind", cfg.bind) or (True, "", "s")))
    monkeypatch.setattr("lhpc.core.webserver.promote_config", lambda paths, conf: promoted.__setitem__("text", conf) or {})
    r = svc.firewall_boot_gate()
    assert r.ok and promoted.get("text") == ("s" if "bind" in promoted else None), r.summary    # the text that was checked
    return r.summary, promoted.get("bind")


NET = "192.168.0.0/16"                                       # the networks the console lets in


def meshtastic_svc(tmp_path, running=(), radio_named=True, exposed=True):
    """r1 (433) and r2 (868); meshtastic runs on the radios of `running`, each process with its radio in its command
    line unless not `radio_named`."""
    radios_fixture.write(tmp_path, radios_fixture.RADIOS)
    paths = Paths(runtime_root=tmp_path)
    if exposed:
        cfgmod.save_webserver_config(paths, remote_exposed=True, bind="0.0.0.0", allowed_cidrs=(NET,))
    plain = ControllerService(system=FakeSystem().system, paths=paths)
    comp, table = plain.stack("meshtastic").component("meshtastic"), {}
    for n, rid in enumerate(running):
        inst = instances.parse_target(plain, f"meshtastic@{rid}", "start")[1]
        opt, val = instances._token(plain, comp, inst, inst.band)
        table[900 + n] = [exe(comp.process, comp.process.exec_name), *entry_args(comp.process),
                          *[a for a in comp.process.all_args if a != opt], *([opt, val] if radio_named else [])]
    return ControllerService(system=FakeSystem(cmdlines_data=table).system, paths=paths)
