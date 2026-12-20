"""Shared firewall test helpers (a plain helper module, not a test module): the candidate builders, the helper's
programmable system seam, a simulated kernel table, the ownership metadata seed and the expected live listing of a
model."""

from __future__ import annotations

import json

from lhpc.core import firewall as fw
from lhpc.core import firewall_helper as fh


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
        self.sshd = (127, "", "")       # what `sshd -G` answers: rc, stdout, stderr (no sshd here)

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
        if argv == [fh.SSHD, "-G"]:
            return self.sshd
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
