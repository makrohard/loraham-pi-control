"""Managed Firewall — candidate intent model (FW-1).

The candidate is the UNPRIVILEGED side of the two-hash truth model: pure data describing
firewall-relevant operator intent. It must be strict (unknown fields rejected — that is what
keeps nftables STRUCTURE out of unprivileged hands), bounded, and canonically hashable so the
controller can compare saved intent against a receipt's `intent_hash` without ambiguity.
"""

from __future__ import annotations

import copy
import errno
import os
import re

import pytest

import nginx_fixture
import radios_fixture
from lhpc.core import firewall as fw
from lhpc.core import runtime_fs
from lhpc.core.service_base import ActionResult
from lhpc.core.services import ControllerService

import repo_paths
from firewall_fixture import _candidate, _ep, _expected_live_json, _FakeSys, _seed_meta


# --- validation: strictness -----------------------------------------------------------------

def test_valid_candidate_has_no_errors():
    assert fw.validate_candidate(_candidate()) == []


def test_unknown_top_level_field_rejected():
    c = _candidate()
    c["surprise"] = 1
    assert any("unknown field" in e and "surprise" in e for e in fw.validate_candidate(c))


@pytest.mark.parametrize("field", ["ownership_id", "table", "chains", "hook", "priority",
                                   "policy", "rules", "comment"])
def test_nftables_structure_fields_are_unknown_fields(field):
    # The candidate must NOT contain or control fixed nftables structure or the ownership
    # identity — the root helper injects those. They are rejected as unknown, top-level AND
    # per-endpoint.
    c = _candidate()
    c[field] = "x"
    assert any("unknown field" in e for e in fw.validate_candidate(c))
    c2 = _candidate()
    c2["endpoints"][0][field] = "x"
    assert any("unknown field" in e for e in fw.validate_candidate(c2))


def test_missing_field_rejected():
    c = _candidate()
    del c["mode"]
    assert any("missing" in e and "mode" in e for e in fw.validate_candidate(c))


def test_wrong_schema_version_rejected():
    assert any("schema" in e for e in fw.validate_candidate(_candidate(schema=99)))
    assert any("mode" in e for e in fw.validate_candidate(_candidate(mode="open")))


def test_bool_typing_is_strict_and_ints_are_not_bools():
    c = _candidate()
    c["endpoints"][0]["selected"] = 1                     # int is NOT bool
    assert fw.validate_candidate(c)
    c2 = _candidate()
    c2["endpoints"][0]["port"] = True                     # bool is NOT int
    assert fw.validate_candidate(c2)


def test_bounds_ports_cidrs_and_collection_caps():
    c = _candidate()
    c["endpoints"][0]["allow_cidrs"] = ["not-a-cidr"]
    assert fw.validate_candidate(c)
    big = _candidate(endpoints=[_ep(id=f"e{i}", port=1000 + i) for i in range(fw.MAX_ENDPOINTS + 1)])
    assert any("too many" in e for e in fw.validate_candidate(big))


def test_family_address_consistency():
    c = _candidate()
    c["endpoints"][0].update(family="ipv6", addr="0.0.0.0")     # v4 addr under ipv6
    assert fw.validate_candidate(c)
    c2 = _candidate()
    c2["endpoints"][0].update(family="ipv4", addr="::")          # v6 addr under ipv4
    assert fw.validate_candidate(c2)
    c3 = _candidate()
    c3["endpoints"][0].update(family="dual", addr="*")           # dual requires wildcard
    assert fw.validate_candidate(c3) == []


def test_ap_enabled_requires_interface_and_cidr():
    c = _candidate(ap={"enabled": True, "interface": "", "cidr": ""})
    errs = fw.validate_candidate(c)
    assert any("ap" in e for e in errs)
    ok = _candidate(ap={"enabled": True, "interface": "wlan0", "cidr": "10.42.0.0/24"})
    assert fw.validate_candidate(ok) == []


def test_extra_allow_cannot_cover_a_deny_default_scope():
    # 4403/9443-class exceptions go through their endpoint checkbox (with its warning) —
    # extra_allow entries matching a deny-default endpoint's FULL scope are refused. The
    # comparison is protocol+family+addr+port, never the bare port number.
    c = _candidate(extra_allow=[{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0",
                                 "port": 4403, "port_end": 4403, "cidr": "0.0.0.0/0"}])
    assert any("deny" in e and "checkbox" in e for e in fw.validate_candidate(c))
    # Same numeric port under a DIFFERENT protocol is a different scope — allowed.
    udp = _candidate(extra_allow=[{"proto": "udp", "family": "ipv4", "addr": "0.0.0.0",
                                   "port": 4403, "port_end": 4403, "cidr": "0.0.0.0/0"}])
    assert fw.validate_candidate(udp) == []


# --- canonical hash --------------------------------------------------------------------------

def test_intent_hash_is_order_independent():
    a = _candidate()
    b = copy.deepcopy(a)
    b["endpoints"].reverse()
    b["proxy_ingress"] = list(reversed(b["proxy_ingress"]))
    assert fw.intent_hash(a) == fw.intent_hash(b)


def test_intent_hash_changes_on_any_semantic_change():
    base = fw.intent_hash(_candidate())
    assert fw.intent_hash(_candidate(mode="compatibility")) != base
    c = _candidate()
    c["endpoints"][1]["selected"] = False
    assert fw.intent_hash(c) != base
    c2 = _candidate()
    c2["endpoints"][1]["allow_cidrs"] = ["10.0.0.0/8"]
    assert fw.intent_hash(c2) != base


def test_intent_hash_refuses_invalid_candidates():
    c = _candidate()
    c["surprise"] = 1
    with pytest.raises(ValueError):
        fw.intent_hash(c)


# --- FW-2: root helper — import hygiene, validator identity, model resolution ----------------

def test_helper_imports_stdlib_only():
    """TRUST BOUNDARY: the installed helper must never import lhpc checkout code. Assert the
    module source imports only an allowlisted stdlib set. A whole-module negative invariant
    (tests/README.md rule 1 exception: no driven path proves an import that is never made); its
    behavioural twin is `test_the_helper_runs_alone_with_the_standard_library_only`."""
    import ast
    src = (repo_paths.REPO / "lhpc" / "core" / "firewall_helper.py").read_text()  # rule-1 exception
    allowed = {"hashlib", "ipaddress", "json", "re", "os", "sys", "fcntl", "subprocess",
               "time", "tempfile", "ctypes", "errno", "stat", "socket", "struct", "__future__"}
    imports = [n for n in ast.walk(ast.parse(src)) if isinstance(n, (ast.Import, ast.ImportFrom))]
    assert imports                                                    # something is checked
    for node in imports:
        if isinstance(node, ast.Import):
            for a in node.names:
                assert a.name.split(".")[0] in allowed, a.name
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[0] in allowed, node.module


@pytest.mark.needs_nonroot
def test_the_helper_runs_alone_with_the_standard_library_only(tmp_path):
    """The behavioural twin of `test_helper_imports_stdlib_only`: the helper copied alone into an
    empty directory and run by an interpreter without site-packages (`-I -S`: no lhpc, no
    third-party package) reaches its own first decision, the root refusal (`EXIT_INTERNAL`), which
    `main()` makes only after every module-level import resolved."""
    import shutil
    import subprocess
    import sys
    from lhpc.core import firewall_helper as fh
    copy = tmp_path / "firewall-helper.py"
    shutil.copyfile(repo_paths.REPO / "lhpc" / "core" / "firewall_helper.py", copy)
    r = subprocess.run([sys.executable, "-I", "-S", str(copy)], cwd=tmp_path, capture_output=True,
                       text=True, timeout=30, env={"PATH": "/usr/bin:/bin"}, check=False)
    assert (r.returncode, r.stderr) == (fh.EXIT_INTERNAL, ""), r.stderr


def test_the_controller_uses_the_helpers_validator():
    """A structure guard: the candidate schema has ONE home, the stdlib-only helper, and the console
    checks a candidate with that same validator and intent hash (no second copy to drift). The
    behaviour itself stays covered by the validation tests in this file and test_firewall_applied.py."""
    from lhpc.core import firewall_helper as fh
    assert fw.validate_candidate is fh.validate_candidate
    assert fw.intent_hash is fh.intent_hash
    assert fw.canonical_intent is fh.canonical_intent


def _resolve(cand=None, **kw):
    from lhpc.core import firewall_helper as fh
    kw.setdefault("ownership_id", "abc123")
    return fh.resolve_model(cand or _candidate(), **kw)


def test_model_rule_order_lo_then_deny_drops_before_conntrack():
    m = _resolve()
    kinds = [(r.get("match"), r.get("action"), r.get("endpoint")) for r in m["rules"]]
    assert kinds[0] == ("iif-lo", "accept", None)
    # the deny-default endpoint drop comes BEFORE ct rules so pre-established sessions die
    drop_i = next(i for i, r in enumerate(m["rules"]) if r.get("endpoint"))
    ct_i = next(i for i, r in enumerate(m["rules"]) if r.get("match") == "ct-established-related")
    assert drop_i < ct_i


def test_a_narrowed_endpoint_drops_other_sources_before_conntrack():
    # A peer removed from a selected endpoint's networks must lose its open connection too, so the
    # endpoint's network accept and its drop sit before the established accept.
    def early(model):
        rules = model["rules"]
        lo = next(i for i, r in enumerate(rules) if r.get("match") == "ct-invalid")
        hi = next(i for i, r in enumerate(rules) if r.get("match") == "ct-established-related")
        return rules[lo + 1:hi]

    scope = {"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 8001}
    assert early(_resolve()) == [
        dict(scope, action="accept", saddr="192.168.178.0/24"),
        dict(scope, action="drop", endpoint="kiss.tnc.tcp-8001"),
    ]
    c = _candidate()
    c["endpoints"][1]["allow_cidrs"] = []                       # unrestricted: nothing to cut
    assert early(_resolve(c)) == []
    c = _candidate(extra_allow=[{"proto": "tcp", "family": "ipv4", "addr": "*", "port": 8000,
                                 "port_end": 8010, "cidr": "10.0.0.0/8"}])
    assert early(_resolve(c)) == []                             # an open-port row on the port wins
    ingress = {"proto": "tcp", "family": "ipv4", "addr": "*", "port": 8001, "allow_cidrs": ["10.0.0.0/8"]}
    c = _candidate()
    c["proxy_ingress"].append(ingress)
    assert early(_resolve(c)) == []                             # a proxy page on the port wins
    assert early(_resolve(transition_allow=[ingress])) == []    # so does a transition allow
    c = _candidate()
    c["endpoints"].append(_ep(id="kiss2.tnc.tcp-8001", port=8001, deny_default=False, selected=True,
                              allow_cidrs=["10.0.0.0/8"]))
    assert early(_resolve(c)) == []                             # another row, other networks
    assert early(_resolve(_candidate(mode="compatibility"))) == []


@pytest.mark.parametrize("mode", ["secure-default", "compatibility"])
def test_a_transition_allow_never_precedes_the_drop_of_its_port(mode):
    # A transitional ruleset may still accept an old scope (transition_allow); a dropped
    # endpoint's verdict stays `denied` only because its early DROP comes first.
    c = _candidate(mode=mode)
    ep = next(e for e in c["endpoints"]
              if not e["selected"] and (mode == "compatibility" or e["deny_default"]))
    allow = [{"proto": ep["proto"], "family": ep["family"], "addr": ep["addr"], "port": ep["port"]}]
    rules = _resolve(c, transition_allow=allow)["rules"]
    drop_i = [i for i, r in enumerate(rules) if r["action"] == "drop" and r.get("endpoint") == ep["id"]]
    accept_i = [i for i, r in enumerate(rules) if r["action"] == "accept" and r.get("port") == ep["port"]]
    assert drop_i
    if mode == "secure-default":
        assert accept_i and all(drop_i[0] < i for i in accept_i)   # the transition accept exists, after the drop
    else:
        assert accept_i == []                                       # compatibility emits no transition accept

def test_secure_default_baseline_has_dhcp_client_rules_with_ap_disabled():
    m = _resolve()
    matches = {r.get("match") for r in m["rules"]}
    assert "dhcpv4-client" in matches and "dhcpv6-client" in matches
    assert not any(r.get("match", "").startswith("ap-") for r in m["rules"])    # rule-10: absence over a namespace; no value is compared by its prefix
    assert m["chain"]["policy"] == "drop"


def test_ap_rules_only_when_enabled_and_dns_on_both_protocols():
    c = _candidate(ap={"enabled": True, "interface": "wlan0", "cidr": "10.42.0.0/24"})
    m = _resolve(c)
    ap_rules = [r for r in m["rules"] if r.get("match", "").startswith("ap-")]
    assert any(r["match"] == "ap-dhcp-server" and "saddr" not in r for r in ap_rules)
    assert {r["proto"] for r in ap_rules if r["match"] == "ap-dns"} == {"udp", "tcp"}


def test_compatibility_drops_every_unselected_listener_and_no_default_drop():
    c = _candidate(mode="compatibility")
    m = _resolve(c)
    assert m["chain"]["policy"] == "accept"
    dropped = {r.get("endpoint") for r in m["rules"] if r["action"] == "drop" and r.get("endpoint")}
    assert dropped == {"meshtastic.api.tcp-4403"}       # unselected; kiss is selected
    c2 = _candidate(mode="compatibility")
    c2["endpoints"][1]["selected"] = False
    dropped2 = {r.get("endpoint") for r in _resolve(c2)["rules"]
                if r["action"] == "drop" and r.get("endpoint")}
    assert dropped2 == {"meshtastic.api.tcp-4403", "kiss.tnc.tcp-8001"}


def test_selected_endpoint_allow_is_family_and_cidr_scoped():
    m = _resolve()
    allows = [r for r in m["rules"] if r["action"] == "accept" and r.get("port") == 8001]
    assert allows and all(r["family"] == "ipv4" for r in allows)
    assert {r.get("saddr") for r in allows} == {"192.168.178.0/24"}


def test_ownership_comment_and_model_hash_sensitivity():
    from lhpc.core import firewall_helper as fh
    m1, m2 = _resolve(), _resolve(ownership_id="other")
    assert m1["comment"] == "lhpc-owned:abc123"
    assert fh.model_hash(m1) != fh.model_hash(m2)          # ownership is part of the model
    m3 = _resolve(_candidate(mode="compatibility"))
    assert fh.model_hash(m3) != fh.model_hash(m1)


def test_transition_scopes_extend_drops_and_allows():
    old = [{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 9001}]
    m = _resolve(transition_drop=old)
    assert any(r.get("transition") and r["action"] == "drop" and r["port"] == 9001
               for r in m["rules"])
    m2 = _resolve(transition_allow=[{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0",
                                     "port": 8443, "allow_cidrs": ["192.168.178.0/24"]}])
    assert any(r["action"] == "accept" and r.get("port") == 8443 for r in m2["rules"])


# --- FW-2: nft builders vs LIVE round-trip fixture -------------------------------------------
# tests/data/nft_live_roundtrip.json is a REAL `nft -j list table inet lhpc` capture from
# nftables 1.1.3, produced by loading render_nft_text() of exactly the model below into a
# throwaway network namespace (load -> capture -> destroy). CI compares structurally without
# root; the live verification phase re-proves it on hardware.

def _roundtrip_model():
    from lhpc.core import firewall_helper as fh
    cand = _candidate(ap={"enabled": True, "interface": "wlan0", "cidr": "10.42.0.0/24"})
    return fh.resolve_model(
        cand, ownership_id="tid",
        transition_drop=[{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 9001}],
        transition_allow=[{"proto": "tcp", "family": "ipv4", "addr": "*", "port": 8446,
                           "allow_cidrs": ["192.168.178.0/24"]}])


def _roundtrip_live() -> str:
    return (repo_paths.DATA / "nft_live_roundtrip.json").read_text()


def test_expected_listing_matches_live_roundtrip_fixture():
    from lhpc.core import firewall_helper as fh
    live = _roundtrip_live()
    verdict, detail = fh.compare_live(live, _roundtrip_model())
    assert (verdict, detail) == ("verified", "")


def test_a_single_host_source_matches_nfts_bare_address_listing():
    # nft lists a full-length source prefix (/32, /128) as the bare address, so an allowed
    # network of one host must be expected that way or every apply fails its live check.
    import json as _json
    from lhpc.core import firewall_helper as fh
    one = "192.168.178.5/32"
    cand = _candidate(ap={"enabled": True, "interface": "wlan0", "cidr": "10.42.0.0/24"})
    cand["endpoints"][1]["allow_cidrs"] = [one]
    cand["proxy_ingress"][0]["allow_cidrs"] = [one]
    model = fh.resolve_model(
        cand, ownership_id="tid",
        transition_drop=[{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 9001}],
        transition_allow=[{"proto": "tcp", "family": "ipv4", "addr": "*", "port": 8446,
                           "allow_cidrs": [one]}])
    net = _json.dumps({"prefix": {"addr": "192.168.178.0", "len": 24}})
    live = _json.dumps(_json.loads(_roundtrip_live())).replace(net, '"192.168.178.5"')
    assert fh.compare_live(live, model) == ("verified", "")
    assert fh._cidr_right("fd00::5/128") == "fd00::5"
    assert fh._cidr_right("fd00::/64") == {"prefix": {"addr": "fd00::", "len": 64}}


def test_compare_live_verdict_matrix():
    import json as _json
    from lhpc.core import firewall_helper as fh
    m = _roundtrip_model()
    live = _json.loads(_roundtrip_live())

    extra = _json.loads(_json.dumps(live))               # a foreign rule appended -> mismatch
    extra["nftables"].append({"rule": {"family": "inet", "table": "lhpc", "chain": "input",
                                       "handle": 999, "expr": [{"accept": None}]}})
    assert fh.compare_live(_json.dumps(extra), m)[0] == "mismatch"

    missing = _json.loads(_json.dumps(live))             # a baseline rule removed -> mismatch
    del missing["nftables"][5]
    assert fh.compare_live(_json.dumps(missing), m)[0] == "mismatch"

    foreign = _json.loads(_json.dumps(live))             # ownership comment changed -> not-owned
    for e in foreign["nftables"]:
        if "table" in e:
            e["table"]["comment"] = "someone-else"
    assert fh.compare_live(_json.dumps(foreign), m)[0] == "not-owned"

    assert fh.compare_live(_json.dumps({"nftables": []}), m)[0] == "missing-table"
    assert fh.compare_live("not json", m)[0] == "error"

    counters = _json.loads(_json.dumps(live))            # counter atom is volatile -> verified
    for e in counters["nftables"]:
        if "rule" in e:
            e["rule"]["expr"].insert(len(e["rule"]["expr"]) - 1, {"counter": {"packets": 5, "bytes": 1}})
            break
    assert fh.compare_live(_json.dumps(counters), m)[0] == "verified"


def test_wildcard_binds_scope_by_family_never_daddr():
    from lhpc.core import firewall_helper as fh
    text = fh.render_nft_text(_roundtrip_model())
    assert "daddr 0.0.0.0" not in text and "daddr ::" not in text
    assert "meta nfproto ipv4 tcp dport 4403 drop" in text
    # nft canonicalizes nfproto away when a same-family saddr match exists — the builder
    # must not emit it there or live comparison would forever mismatch.
    assert "meta nfproto ipv4 ip saddr" not in text


# tests/data/nft_live_onehost.json is a REAL `nft -j list table inet lhpc` capture from nftables 1.1.3, taken the
# same way from render_nft_text() of the model below (an `unshare -Urn` namespace: load -> capture -> gone). nft
# lists a one-host source (/32, /128) as the bare address, not as a prefix.

def test_one_host_sources_match_the_live_listing():
    from lhpc.core import firewall_helper as fh
    host_rows = [{"proto": "tcp", "family": fam, "addr": "*", "port": 8792, "port_end": 8792, "cidr": cidr}
                 for fam, cidr in (("ipv4", "192.168.1.5/32"), ("ipv6", "fd00::5/128"))]
    cand = _candidate(
        endpoints=[_ep(), _ep(id="kiss.tnc.tcp-8001", port=8001, deny_default=False, selected=True,
                              allow_cidrs=["127.0.0.1/32"])],
        proxy_ingress=[{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 8443,
                        "allow_cidrs": ["192.168.1.5/32"]}],
        extra_allow=host_rows)
    assert fw.validate_candidate(cand) == []
    live = (repo_paths.DATA / "nft_live_onehost.json").read_text()
    assert fh.compare_live(live, fh.resolve_model(cand, ownership_id="tid")) == ("verified", "")


# --- FW-2: helper runtime — operations, receipt, lock, recovery, SSH resolution --------------

def _atomic_writers():
    from lhpc.core import firewall_helper as fh
    from lhpc.core import service_firewall as sf
    return [fh.atomic_write, sf._atomic_write_script]


@pytest.mark.parametrize("which", [0, 1], ids=["helper-atomic_write", "service-atomic_write_script"])
def test_atomic_write_leaves_no_temp_file_when_the_write_fails(tmp_path, monkeypatch, which):
    import errno
    import os as _os
    write = _atomic_writers()[which]
    def eio(fd):
        raise OSError(errno.EIO, "I/O error")
    monkeypatch.setattr(_os, "fsync", eio)
    with pytest.raises(OSError):
        write(str(tmp_path / "f"), "data", 0o644)
    assert sorted(p.name for p in tmp_path.iterdir()) == []


@pytest.mark.parametrize("which", [0, 1], ids=["helper-atomic_write", "service-atomic_write_script"])
def test_atomic_write_writes_the_whole_payload_under_short_writes(tmp_path, monkeypatch, which):
    import os as _os
    write = _atomic_writers()[which]
    real = _os.write
    monkeypatch.setattr(_os, "write", lambda fd, b: real(fd, b[:1]))
    write(str(tmp_path / "f"), "payload-" * 10, 0o644)
    assert (tmp_path / "f").read_text() == "payload-" * 10


@pytest.mark.contract
@pytest.mark.safety("firewall-fail-closed")
def test_apply_happy_path_writes_snapshot_and_verified_receipt(tmp_path):
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)
    cpath = tmp_path / "cand.json"
    cpath.write_text(_json.dumps(cand))
    rc = fh.op_apply(sysx, str(cpath), etc_dir=etc, run_dir=run)
    assert rc == fh.EXIT_OK
    snap = _json.loads((tmp_path / "etc" / "firewall.snapshot.json").read_text())
    assert snap["intent_hash"] == fw.intent_hash(cand)     # helper hash == controller hash
    assert snap["model_hash"] == fh.model_hash(snap["model"])
    assert snap["nft_text"] == fh.render_nft_text(snap["model"])
    receipt = _json.loads((tmp_path / "run" / "check.json").read_text())
    assert receipt["verdict"] == "verified" and receipt["boot_id"] == "boot-1"
    assert receipt["intent_hash"] != receipt["model_hash"]  # two DISTINCT hashes
    assert not (tmp_path / "etc" / "firewall.journal.json").exists()


def test_apply_transition_then_cleanup(tmp_path, capsys):
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    sysx = _FakeSys()
    c1 = _candidate()
    p1 = tmp_path / "c1.json"
    p1.write_text(_json.dumps(c1))
    sysx.listing = _expected_live_json(c1)
    assert fh.op_apply(sysx, str(p1), etc_dir=etc, run_dir=run) == fh.EXIT_OK

    c2 = _candidate()                                     # proxy moves 8443 -> 9444
    c2["proxy_ingress"][0]["port"] = 9444
    old_ing = [{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 8443,
                "allow_cidrs": ["192.168.178.0/24"]}]
    sysx.listing = _expected_live_json(c2, transition_allow=old_ing)
    p2 = tmp_path / "c2.json"
    p2.write_text(_json.dumps(c2))
    assert fh.op_apply(sysx, str(p2), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    receipt = _json.loads((tmp_path / "run" / "check.json").read_text())
    assert receipt["transitional"] is True                # old ingress preserved -> amber
    said = capsys.readouterr().out                        # nothing to run, unless the old rules stay
    assert "TRANSITIONAL" in said and "LHPC removes them itself" in said
    assert said.index("If they stay") < said.index("cleanup command")
    assert (tmp_path / "etc" / "firewall.transition.json").exists()
    assert "8443" in ((tmp_path / "etc" / "firewall.snapshot.json").read_text())

    sysx.listing = _expected_live_json(c2)                # cleanup: final model only
    assert fh.op_apply(sysx, str(p2), cleanup=True, etc_dir=etc, run_dir=run) == fh.EXIT_OK
    receipt = _json.loads((tmp_path / "run" / "check.json").read_text())
    assert receipt["transitional"] is False
    assert not (tmp_path / "etc" / "firewall.transition.json").exists()
    said = capsys.readouterr().out
    assert "applied and live-verified" in said and "TRANSITIONAL" not in said

# A repeated apply while a transition cleanup is pending: the transition record carries the
# scopes the last apply preserved, so they stay until --cleanup.
_OLD_8443 = {"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 8443,
             "allow_cidrs": ["192.168.178.0/24"]}
_OLD_4403 = {"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 4403, "allow_cidrs": []}


def _with_proxy(port, cidrs=("192.168.178.0/24",), **over):
    c = _candidate(**over)
    c["proxy_ingress"] = [{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": port,
                           "allow_cidrs": list(cidrs)}]
    return c


def _moves(kind):
    """(C1, C2, listing keywords for C2) of one move that leaves a transition scope behind."""
    if kind == "allow":                                   # secure default: proxy 8443 -> 9444
        return _candidate(), _with_proxy(9444), {"transition_allow": [_OLD_8443]}
    c1 = _candidate(mode="compatibility")                 # an unselected listener 4403 -> 4404
    c2 = _candidate(mode="compatibility")
    c2["endpoints"][0] = _ep(id="meshtastic.api.tcp-4404", port=4404)
    return c1, c2, {"transition_drop": [_OLD_4403]}


class _Box:
    """One etc/run pair and the fake system; apply(cand, **listing_kw) serves the listing of
    exactly that model and returns the helper's rc."""

    def __init__(self, tmp_path):
        self.tmp, self.etc, self.run = tmp_path, str(tmp_path / "etc"), str(tmp_path / "run")
        _seed_meta(self.etc)
        self.sysx = _FakeSys()
        self.record = tmp_path / "etc" / "firewall.transition.json"
        self.snapshot = tmp_path / "etc" / "firewall.snapshot.json"

    def apply(self, cand, *, cleanup=False, **listing_kw):
        import json as _json
        from lhpc.core import firewall_helper as fh
        p = self.tmp / "cand.json"
        p.write_text(_json.dumps(cand))
        self.sysx.listing = _expected_live_json(cand, **listing_kw)
        return fh.op_apply(self.sysx, str(p), cleanup=cleanup, etc_dir=self.etc, run_dir=self.run)

    def receipt(self):
        import json as _json
        return _json.loads((self.tmp / "run" / "check.json").read_text())


@pytest.mark.parametrize("kind", ["allow", "drop"])
def test_a_repeated_apply_keeps_the_transition_until_cleanup(tmp_path, kind):
    import json as _json
    from lhpc.core import firewall_helper as fh
    box = _Box(tmp_path)
    c1, c2, kept = _moves(kind)
    assert box.apply(c1) == fh.EXIT_OK
    assert box.apply(c2, **kept) == fh.EXIT_OK
    assert box.apply(c2, **kept) == fh.EXIT_OK            # again, the cleanup still pending
    assert box.receipt()["transitional"] is True
    record = _json.loads(box.record.read_text())
    assert record["old_allow"] == kept.get("transition_allow", [])
    assert record["old_drop"] == kept.get("transition_drop", [])
    assert _json.loads(box.snapshot.read_text())["transitional"] is True

    assert box.apply(c2, cleanup=True) == fh.EXIT_OK      # the cleanup ends it
    assert box.receipt()["transitional"] is False
    assert not box.record.exists()


@pytest.mark.parametrize("case", ["absent", "stale"])
def test_the_transition_record_is_read_only_after_a_transitional_apply(tmp_path, case):
    from lhpc.core import firewall_helper as fh
    box = _Box(tmp_path)
    c1, c2, kept = _moves("allow")
    assert box.apply(c1) == fh.EXIT_OK
    assert box.apply(c2, **kept) == fh.EXIT_OK
    saved = box.record.read_text()
    if case == "absent":                                  # no record: nothing is carried
        box.record.unlink()
    else:                                                 # a record left after the cleanup
        assert box.apply(c2, cleanup=True) == fh.EXIT_OK
        box.record.write_text(saved)
    assert box.apply(c2) == fh.EXIT_OK                    # the final listing only
    assert box.receipt()["transitional"] is False


_NO_CIDRS = '{"old_allow": [{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 8443}]}'


# A recorded allowance without its source CIDRs would read as open to everyone.
@pytest.mark.parametrize("text", ["not json", "[]", _NO_CIDRS, '{"old_drop": [7001]}'],
                         ids=["not-json", "list", "allow-without-cidrs", "drop-not-object"])
def test_an_unreadable_transition_record_refuses_the_apply(tmp_path, capsys, text):
    from lhpc.core import firewall_helper as fh
    box = _Box(tmp_path)
    c1, c2, kept = _moves("allow")
    assert box.apply(c1) == fh.EXIT_OK
    assert box.apply(c2, **kept) == fh.EXIT_OK
    box.record.write_text(text)
    snap = box.snapshot.read_bytes()
    n_loads = sum(1 for a in box.sysx.calls if a[:2] == ["nft", "-f"])
    capsys.readouterr()
    assert box.apply(c2, **kept) == fh.EXIT_INTERNAL
    out = capsys.readouterr().out.lower()
    assert "transition record" in out and "cleanup" in out
    assert sum(1 for a in box.sysx.calls if a[:2] == ["nft", "-f"]) == n_loads   # nothing loaded
    assert box.snapshot.read_bytes() == snap
    assert box.apply(c2, cleanup=True) == fh.EXIT_OK      # the cleanup is the way out
    assert not box.record.exists()


def test_transition_sets_carry_and_filter_the_recorded_scopes():
    from lhpc.core import firewall_helper as fh
    allow_7000 = dict(_OLD_8443, port=7000)
    drop_7001 = dict(_OLD_4403, port=7001)
    c = _candidate()
    # Carried scopes no candidate sets itself are kept.
    assert fh._transition_sets(c, c, {"old_allow": [allow_7000], "old_drop": [drop_7001]}) == (
        [allow_7000], [drop_7001])
    # The new candidate's own ingress / unselected scope wins over a carried one.
    new = _with_proxy(8443)
    new["endpoints"].append(_ep(id="x.tcp-7001", port=7001))
    t_allow, t_drop = fh._transition_sets(_with_proxy(9444), new,
                                          {"old_allow": [_OLD_8443], "old_drop": [drop_7001]})
    assert [a["port"] for a in t_allow] == [9444] and drop_7001 not in t_drop
    # A one-apply-old record: the OLD candidate's scope for the same key is the current one.
    narrow = _with_proxy(8443, ["10.1.2.0/24"])            # old lists 8443, the new one does not
    broad = dict(_OLD_8443, allow_cidrs=["10.0.0.0/8"])
    t_allow, _ = fh._transition_sets(narrow, _with_proxy(9555), {"old_allow": [broad]})
    assert t_allow == [narrow["proxy_ingress"][0]]
    selects = _candidate()                                 # old leaves 4403 unselected, new selects it
    selects["endpoints"][0] = _ep(selected=True)
    _, t_drop = fh._transition_sets(_candidate(), selects, {"old_drop": [_OLD_4403]})
    assert [d["port"] for d in t_drop] == [4403]
    assert fh._transition_sets(None, c, {"old_allow": [allow_7000]}) == ([], [])


def test_a_stale_transition_record_never_reopens_a_narrowed_scope(tmp_path):
    # A record one apply old (a journal without the record field was recovered) must not
    # bring back a scope the last apply had narrowed.
    import json as _json
    from lhpc.core import firewall_helper as fh
    box = _Box(tmp_path)
    narrow = ["10.1.2.0/24"]
    c1, c2, c3, c4 = (_with_proxy(8443, ["10.0.0.0/8"]), _with_proxy(9444, narrow),
                      _with_proxy(8443, narrow), _with_proxy(9555, narrow))
    assert box.apply(c1) == fh.EXIT_OK
    assert box.apply(c2, transition_allow=c1["proxy_ingress"]) == fh.EXIT_OK
    c2_record = box.record.read_text()                    # holds 8443 from 10.0.0.0/8
    assert box.apply(c3, transition_allow=c2["proxy_ingress"]) == fh.EXIT_OK
    box.record.write_text(c2_record)                      # the crash state
    only_narrow = [{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 8443,
                    "allow_cidrs": narrow}]
    assert box.apply(c4, transition_allow=only_narrow) == fh.EXIT_OK
    assert _json.loads(box.record.read_text())["old_allow"] == only_narrow
    model = _json.loads(box.snapshot.read_text())["model"]
    assert [r.get("saddr") for r in model["rules"]
            if r["action"] == "accept" and r.get("port") == 8443] == narrow


@pytest.mark.contract
@pytest.mark.safety("firewall-fail-closed")
def test_apply_refuses_invalid_candidate_and_not_owned_table(tmp_path):
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    sysx = _FakeSys()
    bad = tmp_path / "bad.json"
    bad.write_text(_json.dumps({"schema": 1}))
    assert fh.op_apply(sysx, str(bad), etc_dir=etc, run_dir=run) == fh.EXIT_CANDIDATE
    assert not (tmp_path / "etc" / "firewall.snapshot.json").exists()

    cand = _candidate()
    good = tmp_path / "good.json"
    good.write_text(_json.dumps(cand))
    foreign = _expected_live_json(cand, ownership="SOMEONE-ELSE")
    sysx.listing = foreign
    sysx.preexisting = True                                # a foreign table is live BEFORE apply
    assert fh.op_apply(sysx, str(good), etc_dir=etc, run_dir=run) == fh.EXIT_NOT_OWNED
    assert not (tmp_path / "etc" / "firewall.snapshot.json").exists()


def test_secure_default_apply_never_depends_on_sshd(tmp_path):
    # SSH is an open-port row like any other: an apply with sshd unknown proceeds, and the helper
    # never asks sshd or ss.
    import json as _json
    from lhpc.core import firewall_helper as fh

    class _NoSshd(_FakeSys):
        def run(self, argv, timeout=30.0, stdin_text=None):
            if argv[0] in ("sshd", "ss"):
                self.calls.append(argv)
                return 1, "", "no sshd"
            return super().run(argv, timeout, stdin_text)

    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    sysx = _NoSshd()
    cand = _candidate()
    sysx.listing = _expected_live_json(cand)
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    assert [a for a in sysx.calls if a[0] in ("sshd", "ss")] == []


def test_check_verdicts_and_busy_leaves_receipt_untouched(tmp_path, monkeypatch):
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_OK

    mutated = _json.loads(sysx.listing)                   # foreign rule appended -> mismatch
    mutated["nftables"].append({"rule": {"family": "inet", "table": "lhpc",
                                         "chain": "input", "handle": 99,
                                         "expr": [{"accept": None}]}})
    sysx.listing = _json.dumps(mutated)
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    receipt = _json.loads((tmp_path / "run" / "check.json").read_text())
    assert receipt["verdict"] == "mismatch"

    # BUSY: another operation holds the lock -> EXIT_BUSY and the receipt is NOT rewritten.
    before = (tmp_path / "run" / "check.json").read_text()
    lock = fh.OperationLock(f"{etc}/.firewall.lock")
    assert lock.acquire(wait=True)
    real_acquire = fh.OperationLock.acquire              # the real lock, a 0.05 s wait (the default
    monkeypatch.setattr(fh.OperationLock, "acquire",    # timeout is bound at definition time)
                        lambda self, wait=True, timeout=None: real_acquire(self, wait, 0.05))
    try:
        assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_BUSY
    finally:
        lock.release()
    assert (tmp_path / "run" / "check.json").read_text() == before


def test_recovery_finishes_promoted_apply_forward(tmp_path):
    # P2-1 main crash boundary: the snapshot was atomically PROMOTED (canonical == new hash) but
    # the process crashed BEFORE the journal was removed. Recovery must see the expected new
    # canonical hash and finish forward safely (re-load + drop the journal).
    import hashlib
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    canon = (tmp_path / "etc" / "firewall.snapshot.json").read_text()
    new_hash = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    fh.atomic_write(f"{etc}/firewall.journal.json", _json.dumps(
        {"op": "apply", "txid": "t", "phase": "snapshot-staged", "old_snapshot": None,
         "old_hash": "", "new_hash": new_hash,
         "staged": f"{etc}/firewall.snapshot.json.staging-t"}), 0o600)
    sysx.loaded_text = None
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_OK
    assert sysx.loaded_text is not None                    # recovery re-loaded the promoted snapshot
    assert not (tmp_path / "etc" / "firewall.journal.json").exists()


def test_recovery_rolls_back_unpromoted_apply(tmp_path):
    # P2-1: journal at snapshot-staged but the canonical snapshot is NOT the new one (promotion
    # never happened) -> discard the staging file, keep the old canonical, drop the journal.
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    old_canon = (tmp_path / "etc" / "firewall.snapshot.json").read_text()
    staged = f"{etc}/firewall.snapshot.json.staging-t2"
    fh.atomic_write(staged, _json.dumps({"stale": True}), 0o644)
    fh.atomic_write(f"{etc}/firewall.journal.json", _json.dumps(
        {"op": "apply", "txid": "t2", "phase": "snapshot-staged",
         "old_snapshot": _json.loads(old_canon), "old_hash": "x",
         "new_hash": "deadbeef", "staged": staged}), 0o600)
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_OK
    assert not (tmp_path / "etc" / "firewall.journal.json").exists()
    import os as _os
    assert not _os.path.exists(staged)                     # staging discarded
    # canonical snapshot preserved (the old one, never overwritten before promotion)
    assert (tmp_path / "etc" / "firewall.snapshot.json").read_text() == old_canon


def test_recovery_tears_down_an_unpromoted_first_install_table(tmp_path):
    # An interrupted FIRST install (journal at snapshot-staged, no old snapshot to reload, no
    # canonical snapshot yet) rolls back by destroying the unverified table we own — with the
    # `table` keyword, or nft rejects the command and the table stays live behind a "recovered".
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)                                       # ownership metadata (fixedid01)
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(_candidate())      # our owned table IS live...
    sysx.preexisting = True                               # ...before this run loaded anything
    destroyed = []
    orig = sysx.run
    sysx.run = lambda argv, **kw: (destroyed.append(argv) if argv[:2] == ["nft", "destroy"]
                                   else None, orig(argv, **kw))[1]
    fh.atomic_write(f"{etc}/firewall.journal.json", _json.dumps(
        {"op": "apply", "txid": "t1", "phase": "snapshot-staged", "old_snapshot": None,
         "old_hash": "", "new_hash": "deadbeef", "staged": f"{etc}/firewall.snapshot.json.staging-t1"}), 0o600)
    # recovered (journal gone, table destroyed); the check then reports the truthful state of a
    # box with NO accepted snapshot yet, which is a failed verification, not a green.
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    assert destroyed == [["nft", "destroy", "table", fh.TABLE_FAMILY, fh.TABLE_NAME]]
    assert not (tmp_path / "etc" / "firewall.journal.json").exists()
    assert not (tmp_path / "etc" / "firewall.snapshot.json").exists()


def test_recovery_fails_closed_on_unknown_journal_shape(tmp_path):
    # P2-1: a parseable journal with an unknown op/phase is an interrupted op of unknown state ->
    # fail closed (EXIT_INTERNAL), never silently deleted.
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    sysx = _FakeSys()
    fh.atomic_write(f"{etc}/firewall.journal.json",
                    _json.dumps({"op": "apply", "phase": "who-knows"}), 0o600)
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_INTERNAL
    fh.atomic_write(f"{etc}/firewall.journal.json", _json.dumps({"op": "mystery"}), 0o600)
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_INTERNAL


def test_corrupt_journal_fails_closed(tmp_path):
    # FW-R9: a journal that EXISTS but does not parse is an interrupted op of unknown state —
    # recover() must FAIL CLOSED so op_check/op_load abort rather than proceed on that state.
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    fh.atomic_write(f"{etc}/firewall.journal.json", "{ this is not json", 0o600)
    sysx = _FakeSys()
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_INTERNAL
    # An ABSENT journal is the safe case — recover proceeds.
    p = fh._paths(etc, run)
    fh._durable_unlink(p["journal"])
    assert fh.recover(sysx, p) is True


@pytest.mark.safety("firewall-fail-closed")
@pytest.mark.parametrize("err", [errno.EIO, errno.EACCES], ids=["EIO", "EACCES"])
def test_a_journal_that_cannot_be_examined_is_not_absent(tmp_path, monkeypatch, err):
    # Only ENOENT/ENOTDIR prove "no interrupted op": a journal the helper can neither open nor
    # lstat (EIO, EACCES) fails recovery closed and stays where it is.
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    p = fh._paths(etc, run)
    fh.atomic_write(p["journal"], '{"op": "apply", "phase": "begin"}', 0o600)
    real_open, real_lstat = os.open, os.lstat

    def failing(real):
        def fake(path, *a, **kw):
            if path == p["journal"]:
                raise OSError(err, os.strerror(err), path)
            return real(path, *a, **kw)
        return fake
    with monkeypatch.context() as fault:
        fault.setattr(os, "open", failing(real_open))
        fault.setattr(os, "lstat", failing(real_lstat))
        assert fh.recover(_FakeSys(), p) is False
    assert os.path.exists(p["journal"])


def test_reset_removes_only_when_owned(tmp_path):
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_OK

    sysx.listing = _expected_live_json(cand, ownership="SOMEONE-ELSE")   # foreign-replaced
    assert fh.op_reset(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_NOT_OWNED
    assert (tmp_path / "etc" / "firewall.snapshot.json").exists()        # nothing removed

    sysx.listing = _expected_live_json(cand)                              # ours again
    assert fh.op_reset(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_OK
    for leaf in ("firewall.snapshot.json", "firewall.meta.json", "firewall.transition.json"):
        assert not (tmp_path / "etc" / leaf).exists()
    assert not (tmp_path / "run" / "check.json").exists()


# --- FW-3: root artifact renderers -----------------------------------------------------------

def test_units_carry_mandated_settings_and_never_private_network():
    from lhpc.core import firewall as fwm
    loader, checker, timer = (fwm.render_loader_unit(), fwm.render_checker_unit(),
                              fwm.render_checker_timer())
    for text in (loader, checker):
        directives = [ln for ln in text.splitlines() if ln and not ln.startswith("#")]
        # Host netns is mandatory: no private-network DIRECTIVE may exist (the comment
        # naming the prohibition is fine — only real unit directives count).
        assert not any(d.startswith(("PrivateNetwork", "NetworkNamespacePath"))    # rule-10: absence over a namespace; no value is compared by its prefix
                       for d in directives)
        assert "CapabilityBoundingSet=CAP_NET_ADMIN" in text
        assert "NoNewPrivileges=yes" in text
        assert "RuntimeDirectory=lhpc-firewall" in text
        assert "RuntimeDirectoryPreserve=yes" in text
    assert "Before=network-pre.target" in loader and "After=local-fs.target nftables.service" in loader
    assert "RequiresMountsFor=/etc/lhpc" in loader
    assert f"ExecStart={fwm.HELPER_DEST} load" in loader        # helper, never nft -f directly
    assert f"ExecStart={fwm.HELPER_DEST} check" in checker
    assert "OnBootSec=60" in timer and "OnUnitActiveSec=60" in timer


def test_apply_script_embeds_helper_byte_exact_and_is_valid_bash(tmp_path):
    import subprocess
    from lhpc.core import firewall as fwm
    script = fwm.render_apply_script('{"schema":1}')
    assert fwm.helper_source() in script                        # BYTE-exact embedding
    assert 'if [ "$(id -u)" -ne 0 ]' in script                  # root guard
    assert f"{fwm.HELPER_DEST} apply {fwm.CANDIDATE_DEST}" in script   # installed helper runs
    # The SCRIPT itself never invokes nft (the embedded helper source may reference it) —
    # every firewall mutation goes through the installed root-owned helper.
    in_heredoc = False
    for ln in script.splitlines():
        if ln.startswith("cat > ") and "<<'LHPC_EOF_" in ln:
            in_heredoc = ln.split("<<'")[1].rstrip("'")
        elif in_heredoc and ln == in_heredoc:
            in_heredoc = False
        elif not in_heredoc:
            assert not ln.strip().startswith("nft "), ln    # rule-10: absence over a namespace; no value is compared by its prefix
    assert ("systemctl enable lhpc-firewall.service lhpc-firewall-check.timer lhpc-firewall-request.socket"
            in script)
    for render in (script, fwm.render_reset_script(), fwm.render_cleanup_script()):
        f = tmp_path / "s.sh"
        f.write_text(render)
        assert subprocess.run(["bash", "-n", str(f)]).returncode == 0


def test_reset_script_names_only_lhpc_artifacts():
    from lhpc.core import firewall as fwm
    reset = fwm.render_reset_script()
    assert f"{fwm.HELPER_DEST} reset" in reset
    for token in ("nftables.conf", "nftables.service enable", "/etc/nftables.d"):
        assert token not in reset                               # foreign config never named
    # Units are disabled+removed via a guarded loop that names each lhpc unit.
    for u in (fwm.LOADER_UNIT, fwm.CHECKER_UNIT, fwm.CHECKER_TIMER, fwm.REQUEST_SOCKET_UNIT, fwm.REQUEST_UNIT):
        assert u in reset
    assert 'rm -f "/etc/systemd/system/$u"' in reset


def _script_box(tmp_path, monkeypatch):
    """`run(script, umask=-1)` (-1: the test's own umask): a firewall script run by bash over a copy of /etc and /run
    under `tmp_path`, with a helper and a systemctl that write down their calls (the helper also the umask it runs
    under); the lines written."""
    import subprocess
    from lhpc.core import firewall as fwm
    calls, tools, units = tmp_path / "calls", tmp_path / "bin", tmp_path / "etc/systemd/system"
    for d in (tools, units, tmp_path / "run/lhpc-firewall"):
        d.mkdir(parents=True)
    for name, body in (("id", "echo 0"), ("nft", "exit 0"), ("systemctl", f'echo "systemctl $*" >> {calls}')):
        (tools / name).write_text(f"#!/bin/bash\n{body}\n")
        (tools / name).chmod(0o755)
    monkeypatch.setattr(fwm, "helper_source",
                        lambda: '#!/bin/bash\necho "helper $1" >> "$CALLS"\necho "umask $(umask)" >> "$CALLS"\n')

    def run(script, umask=-1):
        calls.write_text("")
        text = re.sub(r"/(etc|run)/", rf"{tmp_path}/\1/", script)
        r = subprocess.run(["bash", "-c", text], env={"PATH": f"{tools}:/usr/bin:/bin", "CALLS": str(calls)},
                           capture_output=True, text=True, timeout=60, check=False, umask=umask)
        assert r.returncode == 0, r.stderr
        return calls.read_text().splitlines()
    return run


def test_the_scripts_install_and_remove_every_unit_the_request_socket_first(tmp_path, monkeypatch):
    """Both scripts run by bash over a copy of /etc and /run: a request must never come in between the end of the
    socket and the helper's reset, and a template unit must never be given to `systemctl disable`, which fails on it."""
    from lhpc.core import firewall as fwm
    run, units = _script_box(tmp_path, monkeypatch), tmp_path / "etc/systemd/system"
    every = {fwm.LOADER_UNIT, fwm.CHECKER_UNIT, fwm.CHECKER_TIMER, fwm.REQUEST_SOCKET_UNIT, fwm.REQUEST_UNIT}
    done = run(fwm.render_apply_script("{}", 1234))
    assert {p.name for p in units.iterdir()} == every
    assert "SocketUser=1234" in (units / fwm.REQUEST_SOCKET_UNIT).read_text().splitlines()
    assert done.index("helper apply") < done.index(f"systemctl restart {fwm.REQUEST_SOCKET_UNIT}")
    done = run(fwm.render_reset_script())
    assert list(units.iterdir()) == [] and not (tmp_path / "etc/lhpc").exists()
    assert done.index(f"systemctl disable --now {fwm.REQUEST_SOCKET_UNIT}") < done.index("helper reset")
    assert not [c for c in done if fwm.REQUEST_UNIT in c]


@pytest.mark.parametrize("folder", ["missing", "closed by an earlier run"])
def test_the_apply_script_keeps_its_folder_open_to_lhpc_under_a_strict_umask(tmp_path, monkeypatch, folder):
    """LHPC is not root and reads the helper's files in /etc/lhpc and /run: run under the caller's umask 077, the
    script leaves the folder at 0755, also one that such a run made 0700 before, and its helper runs under 022."""
    import stat
    from lhpc.core import firewall as fwm
    run, etc = _script_box(tmp_path, monkeypatch), tmp_path / "etc/lhpc"
    if folder != "missing":
        etc.mkdir()
        etc.chmod(0o700)
    done = run(fwm.render_apply_script("{}", 1234), umask=0o077)
    assert stat.S_IMODE(etc.stat().st_mode) == 0o755
    assert done[done.index("helper apply") + 1] == "umask 0022"


def test_the_socket_is_for_the_user_the_apply_script_is_rendered_by():
    import os
    from lhpc.core import firewall as fwm
    script = fwm.render_apply_script("{}").splitlines()
    assert f"SocketUser={os.getuid()}" in script and "SocketMode=0600" in script
    assert f"ExecStart={fwm.HELPER_DEST} request {os.getuid()}" in script


def test_integration_rev_ignores_trailing_newline_install_drift(tmp_path):
    # LIVE-FOUND: the apply-script heredoc that installs the helper appends a trailing newline, so
    # the on-disk file is `helper_source() + "\n"`. integration_rev must hash the two EQUAL (else
    # Live is never green after a real apply), while still detecting a semantic change.
    import hashlib
    from lhpc.core import firewall as fwm
    src = fwm.helper_source()
    controller = fwm.integration_rev()
    # the installed-helper self-hash side, simulated with the trailing-newline drift:
    installed_drifted = hashlib.sha256((src + "\n").rstrip("\n").encode("utf-8")).hexdigest()
    assert controller == installed_drifted
    # a real change to the body still changes the revision.
    changed = hashlib.sha256((src + "x").rstrip("\n").encode("utf-8")).hexdigest()
    assert changed != controller


def test_helper_source_starts_with_shebang():
    from lhpc.core import firewall as fwm
    assert fwm.helper_source().splitlines()[0] == "#!/usr/bin/python3"


# --- FW-5: manifest metadata (fail-closed) + derivation --------------------------------------

def _save_inst(svc, sid, values, band=""):
    """K6: a stack's settings are its instance's own `config/stacks/<sid>@<rid>.toml`; the band's instance is the
    one the product resolves (instances.store_inst), so the saved scope is the one the gate and the plan read."""
    import stores_fixture
    from lhpc.core import config as cfgmod
    cfgmod.update_stack_config(svc._paths, sid, values, inst=stores_fixture.inst_of(svc, sid, band))


def _svc(tmp_path):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    (tmp_path / "config").mkdir(exist_ok=True)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def test_manifest_firewall_metadata_parsed_for_every_tcp_listener():
    from lhpc.core.manifest import load_manifest
    stacks = load_manifest((repo_paths.REPO / "lhpc/data/manifest.example.toml"))
    listeners = [(c.id, e) for st in stacks for c in st.components
                 for e in c.endpoints if e.kind == "tcp" and e.role == "listener"]
    assert listeners
    for cid, e in listeners:
        assert e.firewall is not None, f"{cid} {e.address} has no firewall metadata"
    denies = [(c.id, e.address) for st in stacks for c in st.components
              for e in c.endpoints if e.firewall and e.firewall.deny]
    assert ("meshtastic", "127.0.0.1:4403") in denies
    assert ("meshtastic", "127.0.0.1:9443") in denies


def test_manifest_firewall_metadata_fails_closed_on_unknown_key():
    from lhpc.core.manifest import _parse_firewall_meta, ManifestError
    import pytest as _pt
    with _pt.raises(ManifestError):
        _parse_firewall_meta({"port_param": "p", "surprise": 1})
    with _pt.raises(ManifestError):
        _parse_firewall_meta({"auth": "magic"})
    with _pt.raises(ManifestError):
        _parse_firewall_meta({"deny": "yes"})
    assert _parse_firewall_meta(None) is None
    m = _parse_firewall_meta({"auth": "none", "deny": True})
    assert m.deny is True and m.auth == "none"


def test_candidate_derivation_deny_endpoints_are_dual_wildcard(tmp_path):
    svc = _svc(tmp_path)
    cand = svc.firewall_candidate()
    denies = [e for e in cand["endpoints"] if e["deny_default"]]
    assert {e["port"] for e in denies} == {4403, 9443, 4536, 9576,     # K4b: meshtastic@r1 and @r2 (+ 133)
                                           24380, 24513}               # its daemon bridge's (plan MT v6 §3.2)
    for e in denies:
        assert e["family"] == "dual" and e["addr"] == "*" and not e["selected"]
    fw.intent_hash(cand)               # valid candidate


def test_candidate_includes_console_ingress_when_remote(tmp_path):
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443,
                                 remote_exposed=True, allowed_cidrs=["192.168.178.0/24"])
    svc._invalidate_config()
    cand = svc.firewall_candidate()
    ing = [e for e in cand["proxy_ingress"] if e["port"] == 8443]
    assert ing and ing[0]["allow_cidrs"] == ["192.168.178.0/24"]
    # loopback backends never appear as proxy ingress
    assert all(e["port"] != 5000 for e in cand["proxy_ingress"])


def test_ap_managed_console_ingress_is_unscoped(tmp_path):
    """Operator ruling (live-found lockout): on AP-managed (Lite) boxes the console/proxy
    nft ingress is UNSCOPED — the box roams between its AP subnet and joined WLANs, and a
    subnet-scoped rule locked the operator out of the console on every new network. nginx
    CIDR allowlist + mTLS stay the gate; non-AP boxes keep full CIDR scoping."""
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443,
                                 remote_exposed=True, allowed_cidrs=["10.42.0.0/24"])
    cfgmod.save_firewall_config(svc._paths, ap_enabled=True, ap_interface="wlan0",
                                ap_cidr="10.42.0.0/24")
    svc._invalidate_config()
    cand = svc.firewall_candidate()
    ing = [e for e in cand["proxy_ingress"] if e["port"] == 8443]
    assert ing and ing[0]["allow_cidrs"] == []            # one unrestricted accept
    # non-AP boxes keep scoping (the sibling test above pins that case);
    # and the nft intent no longer changes when the nginx allowlist widens:
    h1 = __import__("lhpc.core.firewall", fromlist=["intent_hash"]).intent_hash(cand)
    cfgmod.save_webserver_config(svc._paths,
                                 allowed_cidrs=["10.42.0.0/24", "192.168.178.0/24"])
    svc._invalidate_config()
    h2 = __import__("lhpc.core.firewall", fromlist=["intent_hash"]).intent_hash(
        svc.firewall_candidate())
    assert h1 == h2                                        # joining a WLAN trips no gate


def test_selected_endpoint_marks_candidate(tmp_path):
    import pathlib
    svc = _svc(tmp_path)
    # tick the 4403 deny endpoint via [firewall] allow_endpoints
    local = svc._paths.runtime_root / "config" / "local.toml"
    local.write_text('[firewall]\nallow_endpoints = "meshtastic.tcp-4403"\n')
    svc._invalidate_config()
    cand = svc.firewall_candidate()
    sel = [e for e in cand["endpoints"] if fw.base_id(e["id"]) == "meshtastic.tcp-4403"]
    assert [e["id"] for e in sel] == ["meshtastic-r1.tcp-4403", "meshtastic-r2.tcp-4403"]   # the base id ticks each
    assert all(e["selected"] is True for e in sel)
    _ = pathlib


# --- FW-4: hardened receipt reader + status dimensions ---------------------------------------

def _write_receipt(path, **over):
    import json as _json
    import os as _os
    from lhpc.core import firewall_helper as fh
    from lhpc.core import firewall as _fwm
    r = {"protocol": fh.PROTOCOL_VERSION, "integration_rev": _fwm.integration_rev(),
         "verdict": "verified", "detail": "", "intent_hash": "IH", "model_hash": "MH",
         "boot_id": "boot-x", "boottime": 100.0, "walltime": 1.0, "transitional": False,
         "foreign_tables": []}
    r.update(over)
    _os.makedirs(_os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        _json.dump(r, f)


def test_receipt_reader_rejects_nonroot_symlink_and_unsafe(tmp_path, monkeypatch):
    import os as _os
    svc = _svc(tmp_path)
    rp = tmp_path / "receipt.json"
    _write_receipt(str(rp))
    # In the test the file is owned by us (uid != 0), so the root-owner check rejects it.
    assert svc._fw_read_receipt(str(rp)) is None
    # Symlink is refused by O_NOFOLLOW regardless of owner.
    link = tmp_path / "link.json"
    _os.symlink(rp, link)
    assert svc._fw_read_receipt(str(link)) is None
    # Bypass the owner check to prove the mode/shape checks: patch fstat owner to 0 but keep
    # group-write set -> still rejected.
    real_fstat = _os.fstat
    def fake_fstat(fd):
        st = real_fstat(fd)
        return type("S", (), {"st_mode": st.st_mode | 0o020, "st_uid": 0,
                              "st_size": st.st_size})()
    monkeypatch.setattr("lhpc.core.service_firewall.stat.S_ISREG", lambda m: True)
    monkeypatch.setattr(_os, "fstat", fake_fstat)
    assert svc._fw_read_receipt(str(rp)) is None       # group-writable -> reject


def test_owner_is_host_root_userns_translation(monkeypatch):
    """st_uid and uid_map are BOTH relative to the caller's userns and namespaces NEST, so a mapped
    uid 0 is trusted ONLY under the exact INITIAL identity map (0 0 4294967295) — a nested "0 0 1"
    must be rejected. The overflow fallback (web sandbox) is gated on the exact same-ID map + the
    canonical path + a positively-proven managed cgroup."""
    from lhpc.core import service_firewall as m
    monkeypatch.setattr(m, "_overflow_uid", lambda: 65534)
    monkeypatch.setattr(m, "_in_managed_lhpc_unit", lambda: True)        # default: in the managed unit

    def use_map(rows):
        monkeypatch.setattr(m, "_read_uid_map", lambda: rows)

    # initial identity map "0 0 4294967295", st_uid 0 -> ACCEPT; non-root uid -> reject
    use_map([(0, 0, 4294967295)])
    assert m._owner_is_host_root(0, canonical_path=True) is True
    assert m._owner_is_host_root(0, canonical_path=False) is True
    assert m._owner_is_host_root(1000, canonical_path=True) is False

    # DECISIVE nested case: non-initial identity-looking "0 0 1" + st_uid 0 -> REJECT
    use_map([(0, 0, 1)])
    assert m._owner_is_host_root(0, canonical_path=True) is False

    # rootless "0 1000 1" + st_uid 0 -> REJECT
    use_map([(0, 1000, 1)])
    assert m._owner_is_host_root(0, canonical_path=True) is False
    assert m._owner_is_host_root(0, canonical_path=False) is False

    # managed same-ID sandbox "1000 1000 1", overflow owner
    use_map([(1000, 1000, 1)])
    assert m._owner_is_host_root(65534, canonical_path=True) is True    # canonical + managed cgroup
    assert m._owner_is_host_root(65534, canonical_path=False) is False  # non-canonical
    assert m._owner_is_host_root(1000, canonical_path=True) is False    # our own uid, not overflow
    monkeypatch.setattr(m, "_in_managed_lhpc_unit", lambda: False)
    assert m._owner_is_host_root(65534, canonical_path=True) is False   # wrong context (not managed)
    monkeypatch.setattr(m, "_in_managed_lhpc_unit", lambda: True)

    # fail closed: unreadable map, and any multi-row / non-exact map
    use_map(None)
    assert m._owner_is_host_root(0, canonical_path=True) is False
    use_map([(0, 0, 4294967295), (1000, 1000, 1)])
    assert m._owner_is_host_root(0, canonical_path=True) is False


def test_nginx_unit_is_a_trusted_sandbox_for_the_receipt(monkeypatch):
    """The boot gate runs inside lhpc-nginx.service, whose sandbox unmaps host root exactly like the
    console's — so the root receipt shows the overflow uid there too. Excluding that unit made the
    gate permanently unable to see a verified firewall, forcing the console back to loopback on
    every restart (live-found on a Zero). Foreign units stay untrusted."""
    from lhpc.core import service_firewall as m
    monkeypatch.setattr(m, "_overflow_uid", lambda: 65534)
    monkeypatch.setattr(m, "_read_uid_map", lambda: [(1000, 1000, 1)])   # same-ID sandbox map
    base = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/"
    for unit in ("lhpc-nginx.service", "lhpc-web.service", "lhpc-boot-restore.service"):
        monkeypatch.setattr(m, "_own_cgroup_text", lambda u=unit: base + u)
        assert m._in_managed_lhpc_unit() is True
        assert m._owner_is_host_root(65534, canonical_path=True) is True
    for foreign in ("lhpc-firewall.service", "lhpc-selfupdate.service",
                    "x-lhpc-nginx.service.scope", "nginx.service"):
        monkeypatch.setattr(m, "_own_cgroup_text", lambda u=foreign: base + u)
        assert m._in_managed_lhpc_unit() is False
        assert m._owner_is_host_root(65534, canonical_path=True) is False


def test_managed_web_unit_exact_identity(monkeypatch):
    """The managed-unit proof must be the EXACT cgroup-v2 leaf unit, not a substring — a user can
    name a transient scope so the path merely contains 'lhpc-web.service'."""
    from lhpc.core import service_firewall as m
    real = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/lhpc-web.service"
    assert m._managed_unit_leaf(real) == "lhpc-web.service"
    for spoof in ("0::/user.slice/user-1000.slice/user@1000.service/app.slice/attacker-lhpc-web.service.scope",
                  "0::/user.slice/user-1000.slice/user@1000.service/app.slice/lhpc-web.service-evil.scope",
                  "0::/foo/lhpc-web.service.fake"):
        assert m._managed_unit_leaf(spoof) != "lhpc-web.service"
    # ambiguous cgroup (empty, or cgroup-v1 / multi-controller) => None => not the managed unit
    assert m._managed_unit_leaf("") is None
    assert m._managed_unit_leaf("1:name=systemd:/a\n0::/b") is None

    # _in_managed_lhpc_unit drives the EXACT check via the (mockable) cgroup read
    monkeypatch.setattr(m, "_own_cgroup_text", lambda: real)
    assert m._in_managed_lhpc_unit() is True
    monkeypatch.setattr(m, "_own_cgroup_text", lambda: "0::/user.slice/x-lhpc-web.service.scope")
    assert m._in_managed_lhpc_unit() is False
    def boom():
        raise OSError()
    monkeypatch.setattr(m, "_own_cgroup_text", boom)
    assert m._in_managed_lhpc_unit() is False


def test_receipt_reader_userns_translation_end_to_end(tmp_path, monkeypatch):
    """Through _fw_read_receipt on the canonical path: a nested-namespace forgery reading as uid 0
    (map "0 0 1") is REJECTED; the legitimate managed web sandbox (overflow + EXACT lhpc-web.service
    cgroup) is ACCEPTED; and a SPOOFED cgroup whose name merely CONTAINS the unit string is REJECTED."""
    import os as _os

    from lhpc.core import service_firewall as m
    svc = _svc(tmp_path)
    rp = tmp_path / "check.json"
    _write_receipt(str(rp))
    monkeypatch.setattr(fw, "RECEIPT_PATH", str(rp))               # make this file the canonical path
    monkeypatch.setattr(m, "_overflow_uid", lambda: 65534)
    monkeypatch.setattr(m, "_own_cgroup_text",
                        lambda: "0::/user.slice/user-1000.slice/user@1000.service/app.slice/lhpc-web.service")
    monkeypatch.setattr("lhpc.core.service_firewall.stat.S_ISREG", lambda mm: True)
    real = _os.fstat

    def fake_owner(uid):
        monkeypatch.setattr(_os, "fstat", lambda fd: type("S", (), {
            "st_mode": real(fd).st_mode & ~0o022, "st_uid": uid, "st_size": real(fd).st_size})())

    # nested namespace (0 0 1): a fake operator-owned file reads as uid 0 -> MUST be rejected.
    monkeypatch.setattr(m, "_read_uid_map", lambda: [(0, 0, 1)])
    fake_owner(0)
    assert svc._fw_read_receipt() is None
    # legitimate managed web sandbox (same-ID map, overflow owner, EXACT unit) -> accepted.
    monkeypatch.setattr(m, "_read_uid_map", lambda: [(1000, 1000, 1)])
    fake_owner(65534)
    assert svc._fw_read_receipt() is not None
    # SPOOFED cgroup whose name only CONTAINS the unit string -> rejected.
    monkeypatch.setattr(m, "_own_cgroup_text", lambda: "0::/user.slice/x-lhpc-web.service.scope")
    assert svc._fw_read_receipt() is None


def test_status_dimensions_and_freshness(tmp_path, monkeypatch):
    import time as _t
    svc = _svc(tmp_path)
    cand = svc.firewall_candidate()
    ih = fw.intent_hash(cand)
    # Make the reader accept our test file and the integration look installed+enabled.
    rp = tmp_path / "check.json"
    monkeypatch.setattr(svc, "_fw_read_receipt",
                        lambda path=None: _read_plain(rp))
    monkeypatch.setattr(svc, "_fw_integration_present", lambda: True)
    monkeypatch.setattr(svc, "_fw_units_enabled", lambda: True)
    monkeypatch.setattr(svc, "_fw_boot_id", lambda: "boot-x")
    now = _t.clock_gettime(_t.CLOCK_BOOTTIME)

    _write_receipt(str(rp), intent_hash=ih, boottime=now, boot_id="boot-x")
    st = svc.firewall_status()
    assert st["config_ok"] and st["boot_ok"] and st["live_ok"] and st["level"] == "ok"
    assert "Config ✓ · Boot ✓ · Live ✓" in st["line"]

    # LIVE-FOUND: rules verified for the current intent BUT a stale helper revision -> NOT green,
    # and reported as "Update required" (re-apply), never a phantom rule-mismatch.
    _write_receipt(str(rp), intent_hash=ih, boottime=now, boot_id="boot-x",
                   integration_rev="STALE-REV")
    st = svc.firewall_status()
    assert not st["live_ok"] and st["reason"] == "update-required" and st["level"] == "warn"
    assert "Update required" in st["line"]

    # STALE (old boottime) -> not live, not green.
    _write_receipt(str(rp), intent_hash=ih, boottime=now - 100000, boot_id="boot-x")
    st = svc.firewall_status()
    assert not st["live_ok"] and st["level"] == "bad"

    # DIFFERENT boot -> not fresh.
    _write_receipt(str(rp), intent_hash=ih, boottime=now, boot_id="OTHER")
    assert not svc.firewall_status()["live_ok"]

    # Config drift: receipt intent != current intent -> "Changes pending".
    _write_receipt(str(rp), intent_hash="STALE-IH", boottime=now, boot_id="boot-x")
    st = svc.firewall_status()
    assert not st["config_ok"] and st["reason"] == "changes-pending"

    # Copied desired hash is NOT live proof: verdict must be verified too.
    _write_receipt(str(rp), intent_hash=ih, verdict="mismatch", boottime=now, boot_id="boot-x")
    assert not svc.firewall_status()["live_ok"]


def _read_plain(path):
    import json as _json
    from lhpc.core import firewall_helper as fh
    try:
        with open(path) as f:
            r = _json.load(f)
    except (OSError, ValueError):
        return None
    return r if isinstance(r, dict) and r.get("protocol") == fh.PROTOCOL_VERSION else None


# --- FW-6: prospective-set exposure gating ---------------------------------------------------

def _svc_fw_installed(tmp_path, monkeypatch, *, live_ok=True, config_ok=True, state="present"):
    svc = _svc(tmp_path)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: state)
    st = {"config_ok": config_ok, "live_ok": live_ok}
    monkeypatch.setattr(svc, "firewall_status", lambda: st)
    return svc


def test_gate_noop_when_integration_absent(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "absent")
    allowed, msg, cmds = svc.firewall_gate_activation({8443})
    assert allowed and msg == "" and cmds == []


@pytest.mark.contract
@pytest.mark.safety("firewall-fail-closed")
def test_gate_partial_install_fails_closed(tmp_path, monkeypatch):
    # P1-1: a half-installed firewall must not be trusted — refuse remote activation.
    svc = _svc_fw_installed(tmp_path, monkeypatch, state="partial")
    monkeypatch.setattr(type(svc), "firewall_render",
                        lambda self: ActionResult(True, "regenerated"))
    allowed, msg, _cmds = svc.firewall_gate_activation({8443})
    assert not allowed and "partially installed" in msg

    # ...but a LOOPBACK-ONLY activation activates nothing that needs protecting. Refusing it
    # stranded an operator who was reducing exposure while the integration was broken — and the
    # refusal spoke of "a remote listener" that this change does not create.
    allowed, msg, cmds = svc.firewall_gate_activation(set())
    assert allowed and msg == "" and cmds == []
    monkeypatch.setattr(type(svc), "firewall_render",
                        lambda self: ActionResult(False, "could not render firewall scripts: EACCES"))
    allowed, msg, cmds = svc.firewall_gate_activation(set())
    assert allowed and "could not be regenerated" in msg
    assert not any("firewall-apply.sh" in c for c in cmds)


@pytest.mark.contract
@pytest.mark.safety("firewall-fail-closed")
def test_gate_refuses_even_already_exposed_when_unverified(tmp_path, monkeypatch):
    # P1-1: an already-socket-exposed port is NOT evidence of firewall protection. When the
    # firewall is installed but not verified-current, activating a remote listener is refused
    # (closes the "already exposed -> bypass" hole, incl. CIDR widening on an open port).
    svc = _svc_fw_installed(tmp_path, monkeypatch, live_ok=False, config_ok=True)
    allowed, msg, _cmds = svc.firewall_gate_activation({8443})
    assert not allowed and "Firewall changes pending" in msg


def test_gate_allows_when_no_remote_listener(tmp_path, monkeypatch):
    """Closing the LAST remote listener is always allowed — and must still regenerate the firewall
    scripts, because the intent changed. Returning early on the empty set left firewall-apply.sh
    advertising an ingress that no longer exists."""
    svc = _svc_fw_installed(tmp_path, monkeypatch, live_ok=False, config_ok=False)
    rendered = []
    monkeypatch.setattr(type(svc), "firewall_render",
                        lambda self: rendered.append(1) or ActionResult(True, "regenerated"))
    allowed, msg, cmds = svc.firewall_gate_activation(set())
    assert allowed and msg == "" and cmds == []
    assert rendered, "an intent change must regenerate the scripts even with nothing left remote"

    # Render failure: still allowed (the exposure only shrank), but say so and offer the re-render.
    monkeypatch.setattr(type(svc), "firewall_render",
                        lambda self: ActionResult(False, "could not render firewall scripts: EACCES"))
    allowed, msg, cmds = svc.firewall_gate_activation(set())
    assert allowed and "could not be regenerated" in msg and cmds == ["lhpc firewall --script"]
    assert not any("firewall-apply.sh" in c for c in cmds)

    # Receipt already matches the current intent -> nothing changed, nothing to regenerate.
    svc2 = _svc_fw_installed(tmp_path, monkeypatch, live_ok=True, config_ok=True)
    calls = []
    monkeypatch.setattr(type(svc2), "firewall_render",
                        lambda self: calls.append(1) or ActionResult(True, "regenerated"))
    assert svc2.firewall_gate_activation(set())[0] and not calls


@pytest.mark.contract
@pytest.mark.safety("firewall-fail-closed")
def test_gate_allows_remote_listener_when_firewall_verified(tmp_path, monkeypatch):
    svc = _svc_fw_installed(tmp_path, monkeypatch, live_ok=True, config_ok=True)
    assert svc.firewall_gate_activation({8443})[0]         # verified + current -> allowed


@pytest.mark.contract
@pytest.mark.safety("firewall-fail-closed")
def test_webserver_apply_blocked_by_pending_firewall(tmp_path, monkeypatch):
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443,
                                 remote_exposed=True, allowed_cidrs=["192.168.178.0/24"])
    svc._invalidate_config()
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": False})
    monkeypatch.setattr("lhpc.core.webserver.nginx_installed", lambda system: True)
    r = svc.webserver_apply()
    assert not r.ok and "Firewall changes pending" in r.summary
    # The exposing config was NOT promoted — the safe file nginx loads is untouched.
    assert (r.data or {}).get("firewall_gate") == "pending"


def _svc_gate_pending(tmp_path, monkeypatch, fw):
    """An exposing console config whose Apply the firewall gate refuses (fw = mutable status)."""
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443,
                                 remote_exposed=True, allowed_cidrs=["192.168.178.0/24"])
    svc._invalidate_config()
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status", lambda: dict(fw))
    monkeypatch.setattr("lhpc.core.webserver.nginx_installed", lambda system: True)
    return svc


@pytest.mark.contract
def test_apply_pending_reads_false_when_the_marker_path_escapes_the_root(tmp_path, monkeypatch):
    # The marker lives under `Paths.under()`, which raises PathContainmentError (not OSError) on a
    # symlinked state dir; the sibling readers already treat that as "no marker" — so must this
    # one, or `lhpc firewall` dies after printing its status.
    from lhpc.core.paths import PathContainmentError
    svc = _svc_gate_pending(tmp_path, monkeypatch, {"config_ok": True, "live_ok": False})
    def _escape():
        raise PathContainmentError("path escapes runtime root via symlink")
    monkeypatch.setattr(svc, "_ws_apply_pending_path", _escape)
    assert svc.webserver_apply_pending() is False


@pytest.mark.contract
def test_gate_refusal_is_recorded_and_completed_once_firewall_verified(tmp_path, monkeypatch):
    # Live-found: the refusal was a one-off flash; after the operator's firewall step nothing
    # completed the apply and the Firewall panel said nothing about it.
    from lhpc.core.service_base import ActionResult
    fw = {"config_ok": True, "live_ok": False}
    svc = _svc_gate_pending(tmp_path, monkeypatch, fw)
    assert not svc.webserver_apply_pending()
    r = svc.webserver_apply()
    assert not r.ok and (r.data or {}).get("firewall_gate") == "pending"
    assert svc.webserver_apply_pending()                              # recorded by the refusal
    assert svc.firewall_settings_view()["webserver_apply_pending"]    # surfaced where they look
    # Firewall still unverified: the watchdog does nothing, the marker stays.
    assert svc.webserver_apply_complete_pending() is None
    assert svc.webserver_apply_pending()
    # Firewall verified: the watchdog runs the apply the operator already confirmed — the real
    # webserver_apply, with only the post-gate activation stubbed.
    fw["live_ok"] = True
    calls = []
    monkeypatch.setattr(svc, "_webserver_apply_after_gate",
                        lambda *_: (calls.append(1), ActionResult(True, "applied"))[1])
    assert svc.webserver_apply_complete_pending().ok
    assert calls == [1] and not svc.webserver_apply_pending()         # cleared on gate pass
    assert not svc.firewall_settings_view()["webserver_apply_pending"]
    assert svc.webserver_apply_complete_pending() is None             # nothing owed: no apply
    assert calls == [1]


def test_gate_pending_marker_cleared_once_the_gate_lets_an_apply_run(tmp_path, monkeypatch):
    # The marker records the DEFERRAL only. An apply the gate lets through discharges it even
    # when that apply then fails (operator's click or the watchdog alike): the failure is shown
    # in the Webserver panel, and the watchdog must not re-run it unasked.
    from lhpc.core.service_base import ActionResult
    fw = {"config_ok": True, "live_ok": False}
    svc = _svc_gate_pending(tmp_path, monkeypatch, fw)
    assert not svc.webserver_apply().ok and svc.webserver_apply_pending()
    fw["live_ok"] = True
    monkeypatch.setattr(svc, "_webserver_apply_after_gate",
                        lambda *_: ActionResult(False, "nginx reload failed"))
    assert not svc.webserver_apply().ok                               # operator's own apply
    assert not svc.webserver_apply_pending()
    assert svc.webserver_apply_complete_pending() is None             # no background retry


def test_a_deferred_apply_refused_for_a_port_in_use_is_not_retried_in_the_background(tmp_path, monkeypatch):
    # Another program took the port while the Apply waited for the firewall: one refusal, then the operator's own Apply.
    from lhpc.core.probes.backends import Listener
    fw = {"config_ok": True, "live_ok": False}
    svc = _svc_gate_pending(tmp_path, monkeypatch, fw)
    assert not svc.webserver_apply().ok and svc.webserver_apply_pending()
    fw["live_ok"] = True
    svc._system.procfs.listeners.append(Listener("ipv4", "0.0.0.0", 8443, 5, uid=os.getuid() + 1))
    r = svc.webserver_apply_complete_pending()
    assert not r.ok and r.data["reason"] == "port-in-use"
    assert not svc.webserver_apply_pending()
    assert svc.webserver_apply_complete_pending() is None


@pytest.mark.contract
@pytest.mark.safety("firewall-fail-closed")
def test_gate_pending_completion_never_applies_a_changed_policy(tmp_path, monkeypatch):
    # Audit P1: a save-only edit after the refusal (here the console's auth policy, which the
    # firewall intent does not see) must not be activated by the deferred Apply. The marker is
    # discharged and the new config waits for its own explicit Apply.
    from lhpc.core.service_base import ActionResult
    fw = {"config_ok": True, "live_ok": False}
    svc = _svc_gate_pending(tmp_path, monkeypatch, fw)
    assert not svc.webserver_apply().ok and svc.webserver_apply_pending()
    assert svc.webserver_configure(access_mode="no-auth", confirm_public=True).ok          # save-only path
    svc._invalidate_config()
    fw["live_ok"] = True
    calls = []
    monkeypatch.setattr(svc, "_webserver_apply_after_gate",
                        lambda *_: (calls.append(1), ActionResult(True, "applied"))[1])
    assert svc.webserver_apply_complete_pending() is None
    assert calls == [] and not svc.webserver_apply_pending()
    assert svc.webserver_apply_complete_pending() is None             # stays discharged


def test_prospective_ports_exclude_loopback_backends(tmp_path):
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True)
    cfgmod.save_stackweb_config(svc._paths, "meshcom", mode="local", port=8444)   # loopback
    svc._invalidate_config()
    ports = svc._prospective_nginx_ports()
    assert 8443 in ports and 8444 not in ports             # local proxy is not exposed


# --- FW-R8: stack-start exposure gate --------------------------------------------------------

# K4b: the start passes the instance it resolved (service_lifecycle_ops._start_preflight_refusal); the gate is
# asked for kiss@r1 as a start asks, never the template's values (no radio, no rows of its own).
KISS_R1 = __import__("lhpc.core.commands", fromlist=["Instance"]).Instance("r1")


def _expose_kiss(svc):
    """Configure the kiss TNC to bind a non-loopback listener (0.0.0.0:9001) via saved config."""
    band = svc._config_band("kiss", "")
    _save_inst(svc, "kiss",
                           {"kiss_host": "0.0.0.0", "kiss_port": "9001"}, band)
    svc._invalidate_config()


def test_stack_start_gate_noop_when_firewall_absent(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _expose_kiss(svc)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "absent")
    allowed, msg, cmds = svc.firewall_gate_stack_start("kiss", inst=KISS_R1)
    assert allowed and msg == "" and cmds == []


def test_stack_start_gate_refuses_exposed_listener_when_unverified(tmp_path, monkeypatch):
    # The core hole: a non-loopback stack listener must not come up without a live-verified
    # firewall protecting it.
    svc = _svc(tmp_path)
    _expose_kiss(svc)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": False})
    allowed, msg, _cmds = svc.firewall_gate_stack_start("kiss", inst=KISS_R1)
    assert not allowed and "Firewall changes pending" in msg and "start 'kiss' again" in msg


def test_stack_start_gate_allows_exposed_listener_when_verified(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _expose_kiss(svc)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": True})
    assert svc.firewall_gate_stack_start("kiss", inst=KISS_R1)[0]


def test_stack_start_gate_ignores_loopback_only_stack(tmp_path, monkeypatch):
    # Default kiss bind is loopback -> nothing exposed -> allowed even with an unverified firewall.
    svc = _svc(tmp_path)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": False, "live_ok": False})
    assert svc.firewall_gate_stack_start("kiss", inst=KISS_R1)[0]        # loopback backend -> no gate


def test_stack_start_gate_fails_closed_on_unmapped_nonloopback_listener(tmp_path, monkeypatch):
    # A tcp listener with NO firewall metadata (future addition) cannot have its scope derived;
    # a non-loopback one must be treated as exposed and gated, never silently started.
    import types
    svc = _svc(tmp_path)
    comp = types.SimpleNamespace(id="future-comp")
    stk = types.SimpleNamespace(id="future")
    ep = types.SimpleNamespace(address="0.0.0.0:7788", kind="tcp", role="listener", firewall=None)
    monkeypatch.setattr(svc, "_run_order", lambda t, inst=None: [(stk, comp)])
    monkeypatch.setattr(svc, "_fw_listener_endpoints", lambda: ([], [(stk, comp, ep)]))
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": False})
    allowed, msg, _cmds = svc.firewall_gate_stack_start("future")
    assert not allowed and "Firewall changes pending" in msg
    # A loopback-only unmapped listener is not exposed -> not gated.
    ep_lo = types.SimpleNamespace(address="127.0.0.1:7788", kind="tcp", role="listener", firewall=None)
    monkeypatch.setattr(svc, "_fw_listener_endpoints", lambda: ([], [(stk, comp, ep_lo)]))
    assert svc.firewall_gate_stack_start("future")[0]


def test_stack_start_gate_partial_install_fails_closed(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _expose_kiss(svc)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "partial")
    allowed, msg, _cmds = svc.firewall_gate_stack_start("kiss", inst=KISS_R1)
    assert not allowed and "partially installed" in msg


def test_start_plan_refuses_what_the_apply_firewall_gate_refuses(tmp_path, monkeypatch):
    # CR1-7: the dry run said "ok" for a start the apply's gate refuses. It now refuses alike —
    # without writing the apply script, which only the mutation path renders.
    svc = _svc(tmp_path)
    _expose_kiss(svc)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": False})
    script = tmp_path / "config" / "files" / "firewall" / "firewall-apply.sh"
    plan = svc.start("kiss", apply=False)
    assert plan.ok is False and plan.data.get("firewall_gate") == "pending"
    assert not script.exists()
    applied = svc.start("kiss", apply=True)
    assert applied.ok is False and applied.summary == plan.summary


def _running_kiss(tmp_path):
    """kiss@r1 healthy on 433 (daemon READY, the TNC's listener up) with an exposing saved config: its own process
    (its instance token) listening on the saved kiss_port 9001 (DEC-W384ac: the endpoint follows the saved port;
    before, a TNC on the manifest's 8001 counted as healthy although kiss@r1 was set to 9001)."""
    from lhpc.core import instances
    from lhpc.core.commands import Instance
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem, Listener
    from lhpc.core.services import ControllerService
    (tmp_path / "config").mkdir(exist_ok=True)
    plain = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    token = instances._token(plain, plain.stack("kiss").component("loraham-kiss-tnc"), Instance("r1", band="433"), "433")
    svc = ControllerService(system=FakeSystem(
        cmdlines_data={100: ["loraham_daemon", "--radio", "433", "--id", "r1"],
                       200: ["loraham-kiss-tnc", "--config", "X", *token]},
        listeners=[Listener(family="ipv4", ip="127.0.0.1", port=9001, inode=1)],
        owners={1: 200},
        unix_replies={"/fake/state/loraham/loraconf-r1.sock": b"STATUS RADIO=READY TXMODE=MANAGED\n"}).system,
        paths=Paths(runtime_root=tmp_path))
    _expose_kiss(svc)
    return svc


def test_start_plan_of_a_running_stack_is_not_refused_by_the_gate(tmp_path, monkeypatch):
    # Preservation: an already-healthy start is a no-op the gate never judged — the plan keeps
    # that shortcut, so a running stack's dry run is not refused over a listener already up.
    svc = _running_kiss(tmp_path)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": False})
    from lhpc.core.commands import Instance
    r1 = Instance("r1", band="433")                         # K8: the instance that runs (its saved port's listener)
    assert svc.start("kiss", apply=False, inst=r1).ok is True
    applied = svc.start("kiss", apply=True, inst=r1)
    assert applied.ok is True
    assert applied.results and {r.outcome.value for r in applied.results} == {"already_healthy"}


def _stub_life_stops(monkeypatch):
    """Record component stops instead of performing them."""
    from lhpc.core.lifecycle import Lifecycle
    from lhpc.core.outcomes import CompResult, Outcome
    stops = []
    monkeypatch.setattr(Lifecycle, "stop",
                        lambda self, comp, band="": stops.append(comp.id) or CompResult(
                            comp.id, "stop", Outcome.STOPPED, "", "stopped (stub)"))
    return stops


def test_restart_with_a_pending_firewall_gate_leaves_the_running_stack_up(tmp_path, monkeypatch):
    # CR1-2: the gate refused the nested start AFTER the restart's stop — kiss was left down.
    from lhpc.core.model import RunState
    svc = _running_kiss(tmp_path)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": False})
    stops = _stub_life_stops(monkeypatch)
    res = svc.restart("kiss", apply=True)
    assert res.ok is False and res.data.get("firewall_gate") == "pending"
    assert "Firewall changes pending" in res.summary
    assert "restart was not performed; the running stack was left up" in res.summary
    assert "NOT started" not in res.summary
    assert not res.results and stops == []
    svc._invalidate_config()
    from lhpc.core import instances
    from lhpc.core.commands import Instance
    kiss = svc.build_snapshot().stack("kiss").components["loraham-kiss-tnc"]
    tnc = svc.stack("kiss").component("loraham-kiss-tnc")
    assert instances.start_state(svc, "kiss", tnc, Instance("r1", band="433"), "433", kiss.run_state, kiss) \
        == RunState.RUNNING                                  # kiss@r1, still up on its saved port


def test_restart_plan_refuses_a_pending_firewall_gate(tmp_path, monkeypatch):
    svc = _running_kiss(tmp_path)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": False})
    script = tmp_path / "config" / "files" / "firewall" / "firewall-apply.sh"
    plan = svc.restart("kiss", apply=False)
    assert plan.ok is False and plan.data.get("firewall_gate") == "pending"
    assert not script.exists()
    _stub_life_stops(monkeypatch)
    assert svc.restart("kiss", apply=True).summary == plan.summary


def test_fw_scope_modeled_matches_full_scope(tmp_path):
    # P1-1 unit: exact match on proto/family/addr/port/band with CIDRs covered; a port move,
    # CIDR widening, wrong band, or unmapped scope is NOT represented; a modeled DROP covers any.
    svc = _svc(tmp_path)
    allow = {"id": "x", "proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 9001,
             "allow_cidrs": ["192.168.0.0/24"], "selected": True, "deny_default": False,
             "auth": "none", "band": ""}
    cand = {"endpoints": [allow]}

    def sc(**o):
        base = {"id": "x", "proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 9001,
                "allow_cidrs": ["192.168.0.5/32"], "band": "433"}
        base.update(o)
        return base

    assert svc._fw_scope_modeled(sc(), cand)                          # covered by the allow
    assert not svc._fw_scope_modeled(sc(allow_cidrs=["10.0.0.0/8"]), cand)   # CIDR widening
    assert not svc._fw_scope_modeled(sc(allow_cidrs=[]), cand)        # any-source widening
    assert not svc._fw_scope_modeled(sc(allow_cidrs=["0.0.0.0/0", "192.168.0.5/32"]), cand)   # everyone, though listed
    assert not svc._fw_scope_modeled(sc(port=9002), cand)             # port move
    assert not svc._fw_scope_modeled(sc(_unmapped=True), cand)        # unmapped never matches
    # band-specific modeled row only matches its own band.
    cand_b = {"endpoints": [dict(allow, band="868")]}
    assert not svc._fw_scope_modeled(sc(band="433"), cand_b)
    assert svc._fw_scope_modeled(sc(band="868"), cand_b)
    # a modeled DROP (unselected, no allow-list) covers any source scope.
    cand_drop = {"endpoints": [dict(allow, selected=False, deny_default=False, allow_cidrs=[])]}
    assert svc._fw_scope_modeled(sc(allow_cidrs=["10.0.0.0/8"]), cand_drop)


def test_an_instance_resolves_its_own_radios_band_only(tmp_path, monkeypatch):
    # K4b (found in review): an instance has its radio's band, so the candidate resolves kiss@r1 on 433 and kiss@r2 on
    # 868 alone: per-band config that diverges gives each instance ITS band's port, one band-agnostic row each, and
    # no instance takes a row from another band's settings.
    import types
    svc = _svc(tmp_path)
    comp = types.SimpleNamespace(id="kc")
    stk = types.SimpleNamespace(id="kiss", components=())          # no bands of its own: an instance on every radio
    ep = object()
    monkeypatch.setattr(svc, "_fw_listener_endpoints", lambda: ([(stk, comp, ep)], []))
    monkeypatch.setattr(svc, "stack_bands", lambda t: ("433", "868"))
    asked = []

    def _scope(_s, _c, _e, overrides=None, band=None, inst=None):
        asked.append((band, inst.rid))
        return {"id": f"kiss.kc-{inst.rid}.tcp-8001", "proto": "tcp", "family": "ipv4", "addr": "0.0.0.0",
                "port": 9001 if band == "433" else 9002, "allow_cidrs": [], "deny": False,  # diverge per band
                "auth": "none", "loopback": False}
    monkeypatch.setattr(svc, "_fw_resolve_scope", _scope)
    eps = svc.firewall_candidate()["endpoints"]
    assert sorted((e["id"], e["port"], e["band"]) for e in eps) == [
        ("kiss.kc-r1.tcp-8001", 9001, ""), ("kiss.kc-r2.tcp-8001", 9002, "")]
    assert sorted(set(asked)) == [("433", "r1"), ("868", "r2")]


def test_the_template_keeps_a_row_per_diverging_band():
    # P1-1, for the template's values (no radio, no hardware list): when the per-band scopes DIVERGE, a distinct row
    # per band (so compat mode drops each real port); identical across bands collapses to one band-agnostic row.
    import types
    stk = types.SimpleNamespace(id="kiss", components=())

    def scope(port):
        return {"id": "kiss.kc.tcp-8001", "proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": port,
                "allow_cidrs": [], "deny": False, "auth": "none", "loopback": False}
    rows = fw.endpoint_rows(stk, ("433", "868"), lambda band, inst: scope(9001 if band == "433" else 9002), set())
    assert sorted((r["band"], r["port"]) for r in rows) == [("433", 9001), ("868", 9002)]
    rows = fw.endpoint_rows(stk, ("433", "868"), lambda band, inst: scope(9001), set())
    assert [(r["band"], r["port"]) for r in rows] == [("", 9001)]


# --- FW-R10: fail-closed configure (validate-before-save rollback + render surfacing) --------

def test_configure_rolls_back_when_candidate_invalid(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    assert svc.firewall_configure(mode="compatibility").ok
    assert svc.config().firewall.mode == "compatibility"
    from lhpc.core import firewall as fwm
    monkeypatch.setattr(fwm, "validate_candidate", lambda cand: ["boom"])
    r = svc.firewall_configure(mode="secure-default")
    assert not r.ok and "not saved" in r.summary
    # ROLLED BACK: the prior valid mode is still persisted, not the rejected one.
    assert svc.config().firewall.mode == "compatibility"


def test_configure_surfaces_render_failure(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    def _boom(candidate=None):
        raise OSError("disk full")
    monkeypatch.setattr(svc, "firewall_scripts", _boom)
    r = svc.firewall_configure(mode="secure-default")
    assert not r.ok and "could not render" in r.summary
    # SCRIPTS FIRST, CONFIG LAST: a script-write failure leaves nothing persisted (not saved).
    assert "not saved" in r.summary


def test_configure_validate_before_write_leaves_config_and_scripts_intact(tmp_path, monkeypatch):
    # P2-2: an invalid candidate is caught BEFORE any persistent mutation — the previous config
    # and previously-rendered scripts are untouched (nothing half-written).
    svc = _svc(tmp_path)
    assert svc.firewall_configure(mode="compatibility").ok
    apply_path = svc._fw_script_paths()["firewall-apply.sh"]
    before = open(apply_path).read()
    from lhpc.core import firewall as fwm
    monkeypatch.setattr(fwm, "validate_candidate", lambda cand: ["boom"])
    r = svc.firewall_configure(mode="secure-default")
    assert not r.ok and "not saved" in r.summary
    assert svc.config().firewall.mode == "compatibility"      # config unchanged
    assert open(apply_path).read() == before                  # scripts unchanged


@pytest.mark.parametrize("err", ["config-error", "os-error"])
def test_configure_save_failure_keeps_the_saved_scripts(tmp_path, monkeypatch, err):
    """The scripts are rendered from the prospective config before the config is saved. When the
    save then fails, the operator's apply script must not carry the selection that was NOT saved
    (running the shown command would apply it): it is re-rendered from the saved config, and an
    OSError is a typed refusal, not a traceback."""
    from lhpc.core import config as _cfg
    svc = _svc(tmp_path)
    assert svc.firewall_configure(mode="compatibility").ok
    apply_path = svc._fw_script_paths()["firewall-apply.sh"]
    before = open(apply_path).read()

    def boom(*a, **k):
        raise (_cfg.ConfigError("rejected") if err == "config-error" else OSError("disk full"))
    monkeypatch.setattr(_cfg, "save_firewall_config", boom)
    r = svc.firewall_configure(mode="secure-default")
    assert not r.ok
    assert svc.config().firewall.mode == "compatibility"      # config unchanged
    assert open(apply_path).read() == before                  # scripts match the saved config


def test_fw_update_preflight_gates_nginx_unit(tmp_path, monkeypatch):
    # P1-2C: before self-update advances, abort when the firewall is installed, remote web is
    # exposed, and the boot-gated nginx unit cannot be brought current this run.
    from lhpc.core import updater_units as uu
    svc = _svc(tmp_path)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_remote_web_exposed", lambda: True)

    def _integ(nginx, managed):
        return {"per_unit": {uu.NGINX_UNIT: nginx}, "managed": managed}

    # foreign unit -> abort (cannot safely replace)
    monkeypatch.setattr(svc, "updater_integration", lambda: _integ(uu.FOREIGN, False))
    r = svc.firewall_update_nginx_preflight()
    assert r is not None and not r.ok and "repair-integration" in r.summary
    # owned-stale but MANAGED (bus-blocked, cannot daemon-reload) -> abort
    monkeypatch.setattr(svc, "updater_integration", lambda: _integ(uu.MODIFIED_OURS, True))
    assert svc.firewall_update_nginx_preflight() is not None
    # unit already OK -> proceed
    monkeypatch.setattr(svc, "updater_integration", lambda: _integ(uu.OK, True))
    assert svc.firewall_update_nginx_preflight() is None
    # owned-stale + INTERACTIVE (has bus) -> proceed, migrate post-advance
    monkeypatch.setattr(svc, "updater_integration", lambda: _integ(uu.MISSING, False))
    assert svc.firewall_update_nginx_preflight() is None
    # absent firewall or loopback-only -> no gating
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "absent")
    assert svc.firewall_update_nginx_preflight() is None


def test_fw_another_releases_nginx_unit_carries_the_gate(tmp_path, monkeypatch):
    # The other release's nginx unit (`compatible`) differs from this one only in a comment: the
    # boot gate is in it, so neither the preflight nor the after-advance step touches it.
    from lhpc.core import updater_units as uu
    svc = _svc(tmp_path)
    # Stubs the collaborators: the firewall is installed, remote web is exposed, and the
    # nginx unit reads `compatible` (a managed, bus-blocked console).
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "_fw_remote_web_exposed", lambda: True)
    monkeypatch.setattr(svc, "updater_integration",
                        lambda: {"per_unit": {uu.NGINX_UNIT: uu.COMPATIBLE}, "managed": True})
    assert svc.firewall_update_nginx_preflight() is None
    assert svc.firewall_update_after_advance() == []


def test_fw_post_update_reconcile_defers_to_fresh_process(tmp_path, monkeypatch):
    # A self-update must NOT regenerate firewall artifacts in the old (pre-update) process
    # — it marks, and the freshly-restarted new-code process reconciles on startup, then clears it.
    import os as _os
    from lhpc.core import updater_units as uu
    svc = _svc(tmp_path)
    _os.makedirs(svc._paths.under("state"), exist_ok=True)
    marker = "state/firewall-postupdate.pending"
    # no marker -> no-op
    assert svc.firewall_post_update_reconcile() == []
    # the OLD process only MARKS (never renders artifacts)
    svc._fw_mark_post_update()
    assert svc._marker_present(marker)
    # the FRESH process reconciles: render scripts + (here) unit already OK -> clears the marker
    ran = {"render": 0}
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_render",
                        lambda: (ran.__setitem__("render", 1), ActionResult(True, "ok"))[1])
    monkeypatch.setattr(svc, "updater_integration",
                        lambda: {"per_unit": {uu.NGINX_UNIT: uu.OK}, "managed": True})
    svc.firewall_post_update_reconcile()
    assert ran["render"] == 1
    assert not svc._marker_present(marker)                 # cleared after reconcile


def test_fw_post_update_reconcile_keeps_the_marker_when_the_render_fails(tmp_path, monkeypatch):
    """A render that fails at console startup leaves the old helper in the apply script; clearing
    the marker anyway would end every retry. The marker stays, the note names the command, and
    the next reconcile renders again and only then clears it."""
    import os as _os
    from lhpc.core import updater_units as uu
    svc = _svc(tmp_path)
    _os.makedirs(svc._paths.under("state"), exist_ok=True)
    marker = "state/firewall-postupdate.pending"
    svc._fw_mark_post_update()
    # Stubs the collaborator, systemd: the firewall integration reads as installed.
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "updater_integration",
                        lambda: {"per_unit": {uu.NGINX_UNIT: uu.OK}, "managed": True})
    renders = []

    def fails():
        renders.append(1)
        raise OSError("disk full")
    monkeypatch.setattr(svc, "firewall_scripts", fails)
    notes = svc.firewall_post_update_reconcile()
    assert renders == [1] and svc._marker_present(marker)
    assert any("lhpc firewall --script" in n for n in notes)
    monkeypatch.setattr(svc, "firewall_scripts", lambda: renders.append(2))
    svc.firewall_post_update_reconcile()
    assert renders == [1, 2] and not svc._marker_present(marker)


def test_fw_update_after_advance_migrates_owned_unit(tmp_path, monkeypatch):
    # P1-2 C: after a real advance the LHPC-owned nginx unit is brought current on disk —
    # interactive path daemon-reloads; managed path reports reload/reboot. (B, the scripts, is
    # rendered by the post-update reconcile, tested above.)
    from lhpc.core import updater_units as uu
    svc = _svc(tmp_path)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    written = {"n": 0}
    monkeypatch.setattr("lhpc.core.updater_units.write_set",
                        lambda ud, root: (written.__setitem__("n", written["n"] + 1), [])[1])
    reloads = {"n": 0}
    monkeypatch.setattr(svc._system.runner, "run",
                        lambda argv, timeout=None: (reloads.__setitem__("n", reloads["n"] + 1),
                                                    type("R", (), {"returncode": 0, "stdout": ""})())[1])
    # interactive owned-stale -> write + daemon-reload + note
    monkeypatch.setattr(svc, "updater_integration",
                        lambda: {"per_unit": {uu.NGINX_UNIT: uu.MODIFIED_OURS}, "managed": False})
    notes = svc.firewall_update_after_advance()
    assert written["n"] == 1 and reloads["n"] == 1
    assert any("reloaded systemd" in n for n in notes)
    # managed owned-stale -> write, NO daemon-reload, reload/reboot note
    written["n"] = reloads["n"] = 0
    monkeypatch.setattr(svc, "updater_integration", lambda: {
        "per_unit": {**{k: uu.OK for k in uu.ALL_UNITS}, uu.NGINX_UNIT: uu.MISSING}, "managed": True})
    notes = svc.firewall_update_after_advance()
    assert written["n"] == 1 and reloads["n"] == 0
    assert any("reboot is required" in n for n in notes)
    # an install without the service (no unit at all) gets none: only the operator's repair adds them
    written["n"] = reloads["n"] = 0
    monkeypatch.setattr(svc, "updater_integration",
                        lambda: {"per_unit": {k: uu.MISSING for k in uu.ALL_UNITS}, "managed": False})
    assert svc.firewall_update_after_advance() == [] and written["n"] == reloads["n"] == 0


def test_configure_runs_under_the_single_config_lock(tmp_path, monkeypatch):
    # P2-2/AR2: the whole validate+scripts+save operation must run under ONE config lock, so a
    # concurrent holder makes configure fail-fast "busy" (never write scripts beside another
    # request's config). Proven by making config_lock raise busy.
    import contextlib
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)

    @contextlib.contextmanager
    def _busy(paths, timeout=cfgmod.CONFIG_LOCK_TIMEOUT_S):
        raise cfgmod.ConfigLockBusy("config is busy — a long-running operation holds it")
        yield                                             # pragma: no cover — unreachable

    monkeypatch.setattr(cfgmod, "config_lock", _busy)
    r = svc.firewall_configure(mode="secure-default")
    assert not r.ok and "busy" in r.summary.lower()
    # no scripts were written while "busy" (nothing persisted)
    import os as _os
    base = svc._paths.under("config/files/firewall")
    assert not _os.path.exists(base) or "firewall-apply.sh" not in _os.listdir(base)


def test_configure_writes_scripts_atomically(tmp_path):
    # P2-2: scripts are written via a same-directory temp file + atomic rename (never truncated in
    # place), so no `.sh` is left half-written and no stray temp remains after success.
    import os as _os
    svc = _svc(tmp_path)
    assert svc.firewall_configure(mode="secure-default").ok
    base = svc._paths.under("config/files/firewall")
    names = _os.listdir(base)
    assert "firewall-apply.sh" in names
    assert not any(n.startswith(".tmp-") for n in names)    # rule-10: absence over a namespace; no value is compared by its prefix; no leftover temp files
    for n in ("firewall-apply.sh", "firewall-reset.sh", "firewall-cleanup.sh"):
        assert _os.access(_os.path.join(base, n), _os.X_OK)   # executable


_SSH_ROW = {"name": "SSH", "port": "22", "proto": "tcp", "from": "anywhere", "on": True}
_WAEV_ROW = {"name": "Waev", "port": "8792", "proto": "tcp", "from": "home", "on": True}


def _seed_open_ports(tmp_path, rows, mode="compatibility"):
    import json as _json
    (tmp_path / "config" / "local.toml").write_text(
        f"[firewall]\nmode = \"{mode}\"\nopen_ports = '{_json.dumps(rows)}'\n")


def _saved_open_ports(tmp_path):
    import json as _json
    import tomllib
    fw_table = tomllib.loads((tmp_path / "config" / "local.toml").read_text()).get("firewall", {})
    return _json.loads(fw_table.get("open_ports", "null"))


def test_recommended_preset_keeps_only_the_switched_on_ssh_rows(tmp_path):
    # "Use recommended settings" drops every other open port (never silently keeps an inbound
    # allowance) but keeps the switched-on SSH rows: the preset never closes SSH.
    svc = _svc(tmp_path)
    ssh2222 = dict(_SSH_ROW, name="SSH 2222", port="2222")
    _seed_open_ports(tmp_path, [_SSH_ROW, ssh2222, dict(_SSH_ROW, name="SSH 2223", port="2223", on=False),
                                _WAEV_ROW])
    assert svc.firewall_configure(recommended=True).ok
    assert svc.config().firewall.mode == "secure-default"
    assert _saved_open_ports(tmp_path) == [_SSH_ROW, ssh2222]


def test_ap_enabled_strict_boolean_parse(tmp_path):
    # P2-4: a hand-edited scalar like ap_enabled = "false" is truthy under bool() and must NOT
    # enable the AP rules — strict isinstance(bool) with a diagnostic, stays disabled.
    from lhpc.core.config import _parse_firewall
    diags = []
    cfg = _parse_firewall({"firewall": {"ap_enabled": "false", "ap_interface": "wlan0",
                                        "ap_cidr": "10.0.0.0/24"}}, diags)
    assert cfg.ap_enabled is False
    assert any("ap_enabled" in d for d in diags)
    # a real bool True with interface+cidr enables it.
    cfg2 = _parse_firewall({"firewall": {"ap_enabled": True, "ap_interface": "wlan0",
                                         "ap_cidr": "10.0.0.0/24"}}, [])
    assert cfg2.ap_enabled is True


def test_boot_gate_falls_back_to_loopback_when_unverified(tmp_path, monkeypatch):
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True)
    svc._invalidate_config()
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": False, "live_ok": False})
    from lhpc.core import firewall as fwm
    monkeypatch.setattr(fwm, "BOOT_GATE_WAIT_S", 0)
    promoted = {}
    monkeypatch.setattr("lhpc.core.webserver.stage_and_validate",
                        lambda system, paths, cfg, proxies: (
                            promoted.__setitem__("bind", cfg.bind) or (True, "", "staged")))
    monkeypatch.setattr("lhpc.core.webserver.promote_config",
                        lambda paths, conf: promoted.__setitem__("promoted", True) or {})
    r = svc.firewall_boot_gate()
    assert r.ok and "LOOPBACK-ONLY" in r.summary
    assert promoted["bind"] == "127.0.0.1" and promoted["promoted"] is True


def _fw_says(monkeypatch, *, verified, stale=False):
    monkeypatch.setattr(ControllerService, "firewall_status", lambda self: {"config_ok": True, "live_ok": verified,
                                                                            "reason": "" if verified else "no-receipt",
                                                                            "helper_stale": stale})


@pytest.fixture
def started_loopback_only(tmp_path, monkeypatch):
    """`f(before, stale)` -> (box, the gate's result): an applied remote console and page; `before(box)`; then a boot on
    which the firewall is not verified in time (`stale`: its helper is an older build)."""
    from lhpc.core import config as cfgmod
    from lhpc.core import firewall as fwm

    def start(before=lambda box: None, stale=False):
        radios_fixture.write(tmp_path)
        box = nginx_fixture.Box(tmp_path)
        cfgmod.save_webserver_config(box.paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.1.0/24"])
        box.save("meshcore@r2", 8446)
        box.apply()
        before(box)
        monkeypatch.setattr(ControllerService, "_fw_integration_state", lambda self: "present")
        monkeypatch.setattr(fwm, "BOOT_GATE_WAIT_S", 0)
        _fw_says(monkeypatch, verified=False, stale=stale)
        gate = box.svc().firewall_boot_gate()
        assert gate.ok and "LOOPBACK-ONLY" in gate.summary
        box.start()
        assert _open_ports(box) == []
        return box, gate
    return start


def _open_ports(box):
    return sorted(ln.port for ln in box.nginx.tcp_listeners() if ln.ip != "127.0.0.1")


@pytest.mark.parametrize("stale", [False, True])
def test_a_console_that_started_loopback_only_opens_again_once_the_firewall_is_verified(started_loopback_only, monkeypatch, stale):
    box, gate = started_loopback_only(stale=stale)
    assert ("helper changed" in gate.summary) is stale
    assert "opens again by itself" in gate.summary
    assert box.svc().webserver_apply_complete_pending() is None and _open_ports(box) == []      # not verified yet
    _fw_says(monkeypatch, verified=True)
    assert box.svc().webserver_apply_complete_pending().ok
    assert _open_ports(box) == [8443, 8446]
    assert not box.svc().webserver_apply_pending()


@pytest.mark.parametrize("why", ["other settings wait", "the check fails", "the marker cannot be written"])
def test_a_console_that_will_not_open_by_itself_asks_for_the_apply(started_loopback_only, monkeypatch, why):
    real = runtime_fs.atomic_write

    def before(box):
        if why == "other settings wait":
            box.save("meshcore@r2", 8447)
        elif why == "the check fails":
            monkeypatch.setattr(ControllerService, "_ws_policy", lambda self, *a: 1 / 0)
        else:
            def disk_full(paths, path, *a, **k):
                if path == box.svc()._ws_apply_pending_path():
                    raise OSError("no space left")
                return real(paths, path, *a, **k)
            monkeypatch.setattr(runtime_fs, "atomic_write", disk_full)
    box, gate = started_loopback_only(before)
    assert "by itself" not in gate.summary and "then the webserver" in gate.summary
    assert not box.svc().webserver_apply_pending()
    _fw_says(monkeypatch, verified=True)
    assert box.svc().webserver_apply_complete_pending() is None and _open_ports(box) == []


def test_boot_gate_refusal_names_the_failing_dimension(tmp_path, monkeypatch):
    """One message for every cause (no receipt, stale receipt, changed intent, half-installed
    integration) is what made this unreadable live: the operator's own shell said verified while
    the gate said the opposite, with nothing naming the difference."""
    from lhpc.core import config as cfgmod
    from lhpc.core import firewall as fwm
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True)
    svc._invalidate_config()
    monkeypatch.setattr(fwm, "BOOT_GATE_WAIT_S", 0)
    monkeypatch.setattr("lhpc.core.webserver.stage_and_validate", lambda *a, **k: (True, "", "s"))
    monkeypatch.setattr("lhpc.core.webserver.promote_config", lambda paths, conf: {})

    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": False, "reason": "no-receipt"})
    assert "live rules unverified (no-receipt)" in svc.firewall_boot_gate().summary

    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": False, "live_ok": True, "reason": ""})
    assert "saved firewall settings differ" in svc.firewall_boot_gate().summary

    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "partial")
    assert "integration partial" in svc.firewall_boot_gate().summary


def _svc_stale_helper(tmp_path, monkeypatch, *, remote, rev="STALE-REV"):
    """A service whose (real) firewall_status reads a fresh verified receipt for the current intent,
    stamped with installed-helper revision `rev`; the console remote-exposed or not."""
    import time as _t
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0" if remote else "127.0.0.1",
                                 port=8443, remote_exposed=remote)
    svc._invalidate_config()
    rp = tmp_path / "check.json"
    monkeypatch.setattr(svc, "_fw_read_receipt", lambda path=None: _read_plain(rp))
    monkeypatch.setattr(svc, "_fw_integration_present", lambda: True)
    monkeypatch.setattr(svc, "_fw_units_enabled", lambda: True)
    monkeypatch.setattr(svc, "_fw_boot_id", lambda: "boot-x")
    _write_receipt(str(rp), intent_hash=fw.intent_hash(svc.firewall_candidate()),
                   boottime=_t.clock_gettime(_t.CLOCK_BOOTTIME), boot_id="boot-x",
                   **({"integration_rev": rev} if rev else {}))
    return svc


@pytest.mark.parametrize("remote", [True, False])
def test_reapply_notice_only_for_a_stale_helper(tmp_path, monkeypatch, remote):
    """An update that replaced the packaged helper leaves Live unverified, and the next boot starts
    the console loopback-only. The notice must say "before you reboot", name the loopback-only
    consequence exactly when remote web is configured, and give the commands that fix it."""
    import os as _os
    svc = _svc_stale_helper(tmp_path, monkeypatch, remote=remote)
    assert svc.firewall_status()["reason"] == "update-required"
    note = svc.firewall_reapply_notice()
    assert note is not None and note["remote"] is remote
    assert "before you reboot" in note["text"]
    assert ("LOOPBACK-ONLY" in note["text"]) is remote
    apply_sh = svc._paths.under("config/files/firewall/firewall-apply.sh")
    assert note["commands"][0] == f"lhpc firewall --script > /dev/null && sudo bash {apply_sh}"
    assert note["commands"][-1] == "lhpc webserver apply"
    # Before the restarted console reconciled, the script on disk embeds the OLD helper: re-render
    # it with the new code first.
    _os.makedirs(svc._paths.under("state"), exist_ok=True)
    svc._fw_mark_post_update()
    note = svc.firewall_reapply_notice()
    assert note["commands"][0] == f"lhpc firewall --script > /dev/null && sudo bash {apply_sh}"


def test_reapply_notice_rerenders_first_without_the_post_update_marker(tmp_path, monkeypatch):
    """A stale helper with NO post-update marker (the checkout moved outside the updater, or an
    update made by an earlier release, whose failed render dropped the marker): the apply script
    on disk may still embed the old helper, so the notice lists the re-render before the apply,
    or the re-apply installs the old helper again."""
    svc = _svc_stale_helper(tmp_path, monkeypatch, remote=True)
    assert not svc._marker_present("state/firewall-postupdate.pending")
    note = svc.firewall_reapply_notice()
    apply_sh = svc._paths.under("config/files/firewall/firewall-apply.sh")
    assert note["commands"][0] == f"lhpc firewall --script > /dev/null && sudo bash {apply_sh}"


def test_no_reapply_notice_when_the_helper_is_current(tmp_path, monkeypatch):
    """A control, not a regression: it pins that the notice above stays silent while the helper
    is current; it guards no defect of its own (no red-before)."""
    svc = _svc_stale_helper(tmp_path, monkeypatch, remote=True, rev=None)
    assert svc.firewall_status()["live_ok"]
    assert svc.firewall_reapply_notice() is None


def test_boot_gate_fallback_names_the_helper_update(tmp_path, monkeypatch):
    """The loopback fallback a stale helper causes says WHY and WHAT to run — the generic
    "live rules unverified" sent the operator hunting."""
    from lhpc.core import firewall as fwm
    svc = _svc_stale_helper(tmp_path, monkeypatch, remote=True)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(fwm, "BOOT_GATE_WAIT_S", 0)
    promoted = {}
    monkeypatch.setattr("lhpc.core.webserver.stage_and_validate",
                        lambda system, paths, cfg, proxies: (
                            promoted.__setitem__("bind", cfg.bind) or (True, "", "staged")))
    monkeypatch.setattr("lhpc.core.webserver.promote_config", lambda paths, conf: {})
    r = svc.firewall_boot_gate()
    assert r.ok and "LOOPBACK-ONLY" in r.summary and promoted["bind"] == "127.0.0.1"
    assert "firewall helper changed" in r.summary
    apply_sh = svc._paths.under("config/files/firewall/firewall-apply.sh")
    assert f"lhpc firewall --script > /dev/null && sudo bash {apply_sh}" in r.next_commands
    assert r.next_commands[-1] == "lhpc webserver apply"


def test_boot_gate_fallback_survives_a_failing_notice(tmp_path, monkeypatch):
    """The notice only words the fallback: if building it fails, the loopback-only config is
    already promoted and nginx must still start (exit 0), as before. A control, not a regression:
    it pins that the notice added nothing the fallback depends on (no red-before)."""
    from lhpc.core import firewall as fwm
    svc = _svc_stale_helper(tmp_path, monkeypatch, remote=True)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(fwm, "BOOT_GATE_WAIT_S", 0)
    monkeypatch.setattr("lhpc.core.webserver.stage_and_validate", lambda *a, **k: (True, "", "s"))
    monkeypatch.setattr("lhpc.core.webserver.promote_config", lambda paths, conf: {})

    def boom(st=None):
        raise RuntimeError("x")
    monkeypatch.setattr(svc, "firewall_reapply_notice", boom)
    r = svc.firewall_boot_gate()
    assert r.ok and "LOOPBACK-ONLY" in r.summary and "update-required" in r.summary


@pytest.mark.parametrize("stale", [True, False])
def test_doctor_is_not_ok_while_the_firewall_needs_a_reapply(tmp_path, monkeypatch, stale):
    svc = _svc_stale_helper(tmp_path, monkeypatch, remote=True,
                            rev="STALE-REV" if stale else None)
    # Stub the host dependency probe: this FakeSystem has none of the controller's packages, which
    # would make doctor non-OK on its own and hide the verdict under test.
    monkeypatch.setattr(svc, "controller_system_deps", lambda: [])
    r = svc.doctor()
    flagged = [d for d in r.details if "FIREWALL RE-APPLY REQUIRED" in d]
    apply_sh = str(svc._paths.under("config/files/firewall/firewall-apply.sh"))
    assert r.ok is not stale
    assert bool(flagged) is stale
    assert any(f"sudo bash {apply_sh}" in d for d in r.details) is stale


def test_boot_gate_allows_when_verified(tmp_path, monkeypatch):
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True)
    svc._invalidate_config()
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": True})
    called = {"staged": False}
    monkeypatch.setattr("lhpc.core.webserver.stage_and_validate",
                        lambda *a, **k: called.__setitem__("staged", True) or (True, "", ""))
    r = svc.firewall_boot_gate()
    assert r.ok and "allowed" in r.summary and called["staged"] is False   # no rewrite


def test_boot_gate_noop_without_integration(tmp_path):
    svc = _svc(tmp_path)
    assert svc.firewall_boot_gate().ok


# --- FW-8: uninstall gate + stance-string drift ----------------------------------------------

def test_uninstall_refuses_while_firewall_integration_installed():
    src = (repo_paths.REPO / "uninstall.sh").read_text()
    # SECURITY REGRESSION: the firewall roots must be HARD-CODED with NO caller-controlled override.
    # A variable-driven root (even one named LHPC_TEST_*) lets a production caller point the
    # preflight at an empty dir and orphan a live, boot-persistent firewall. The shipped script must
    # therefore contain no such override at all; the hermetic test seam lives only in the tests
    # (they run a copy with the canonical roots substituted).
    assert "LHPC_TEST_FW" not in src
    assert 'FW_ETC="/etc/lhpc"' in src
    assert 'FW_SYSD="/etc/systemd/system"' in src
    assert 'FW_HELPER="${FW_ETC}/firewall-helper"' in src
    assert "managed firewall integration is still installed" in src
    assert "firewall-reset.sh" in src
    # ownership-metadata-missing also blocks (never orphan a boot-persistent firewall)
    assert "$FW_META is missing or unreadable — refusing" in src


def test_apply_script_renders_from_real_candidate(tmp_path):
    # End-to-end: derive candidate -> render apply script -> valid bash embedding the helper.
    import subprocess
    svc = _svc(tmp_path)
    scripts = svc.firewall_scripts()
    for name in ("firewall-apply.sh", "firewall-reset.sh", "firewall-cleanup.sh"):
        p = scripts[name]
        assert subprocess.run(["bash", "-n", p]).returncode == 0


# --- FW rev-8 matrix completeness ------------------------------------------------------------

def test_dhcp_directions_are_distinct_client_vs_ap_server():
    from lhpc.core import firewall_helper as fh
    # AP enabled: baseline CLIENT reply 67->68 AND AP-server DISCOVER 68->67 both present,
    # and they are different rules (never conflated).
    cand = _candidate(ap={"enabled": True, "interface": "wlan0", "cidr": "10.42.0.0/24"})
    m = fh.resolve_model(cand, ownership_id="x")
    texts = [fh._rule_spec(r)[0] for r in m["rules"]]
    assert "meta nfproto ipv4 udp sport 67 udp dport 68 accept" in texts   # client reply (v4)
    assert any("sport 68 udp dport 67" in t for t in texts)       # AP DISCOVER (server)
    # AP DISCOVER is interface-scoped, NEVER source-CIDR-scoped.
    disc = next(t for t in texts if "sport 68 udp dport 67" in t)
    assert 'iifname "wlan0"' in disc and "saddr" not in disc


def test_endpoint_family_scoping_v4_v6_dual(tmp_path):
    from lhpc.core import firewall_helper as fh
    eps = [
        _ep(id="a.tcp-1000", port=1000, family="ipv4", addr="0.0.0.0",
            deny_default=False, selected=True, allow_cidrs=[]),
        _ep(id="b.tcp-1001", port=1001, family="ipv6", addr="::",
            deny_default=False, selected=True, allow_cidrs=[]),
        _ep(id="c.tcp-1002", port=1002, family="dual", addr="*",
            deny_default=False, selected=True, allow_cidrs=[]),
    ]
    cand = _candidate(endpoints=eps)
    m = fh.resolve_model(cand, ownership_id="x")
    texts = [fh._rule_spec(r)[0] for r in m["rules"]]
    assert "meta nfproto ipv4 tcp dport 1000 accept" in texts     # v4-only
    assert "meta nfproto ipv6 tcp dport 1001 accept" in texts     # v6-only, never v4
    assert "tcp dport 1002 accept" in texts                       # dual: no family atom
    assert "meta nfproto ipv4 tcp dport 1001 accept" not in texts


def test_freshness_immune_to_wallclock_jump(tmp_path, monkeypatch):
    import time as _t
    svc = _svc(tmp_path)
    monkeypatch.setattr(svc, "_fw_boot_id", lambda: "b")
    now_bt = _t.clock_gettime(_t.CLOCK_BOOTTIME)
    # A receipt whose WALL clock is wildly wrong but whose BOOTTIME is current is still fresh.
    assert svc._fw_receipt_fresh({"boot_id": "b", "boottime": now_bt, "walltime": 0})
    # An OLD boottime is stale regardless of wall clock.
    assert not svc._fw_receipt_fresh({"boot_id": "b", "boottime": now_bt - 99999,
                                      "walltime": 9e9})


def test_reset_interruption_recovers_forward(tmp_path):
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    # Simulate an interrupted reset: journal left at reset/begin, table still ours.
    fh.atomic_write(f"{etc}/firewall.journal.json",
                    _json.dumps({"op": "reset", "phase": "begin",
                                 "meta": {"ownership_id": "fixedid01"}}), 0o600)
    # The next helper invocation (a check) must finish the reset forward, not proceed as normal.
    fh.op_check(sysx, etc_dir=etc, run_dir=run)
    assert not (tmp_path / "etc" / "firewall.snapshot.json").exists()   # reset completed
    assert not (tmp_path / "etc" / "firewall.journal.json").exists()


# --- FW logs + anchor ------------------------------------------------------------------------

def test_helper_appends_to_firewall_log(tmp_path):
    from lhpc.core import firewall_helper as fh
    run = str(tmp_path / "run")
    fh.write_receipt(_FakeSys(), "verified", "", "IH", "MH", ["ip:custom"], run_dir=run)
    log = (tmp_path / "run" / "firewall.log").read_text()
    assert "verdict=verified" in log and "foreign=ip:custom" in log
    # bounded to the last 200 lines: a full log plus one append drops exactly the oldest line
    (tmp_path / "run" / "firewall.log").write_text("".join(f"line {i}\n" for i in range(200)))
    fh.append_log(run, "line 200")
    lines = (tmp_path / "run" / "firewall.log").read_text().splitlines()
    assert len(lines) == 200 and lines[0] == "line 1" and lines[-1] == "line 200"


def test_firewall_log_tail_reader(tmp_path, monkeypatch):
    from lhpc.core import firewall as fwm
    svc = _svc(tmp_path)
    logdir = tmp_path / "run"
    logdir.mkdir()
    (logdir / "firewall.log").write_text("bt=100 verdict=verified\nbt=160 verdict=mismatch\n")
    monkeypatch.setattr(fwm, "RECEIPT_PATH", str(logdir / "check.json"))
    path, lines = svc.firewall_log_tail()
    assert lines == ["bt=100 verdict=verified", "bt=160 verdict=mismatch"]
    assert svc.firewall_has_log() is True


def test_firewall_row_anchor_is_on_the_details_element(web, tmp_path):
    # The anchor must land on the <details> itself (so the hash-open logic opens the tab),
    # never on a wrapping <div> (closest('details') would then miss it).
    from htmlq import parse
    row = parse(_svc_client(web, tmp_path).get("/stacks?open=kiss").get_data(as_text=True)).by_id("firewall-row")
    assert row is not None and row.tag == "details" and row.has_class("advcfg")


def _svc_client(web, tmp_path):
    # The factory builds a fresh service per request (the former inline factory was `_svc` verbatim).
    return web(service_factory=lambda: _svc(tmp_path))


def test_dashboard_logs_link_in_header_and_fw_line(web, tmp_path, monkeypatch):
    from lhpc.core.services import ControllerService
    monkeypatch.setattr(ControllerService, "firewall_has_log", lambda self: True)
    from htmlq import parse
    doc = parse(_svc_client(web, tmp_path).get("/").get_data(as_text=True))
    # the firewall line's logs link, inside the webserver box
    assert doc.within(doc.by_id("wsbox")).find("a", href="/firewall/logs")


def test_reset_script_removes_known_files_then_rmdir():
    # FW-R10: no blind `rm -rf /etc/lhpc`. Remove KNOWN lhpc files (incl. the .firewall.lock
    # that once stranded a plain rmdir), then rmdir — which removes the dir ONLY if empty, so an
    # unexpected foreign file left there is preserved rather than recursively nuked.
    from lhpc.core import firewall as fwm
    reset = fwm.render_reset_script()
    assert "rm -rf /etc/lhpc" not in reset
    assert "rmdir /etc/lhpc" in reset
    for f in ("/etc/lhpc/.firewall.lock", "/etc/lhpc/firewall.meta.json",
              "/etc/lhpc/firewall.snapshot.json", fwm.CANDIDATE_DEST, fwm.HELPER_DEST):
        assert f in reset


def test_reset_script_refuses_without_a_trusted_helper():
    # P1-4: ownership + nftables verification lives ONLY in the trusted helper — never duplicated
    # in Bash. The reset requires the helper to be a regular, root-owned, executable, non-symlink
    # file; anything else REFUSES (exit 13) and tells the operator to reinstall it first. No
    # nft-in-Bash probe.
    from lhpc.core import firewall as fwm
    reset = fwm.render_reset_script()
    assert "nft list table inet lhpc" not in reset            # no ownership logic in Bash
    for tok in (f"[ -f {fwm.HELPER_DEST} ]", f"[ ! -L {fwm.HELPER_DEST} ]",
                f"[ -O {fwm.HELPER_DEST} ]", f"[ -x {fwm.HELPER_DEST} ]", "exit 13"):
        assert tok in reset


# --- FW-R1: audit remediation — false-green, over-open, crash ---------------------------------

def test_security_pill_never_green_for_allowed_unauth_port(tmp_path, monkeypatch):
    # P1-7: an operator-ALLOWED unauthenticated exposed port must never read "secure", even
    # with a live-verified firewall (the verified model ALLOWS it — it is genuinely exposed).
    from lhpc.core.services import ControllerService
    svc = _svc(tmp_path)
    cand = {"mode": "secure-default", "endpoints": [
        {"id": "meshtastic.tcp-4403", "proto": "tcp", "family": "dual", "addr": "*",
         "port": 4403, "allow_cidrs": [], "selected": True, "deny_default": True,
         "auth": "none"}]}
    monkeypatch.setattr(ControllerService, "firewall_status",
                        lambda self: {"live_ok": True, "config_ok": True, "candidate": cand})
    rows = [{"kind": "port", "port": "0.0.0.0:4403", "exposure": {"level": "bad"}}]
    pill = svc.security_pill(rows)
    assert pill["level"] == "bad" and pill["label"] == "exposed"     # NOT secure


def test_security_pill_never_green_upgrades_exposed_port_by_number(tmp_path, monkeypatch):
    # P2-3: even with a live-verified firewall that DROPS port 4403, an externally-exposed
    # listener on 4403 must NOT read as green — enforcement is scoped by proto/family/address,
    # so a same-numbered listener on a different address/family is not proven filtered. The pill
    # keeps the row's conservative exposure colour; firewall status is shown separately.
    from lhpc.core.services import ControllerService
    svc = _svc(tmp_path)
    cand = {"mode": "secure-default", "endpoints": [
        {"id": "meshtastic.tcp-4403", "proto": "tcp", "family": "dual", "addr": "*",
         "port": 4403, "allow_cidrs": [], "selected": False, "deny_default": True,
         "auth": "none", "band": ""}]}
    monkeypatch.setattr(ControllerService, "firewall_status",
                        lambda self: {"live_ok": True, "config_ok": True, "candidate": cand})
    # a same-NUMBER exposed listener (different address/family) is NOT upgraded to green.
    assert svc.security_pill([{"kind": "port", "port": "0.0.0.0:4403",
                              "exposure": {"level": "bad"}}])["level"] == "bad"
    assert svc.security_pill([{"kind": "port", "port": "0.0.0.0:8080",
                              "exposure": {"level": "bad"}}])["level"] == "bad"


def test_security_pill_not_green_when_config_stale(tmp_path, monkeypatch):
    from lhpc.core.services import ControllerService
    svc = _svc(tmp_path)
    cand = {"mode": "secure-default", "endpoints": [
        {"id": "meshtastic.tcp-4403", "proto": "tcp", "family": "dual", "addr": "*",
         "port": 4403, "allow_cidrs": [], "selected": False, "deny_default": True,
         "auth": "none"}]}
    # live but config drifted -> the applied model may not match -> NOT filtered
    monkeypatch.setattr(ControllerService, "firewall_status",
                        lambda self: {"live_ok": True, "config_ok": False, "candidate": cand})
    assert svc.security_pill([{"kind": "port", "port": "0.0.0.0:4403",
                              "exposure": {"level": "bad"}}])["level"] == "bad"


def test_endpoint_id_stable_across_port_change(tmp_path):
    # P1-2: the checkbox id must NOT contain the configured port (a port change loses it).
    svc = _svc(tmp_path)
    ids = {e["id"] for e in svc.firewall_candidate()["endpoints"]}
    assert "meshtastic-r1.tcp-4403" in ids                          # static port in id (K4b: per instance)
    # kiss id uses its STATIC 8001, not any configured override. Expose kiss (bind 0.0.0.0)
    # and change its port; the checkbox id must stay stable while the resolved port tracks.
    band = svc._config_band("kiss", "")
    _save_inst(svc, "kiss",
                           {"kiss_host": "0.0.0.0", "kiss_port": "9001"}, band)
    svc._invalidate_config()
    kiss_ids = [e for e in svc.firewall_candidate()["endpoints"]
                if e["id"].startswith("loraham-kiss-tnc")]
    assert kiss_ids and kiss_ids[0]["id"] == "loraham-kiss-tnc-r1.tcp-8001"  # stable
    assert kiss_ids[0]["port"] == 9001                              # resolved port still tracked


def test_bind_param_listener_on_all_v6_addresses_is_dual(tmp_path):
    # kiss/the MeshCom bridge bound `::` also accept IPv4 (bindv6only=0): an unticked one must be
    # dropped for BOTH families, not by an IPv6-only rule that leaves its IPv4 side open.
    from lhpc.core import config as _cfg, firewall_helper as fh
    svc = _svc(tmp_path)
    _save_inst(svc, "kiss", {"kiss_host": "::", "kiss_port": "9001"},
                           svc._config_band("kiss", ""))
    _cfg.save_firewall_config(svc._paths, mode="compatibility")   # unticked = an explicit drop
    svc._invalidate_config()
    cand = svc.firewall_candidate()
    ep = next(e for e in cand["endpoints"] if e["id"] == "loraham-kiss-tnc-r1.tcp-8001")
    assert (ep["family"], ep["addr"]) == ("dual", "*")
    m = fh.resolve_model(cand, ownership_id="x")
    kiss = [fh._rule_spec(r)[0] for r in m["rules"] if "dport 9001" in fh._rule_spec(r)[0]]
    assert kiss and not any("nfproto" in r for r in kiss), kiss


def test_proxy_ingress_family_follows_bind_not_dual(tmp_path):
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True,
                                 allowed_cidrs=["0.0.0.0/0"])
    svc._invalidate_config()
    ing = [e for e in svc.firewall_candidate()["proxy_ingress"] if e["port"] == 8443]
    assert ing and ing[0]["family"] == "ipv4"                       # IPv4 bind -> not dual


# --- FW-R2: boot-gate fail-closed ------------------------------------------------------------

def test_boot_gate_fails_closed_when_fallback_cannot_stage(tmp_path, monkeypatch):
    # P1-1: if the loopback fallback can't be staged, refuse to start nginx (ok=False → CLI
    # exit 1) rather than bind the promoted remote config.
    from lhpc.core import config as cfgmod, firewall as fwm
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True)
    svc._invalidate_config()
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": False, "live_ok": False})
    monkeypatch.setattr(fwm, "BOOT_GATE_WAIT_S", 0)
    monkeypatch.setattr("lhpc.core.webserver.stage_and_validate",
                        lambda *a, **k: (False, "nginx -t failed", ""))
    r = svc.firewall_boot_gate()
    assert not r.ok and "refusing to start nginx" in r.summary


def test_boot_gate_partial_install_goes_loopback_only(tmp_path, monkeypatch):
    # P1-3: a PARTIAL integration (a required artifact missing, or a pending-recovery journal)
    # must NOT be treated like absent — the boot gate goes straight to loopback-only rather than
    # letting nginx bind the remote listener ungated. No bounded wait (it could never go green).
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True)
    svc._invalidate_config()
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "partial")
    # A live_ok status would wrongly allow — assert partial ignores it and still goes loopback.
    monkeypatch.setattr(svc, "firewall_status", lambda: {"config_ok": True, "live_ok": True})
    promoted = {}
    monkeypatch.setattr("lhpc.core.webserver.stage_and_validate",
                        lambda system, paths, cfg, proxies: (
                            promoted.__setitem__("bind", cfg.bind) or (True, "", "staged")))
    monkeypatch.setattr("lhpc.core.webserver.promote_config",
                        lambda paths, conf: promoted.__setitem__("promoted", True) or {})
    r = svc.firewall_boot_gate()
    assert r.ok and "LOOPBACK-ONLY" in r.summary
    assert promoted["bind"] == "127.0.0.1" and promoted["promoted"] is True


def test_integration_state_classification(tmp_path, monkeypatch):
    # P1-3: 'present' requires ALL required artifacts and NO journal; a missing required artifact
    # or a present journal (pending recovery / unsafe) is 'partial'; nothing at all is 'absent'.
    from lhpc.core import firewall as fwm
    from lhpc.core.service_firewall import FirewallOpsMixin
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    (tmp_path / "config").mkdir(exist_ok=True)
    fake = FakeSystem()                                # presence driven via the filesystem seam
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    # the hermetic conftest fixture defaults this reader to "absent" suite-wide (host /etc
    # isolation); THIS test exercises the REAL classification, so bind the mixin original. Artifact
    # presence is expressed through FakeSystem.paths — no global os.path.exists monkeypatch.
    monkeypatch.setattr(svc, "_fw_integration_state",
                        FirewallOpsMixin._fw_integration_state.__get__(svc))
    assert svc._fw_integration_state() == "absent"
    for p in svc._fw_required_artifacts():
        fake.paths.add(p)
    assert svc._fw_integration_state() == "present"
    fake.paths.add(fwm.JOURNAL_DEST)                    # pending-recovery journal
    assert svc._fw_integration_state() == "partial"
    fake.paths.discard(fwm.JOURNAL_DEST)
    fake.paths.discard(fwm.SNAPSHOT_DEST)              # a required artifact missing
    assert svc._fw_integration_state() == "partial"


# --- FW-R3: recovery/reset ownership-proof + transactional install ---------------------------

def test_load_never_clobbers_foreign_table(tmp_path):
    # P1-5: a foreign table inet lhpc (no ownership comment) must NOT be destroyed by a load.
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    # Foreign table replaces ours; simulate a crash mid-apply (journal snapshot-committed).
    sysx.listing = _expected_live_json(cand, ownership="SOMEONE-ELSE")
    sysx.loaded_text = None
    fh.atomic_write(f"{etc}/firewall.journal.json",
                    _json.dumps({"op": "apply", "phase": "snapshot-committed",
                                 "old_snapshot": None}), 0o600)
    fh.op_check(sysx, etc_dir=etc, run_dir=run)
    assert sysx.loaded_text is None                        # recovery did NOT run our destroy+load


def test_reset_refuses_when_metadata_missing_but_table_present(tmp_path):
    # P1-5: no ownership metadata + a live inet lhpc table -> cannot prove ownership -> refuse.
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    import os as _os
    _os.makedirs(etc, exist_ok=True)
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(_candidate(), ownership="whoever")   # a table exists
    sysx.preexisting = True                                # ...live BEFORE this reset
    # no meta file written
    assert fh.op_reset(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_NOT_OWNED


def test_reset_keeps_metadata_when_table_not_cleared(tmp_path, monkeypatch):
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    # destroy is a no-op (table stays) -> reset must NOT delete metadata.
    orig_run = sysx.run
    def run_no_destroy(argv, **kw):
        if argv[:2] == ["nft", "destroy"]:
            return 0, "", ""                              # pretend success but table remains
        return orig_run(argv, **kw)
    monkeypatch.setattr(sysx, "run", run_no_destroy)
    rc = fh.op_reset(sysx, etc_dir=etc, run_dir=run)
    assert rc == fh.EXIT_FAIL
    assert (tmp_path / "etc" / "firewall.meta.json").exists()   # ownership record kept


def test_failed_first_apply_removes_bad_snapshot(tmp_path):
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _json.dumps({"nftables": [{"metainfo": {}},
                               {"table": {"family": "inet", "name": "lhpc",
                                          "comment": "lhpc-owned:fixedid01"}}]})  # mismatch
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    rc = fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run)
    assert rc == fh.EXIT_FAIL
    assert not (tmp_path / "etc" / "firewall.snapshot.json").exists()   # bad snapshot removed


def test_apply_script_validates_before_enabling_units():
    from lhpc.core import firewall as fwm
    s = fwm.render_apply_script('{"schema":1}')
    apply_i = s.index(f"{fwm.HELPER_DEST} apply {fwm.CANDIDATE_DEST}")
    enable_i = s.index("systemctl enable")
    assert apply_i < enable_i                              # apply (validate) BEFORE enabling


def test_uninstall_detects_partial_firewall_integration():
    src = (repo_paths.REPO / "uninstall.sh").read_text()
    assert "lhpc-firewall-check.service" in src and "lhpc-firewall-check.timer" in src
    assert '"${FW_SYSD}/lhpc-firewall-request.socket"' in src
    assert '"${FW_SYSD}/lhpc-firewall-request@.service"' in src
    assert "PARTIAL install" in src or "residual checker/timer" in src


# --- FW-R4: GET discipline, fail-closed validation, DHCP scoping ------------------------------

def test_settings_view_writes_no_scripts_on_get(tmp_path):
    # rendering the Firewall settings section must NOT write the operator scripts (a GET
    # side effect). The files are written during a mutation or a firewall pass.
    svc = _svc(tmp_path)
    svc.firewall_status()
    svc.firewall_settings_view()
    import os
    base = svc._paths.under("config/files/firewall")
    assert not os.path.exists(base) or not os.listdir(base)   # nothing written on GET
    # _fw_units_enabled (the only status subprocess before) is a filesystem check now: the
    # status path must issue NO systemctl call at all.
    assert not [c for c in svc._system.runner.calls if "is-enabled" in [str(x) for x in c]], \
        f"unit-enabled state must come from the filesystem: {svc._system.runner.calls}"


def test_units_enabled_reads_symlinks_not_systemctl(tmp_path, monkeypatch):
    from lhpc.core import firewall as fwm
    from lhpc.core.service_firewall import FirewallOpsMixin
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    (tmp_path / "config").mkdir(exist_ok=True)
    fake = FakeSystem()
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    # exercise the REAL reader (conftest defaults it to False suite-wide); a subprocess is a hard
    # failure — enablement is a pure filesystem WantedBy-symlink check, driven via FakeSystem.paths.
    monkeypatch.setattr(svc, "_fw_units_enabled",
                        FirewallOpsMixin._fw_units_enabled.__get__(svc))
    monkeypatch.setattr(svc._system.runner, "run",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("subprocess!")))
    assert svc._fw_units_enabled() is False               # no symlinks -> not enabled (no subprocess)
    wants = ("/etc/systemd/system/multi-user.target.wants/" + fwm.LOADER_UNIT,
             "/etc/systemd/system/timers.target.wants/" + fwm.CHECKER_TIMER)
    for w in wants:
        fake.paths.add(w)
    assert svc._fw_units_enabled() is True                # both WantedBy symlinks present
    fake.paths.discard(wants[0])
    assert svc._fw_units_enabled() is False               # one missing -> not fully enabled


def test_dhcp_rules_are_family_scoped():
    from lhpc.core import firewall_helper as fh
    m = fh.resolve_model(_candidate(), ownership_id="x")
    texts = [fh._rule_spec(r)[0] for r in m["rules"]]
    assert "meta nfproto ipv4 udp sport 67 udp dport 68 accept" in texts
    assert "meta nfproto ipv6 udp sport 547 udp dport 546 accept" in texts
    assert "udp sport 67 udp dport 68 accept" not in texts   # unscoped form gone


def test_receipt_reader_rejects_missing_mandatory_fields(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    rp = tmp_path / "r.json"
    import json as _json
    import os as _os
    from lhpc.core import firewall_helper as fh
    rp.write_text(_json.dumps({"protocol": fh.PROTOCOL_VERSION,   # current protocol, missing fields
                               "verdict": "verified"}))
    # bypass the root-owner check to reach the shape check
    real = _os.fstat
    monkeypatch.setattr("lhpc.core.service_firewall.stat.S_ISREG", lambda m: True)
    monkeypatch.setattr(_os, "fstat", lambda fd: type("S", (), {
        "st_mode": real(fd).st_mode & ~0o022, "st_uid": 0, "st_size": real(fd).st_size})())
    assert svc._fw_read_receipt(str(rp)) is None


# --- FW-R5/6/7: second-audit remediation -----------------------------------------------------

def test_concrete_console_bind_keeps_its_address(tmp_path):
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="192.168.178.5", port=8443,
                                 remote_exposed=True)
    svc._invalidate_config()
    ing = svc.firewall_candidate()["proxy_ingress"]
    assert ing and ing[0]["family"] == "ipv4" and ing[0]["addr"] == "192.168.178.5"


def test_meshcore_file_param_allow_derives_endpoint(tmp_path):
    svc = _svc(tmp_path)
    band = svc._config_band("meshcore", "")
    _save_inst(svc, "meshcore",
                             {"meshcore_allow": "192.168.178.0/24"}, band)
    svc._invalidate_config()
    mc = [e for e in svc.firewall_candidate()["endpoints"] if "meshcore" in e["id"]]
    # K4b: meshcore is 868's, meshcore@r2 on the default list: its port is r2's, 5000 + 133
    assert [(e["id"], e["port"]) for e in mc] == [("meshcore-node-r2.tcp-5000", 5133)]
    assert "192.168.178.0/24" in mc[0]["allow_cidrs"]


@pytest.mark.parametrize("allow, row", [
    ("0.0.0.0/0", []),                    # everyone: one unrestricted accept, as the host binds wide
    ("10.0.0.0/8", ["10.0.0.0/8"]),
    ("127.0.0.1", None),                  # loopback only: no row
])
def test_meshcore_allow_everyone_is_one_unrestricted_row(tmp_path, allow, row):
    svc = _svc(tmp_path)
    band = svc._config_band("meshcore", "")
    _save_inst(svc, "meshcore", {"meshcore_allow": allow}, band)
    svc._invalidate_config()
    mc = [e for e in svc.firewall_candidate()["endpoints"] if "meshcore" in e["id"]]
    assert ([e["allow_cidrs"] for e in mc] or [None]) == [row]
    # The host binds IPv4 0.0.0.0: an unrestricted row must not open IPv6 (kiss's 0.0.0.0 alike).
    assert all((e["family"], e["addr"]) == ("ipv4", "*") for e in mc)


@pytest.mark.parametrize("cidrs, row", [
    (["0.0.0.0/0", "192.168.5.0/24"], []),                 # as nginx reads the list: everyone
    (["192.168.5.0/24", "10.0.0.0/8"], ["10.0.0.0/8", "192.168.5.0/24"]),
])
def test_a_list_with_everyone_and_a_network_is_not_narrowed(tmp_path, cidrs, row):
    # the console's list and a page's (a Wi-Fi join adds the joined network to a page that is open to everyone)
    from lhpc.core import config as cfgmod
    svc = _svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=8443, remote_exposed=True, allowed_cidrs=cidrs)
    cfgmod.save_stackweb_config(svc._paths, "meshtastic", mode="lan", port=8445, allowed_cidrs=cidrs)
    svc._invalidate_config()
    rows = {e["port"]: e["allow_cidrs"] for e in svc.firewall_candidate()["proxy_ingress"]}
    assert (rows[8443], rows[8445]) == (row, row)


def test_endpoints_carry_auth_metadata(tmp_path):
    svc = _svc(tmp_path)
    auths = {e["id"]: e["auth"] for e in svc.firewall_candidate()["endpoints"]}
    assert auths.get("meshtastic-r1.tcp-4403") == auths.get("meshtastic-r2.tcp-4403") == "none"


def test_op_functions_report_busy_when_lock_held(tmp_path):
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    import os as _os
    _os.makedirs(etc, exist_ok=True)
    held = fh.OperationLock(f"{etc}/.firewall.lock")
    assert held.acquire(wait=True)
    try:
        import unittest.mock as _m
        calls = []          # the wait flag each operation asks the lock for, in call order
        with _m.patch.object(fh.OperationLock, "acquire",
                             lambda self, wait=True, timeout=0: calls.append(wait) or False):
            assert fh.op_check(_FakeSys(), etc_dir=etc, run_dir=run) == fh.EXIT_BUSY
            assert fh.op_load(_FakeSys(), etc_dir=etc, run_dir=run) == fh.EXIT_BUSY
            assert fh.op_apply(_FakeSys(), str(tmp_path / "cand.json"), etc_dir=etc, run_dir=run) == fh.EXIT_BUSY
            assert fh.op_reset(_FakeSys(), etc_dir=etc, run_dir=run) == fh.EXIT_BUSY
        assert calls == [False, True, True, True]     # only the periodic check never waits
    finally:
        held.release()


@pytest.mark.parametrize("op", ["check", "load", "apply", "reset"])
def test_every_operation_fails_closed_on_an_unknown_journal(tmp_path, op):
    """An interrupted operation of unknown state is never built on: every operation first runs the
    journal recovery and stops with EXIT_INTERNAL, the journal kept for the operator."""
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    journal = f"{etc}/firewall.journal.json"
    fh.atomic_write(journal, _json.dumps({"op": "apply", "phase": "bogus"}), 0o600)
    cand = tmp_path / "cand.json"
    cand.write_text(_json.dumps(_candidate()))
    sysx = _FakeSys()
    run_op = {"check": lambda: fh.op_check(sysx, etc_dir=etc, run_dir=run),
              "load": lambda: fh.op_load(sysx, etc_dir=etc, run_dir=run),
              "apply": lambda: fh.op_apply(sysx, str(cand), etc_dir=etc, run_dir=run),
              "reset": lambda: fh.op_reset(sysx, etc_dir=etc, run_dir=run)}[op]
    assert run_op() == fh.EXIT_INTERNAL
    assert os.path.exists(journal)


def test_failed_first_apply_tears_down_loaded_table(tmp_path):
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    sysx = _FakeSys()
    # load succeeds but verify mismatches -> first apply must DESTROY the loaded table.
    sysx.listing = _json.dumps({"nftables": [{"metainfo": {}},
                               {"table": {"family": "inet", "name": "lhpc",
                                          "comment": "lhpc-owned:fixedid01"}}]})
    destroyed = []
    orig = sysx.run
    def spy(argv, **kw):
        if argv[:2] == ["nft", "destroy"]:
            destroyed.append(argv)
        return orig(argv, **kw)
    sysx.run = spy
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    assert destroyed                                      # loaded table torn down


def test_failed_apply_whose_restore_fails_does_not_claim_the_old_ruleset_is_back(tmp_path):
    import json as _json

    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    sysx = _FakeSys()
    c1 = _candidate()
    p1 = tmp_path / "c1.json"
    p1.write_text(_json.dumps(c1))
    sysx.listing = _expected_live_json(c1)
    assert fh.op_apply(sysx, str(p1), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    c2 = _candidate()
    c2["proxy_ingress"][0]["port"] = 9444                 # the c1 listing stays: verify mismatches
    p2 = tmp_path / "c2.json"
    p2.write_text(_json.dumps(c2))
    loads = []
    orig = sysx.run
    def restore_fails(argv, **kw):
        if argv[:2] == ["nft", "-f"]:
            loads.append(argv)
            if len(loads) == 2:                           # the restore of the old snapshot
                return 1, "", "Error: restore failed"
        return orig(argv, **kw)
    sysx.run = restore_fails
    assert fh.op_apply(sysx, str(p2), etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    assert len(loads) == 2
    receipt = _json.loads((tmp_path / "run" / "check.json").read_text())
    assert receipt["verdict"] == "error"
    assert "previous ruleset restored" not in receipt["detail"]


def test_failed_restore_is_never_verified_until_live_matches_and_apply_retries(tmp_path):
    # Guard: the recovery record is the canonical snapshot, which a failed apply never promotes.
    import json as _json

    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    sysx = _FakeSys()
    c1 = _candidate()
    p1 = tmp_path / "c1.json"
    p1.write_text(_json.dumps(c1))
    sysx.listing = _expected_live_json(c1)
    assert fh.op_apply(sysx, str(p1), etc_dir=etc, run_dir=run) == fh.EXIT_OK
    c2 = _candidate()
    c2["proxy_ingress"][0]["port"] = 9444
    p2 = tmp_path / "c2.json"
    p2.write_text(_json.dumps(c2))
    loads = []
    orig = sysx.run
    def restore_fails(argv, **kw):
        if argv[:2] == ["nft", "-f"]:
            loads.append(argv)
            if len(loads) == 2:                           # the restore: live stays the new ruleset
                sysx.listing = _expected_live_json(c2)
                return 1, "", "Error: restore failed"
        return orig(argv, **kw)
    sysx.run = restore_fails
    assert fh.op_apply(sysx, str(p2), etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    receipt = tmp_path / "run" / "check.json"
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    assert _json.loads(receipt.read_text())["verdict"] == "mismatch"
    sysx.listing = _expected_live_json(c1)
    assert fh.op_check(sysx, etc_dir=etc, run_dir=run) == fh.EXIT_OK
    assert _json.loads(receipt.read_text())["verdict"] == "verified"
    assert fh.op_apply(sysx, str(p1), etc_dir=etc, run_dir=run) == fh.EXIT_OK


def test_failed_first_install_whose_table_state_is_unreadable_does_not_claim_restored(tmp_path):
    import json as _json

    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    other = _candidate()
    other["proxy_ingress"][0]["port"] = 9444
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(other)             # no snapshot; verify mismatches
    reads = []
    orig = sysx.run
    def unreadable_after_verify(argv, **kw):
        if argv[:4] == ["nft", "-j", "list", "table"] and sysx._loaded:
            reads.append(argv)
            if len(reads) == 2:                           # the post-failure table state
                return 1, "", "Error: Operation not permitted"
        return orig(argv, **kw)
    sysx.run = unreadable_after_verify
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    assert len(reads) == 2
    detail = _json.loads((tmp_path / "run" / "check.json").read_text())["detail"]
    assert detail == "apply failed at mismatch; no previous ruleset; table absence not verified (error)"


def test_failed_first_install_prints_what_failed_and_claims_no_previous_ruleset(tmp_path, capsys):
    import json as _json

    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    other = _candidate()
    other["proxy_ingress"][0]["port"] = 9444
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(other)             # no snapshot; verify mismatches
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    assert ["nft", "destroy", "table", fh.TABLE_FAMILY, fh.TABLE_NAME] in sysx.calls   # the new table went
    detail = _json.loads((tmp_path / "run" / "check.json").read_text())["detail"]
    assert detail == "apply failed at mismatch; no previous ruleset; no new table remains"
    assert capsys.readouterr().out.splitlines() == [detail]   # the operator reads the same words


def test_failed_first_install_whose_load_is_refused_leaves_no_table(tmp_path, capsys):
    import json as _json

    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    sysx = _FakeSys()
    orig = sysx.run
    def load_refused(argv, **kw):
        if argv[:2] == ["nft", "-f"]:
            sysx.calls.append(argv)
            return 1, "", "Error: load refused"               # nothing loaded: the table stays absent
        return orig(argv, **kw)
    sysx.run = load_refused
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(_candidate()))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    detail = _json.loads((tmp_path / "run" / "check.json").read_text())["detail"]
    assert detail == "apply failed at load-failed; no previous ruleset; no new table remains"
    assert capsys.readouterr().out.splitlines() == [detail]


def test_failed_first_install_whose_table_cannot_be_removed_is_not_called_gone(tmp_path, capsys):
    import json as _json

    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    cand = _candidate()
    other = _candidate()
    other["proxy_ingress"][0]["port"] = 9444
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(other)             # no snapshot; verify mismatches
    orig = sysx.run
    def destroy_fails(argv, **kw):
        if argv[:2] == ["nft", "destroy"]:
            sysx.calls.append(argv)
            return 1, "", "Error: Operation not permitted"
        return orig(argv, **kw)
    sysx.run = destroy_fails
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_FAIL
    detail = _json.loads((tmp_path / "run" / "check.json").read_text())["detail"]
    assert detail == "apply failed at mismatch; no previous ruleset; table absence not verified (ours)"
    assert capsys.readouterr().out.splitlines() == [detail]


def test_apply_refuses_owned_table_with_missing_snapshot(tmp_path):
    # AR2-P1: valid metadata + an LHPC-OWNED live table + a MISSING accepted snapshot must REFUSE
    # before any mutation — never enter the first-install teardown path and destroy the live table.
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)                                       # valid ownership metadata (fixedid01)
    cand = _candidate()
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)              # our OWNED table is live at entry...
    sysx.preexisting = True                               # ...but there is NO snapshot on disk
    destroyed = []
    orig = sysx.run
    sysx.run = lambda argv, **kw: (destroyed.append(argv) if argv[:2] == ["nft", "destroy"]
                                   else None, orig(argv, **kw))[1]
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    assert fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run) == fh.EXIT_INTERNAL
    assert not destroyed                                  # the owned table was NOT torn down
    assert not (tmp_path / "etc" / "firewall.snapshot.json").exists()   # nothing written


def test_receipt_reader_requires_complete_shape(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    rp = tmp_path / "r.json"
    import json as _json
    import os as _os
    from lhpc.core import firewall_helper as fh
    full = {"protocol": fh.PROTOCOL_VERSION, "integration_rev": "r", "verdict": "verified",
            "detail": "", "intent_hash": "a", "model_hash": "b", "boot_id": "c",
            "boottime": 1.0, "walltime": 2.0, "transitional": False, "foreign_tables": []}
    real = _os.fstat
    monkeypatch.setattr("lhpc.core.service_firewall.stat.S_ISREG", lambda m: True)
    monkeypatch.setattr(_os, "fstat", lambda fd: type("S", (), {
        "st_mode": real(fd).st_mode & ~0o022, "st_uid": 0, "st_size": real(fd).st_size})())
    rp.write_text(_json.dumps(full))
    assert svc._fw_read_receipt(str(rp)) is not None      # complete -> accepted
    for drop in ("walltime", "transitional", "foreign_tables", "detail", "integration_rev"):
        partial = dict(full)
        del partial[drop]
        rp.write_text(_json.dumps(partial))
        assert svc._fw_read_receipt(str(rp)) is None       # missing field -> rejected
    extra = dict(full)
    extra["surprise"] = 1
    rp.write_text(_json.dumps(extra))
    assert svc._fw_read_receipt(str(rp)) is None            # unknown field -> rejected


def test_ap_enabled_without_interface_or_cidr_is_rejected(tmp_path):
    svc = _svc(tmp_path)
    r = svc.firewall_configure(ap_enabled=True, ap_interface="", ap_cidr="")
    assert not r.ok and "Access-Point" in r.summary


def test_ap_dhcp_server_rule_is_family_scoped():
    from lhpc.core import firewall_helper as fh
    cand = _candidate(ap={"enabled": True, "interface": "wlan0", "cidr": "10.42.0.0/24"})
    m = fh.resolve_model(cand, ownership_id="x")
    disc = next(fh._rule_spec(r)[0] for r in m["rules"] if r.get("match") == "ap-dhcp-server")
    assert "meta nfproto ipv4" in disc and 'iifname "wlan0"' in disc


def _narrowing_env(tmp_path, monkeypatch, *, console_bind="0.0.0.0", cidrs="192.168.0.0/24",
                   ap=False):
    """A box whose firewall receipt was applied WITH the console exposed, and whose saved config has
    since removed that exposure. Returns (svc, applied_intent_hash)."""
    from lhpc.core import config as cfgmod
    from lhpc.core import firewall as fwm
    svc = _svc(tmp_path)
    if ap:
        cfgmod.save_firewall_config(svc._paths, ap_enabled=True, ap_interface="wlan0",
                                    ap_cidr="10.42.0.0/24")
    cfgmod.save_stackweb_config(svc._paths, "meshtastic", mode="lan", port=8445,
                                allowed_cidrs=[cidrs])
    cfgmod.save_webserver_config(svc._paths, bind=console_bind, port=8443, remote_exposed=True,
                                 allowed_cidrs=[cidrs])
    svc._invalidate_config()
    applied = fwm.intent_hash(svc.firewall_candidate())          # what the firewall was applied for
    cfgmod.save_webserver_config(svc._paths, bind="127.0.0.1", remote_exposed=False)
    svc._invalidate_config()
    monkeypatch.setattr(type(svc), "_fw_integration_state", lambda self: "present")
    monkeypatch.setattr(type(svc), "firewall_status",
                        lambda self: {"config_ok": False, "live_ok": False})   # intent changed
    monkeypatch.setattr(type(svc), "firewall_render",
                        lambda self: ActionResult(True, "firewall scripts regenerated"))
    monkeypatch.setattr(type(svc), "_fw_receipt_fresh", lambda self, r: True)
    monkeypatch.setattr(fwm, "integration_rev", lambda: "REV")
    monkeypatch.setattr(type(svc), "_fw_read_receipt",
                        lambda self, path=None: {"verdict": "verified", "integration_rev": "REV",
                                                 "intent_hash": applied})
    return svc, applied


def _listeners(monkeypatch, addrs):
    from lhpc.core import webserver as wsm
    monkeypatch.setattr(wsm, "listener_addresses", lambda system, port: list(addrs))


def test_narrowing_allowed_only_when_console_removal_is_the_whole_change(tmp_path, monkeypatch):
    """The gate must stop a port BINDING ahead of a verified firewall, never one being CLOSED — but
    it may only conclude that from the receipt's own intent hash. Proving the DELTA (current
    candidate + the removed console ingress == what the firewall was applied for) is what makes
    every stale-evidence bypass impossible."""
    svc, _applied = _narrowing_env(tmp_path, monkeypatch)
    _listeners(monkeypatch, ["0.0.0.0"])
    ok, msg, _cmds = svc.firewall_gate_activation({8445})
    assert ok, msg                                              # the real bug: closing the console


def test_narrowing_allowed_on_an_ap_managed_box(tmp_path, monkeypatch):
    """An AP-managed box emits the console ingress UNSCOPED; the reconstruction must do the same,
    or turning the console back to local-only is refused on every such box."""
    svc, _applied = _narrowing_env(tmp_path, monkeypatch, ap=True)
    _listeners(monkeypatch, ["0.0.0.0"])
    ok, msg, _cmds = svc.firewall_gate_activation({8445})
    assert ok, msg


def test_narrowing_refused_when_anything_else_changed_too(tmp_path, monkeypatch):
    from lhpc.core import config as cfgmod
    svc, _applied = _narrowing_env(tmp_path, monkeypatch)
    _listeners(monkeypatch, ["0.0.0.0"])
    cfgmod.save_stackweb_config(svc._paths, "meshtastic", allowed_cidrs=["10.0.0.0/8"])  # widened
    svc._invalidate_config()
    ok, msg, _cmds = svc.firewall_gate_activation({8445})
    assert not ok and "changes pending" in msg


def test_narrowing_refused_on_stale_or_foreign_receipt(tmp_path, monkeypatch):
    """A previous boot, a replaced helper, an unverified readback or a missing receipt must all fail
    closed — none of them prove the rules currently loaded."""
    svc, applied = _narrowing_env(tmp_path, monkeypatch)
    _listeners(monkeypatch, ["0.0.0.0"])

    monkeypatch.setattr(type(svc), "_fw_receipt_fresh", lambda self, r: False)   # previous boot
    assert not svc.firewall_gate_activation({8445})[0]
    monkeypatch.setattr(type(svc), "_fw_receipt_fresh", lambda self, r: True)

    for bad in ({"verdict": "mismatch", "integration_rev": "REV", "intent_hash": applied},
                {"verdict": "verified", "integration_rev": "OLD", "intent_hash": applied},
                {"verdict": "verified", "integration_rev": "REV", "intent_hash": "deadbeef"},
                None):
        monkeypatch.setattr(type(svc), "_fw_read_receipt", lambda self, path=None, b=bad: b)
        assert not svc.firewall_gate_activation({8445})[0]


def test_narrowing_allowed_under_a_released_helper(tmp_path, monkeypatch):
    """After an update the box still runs the released helper: its receipt proves the applied rules as well."""
    from lhpc.core import firewall as fw
    svc, applied = _narrowing_env(tmp_path, monkeypatch)
    _listeners(monkeypatch, ["0.0.0.0"])
    receipt = {"verdict": "verified", "integration_rev": fw.COMPATIBLE_HELPER_REVS[0], "intent_hash": applied}
    monkeypatch.setattr(type(svc), "_fw_read_receipt", lambda self, path=None: receipt)
    assert svc.firewall_gate_activation({8445})[0]


def test_narrowing_refused_when_the_previous_bind_is_unknown_or_ambiguous(tmp_path, monkeypatch):
    """The previous console bind comes from the LIVE listener, because the saved bind is already
    loopback. No listener, or more than one, means it cannot be reconstructed — refuse."""
    svc, _applied = _narrowing_env(tmp_path, monkeypatch)
    for addrs in ([], ["0.0.0.0", "192.168.0.5"]):
        _listeners(monkeypatch, addrs)
        assert not svc.firewall_gate_activation({8445})[0]


def test_narrowing_handles_a_concrete_console_bind(tmp_path, monkeypatch):
    """A concrete remote bind is legal and the candidate scopes the rule to that exact address, so
    the reconstruction uses the live address — canonicalized, since /proc reports a wildcard as
    0.0.0.0 while the candidate stores '*'."""
    svc, _applied = _narrowing_env(tmp_path, monkeypatch, console_bind="192.168.0.5")
    _listeners(monkeypatch, ["192.168.0.5"])
    assert svc.firewall_gate_activation({8445})[0]
    _listeners(monkeypatch, ["0.0.0.0"])                        # wrong address -> different hash
    assert not svc.firewall_gate_activation({8445})[0]


def test_console_still_remote_is_never_a_narrowing(tmp_path, monkeypatch):
    """Desired remote exposure that was verified but never activated must NOT open the gate — the
    exact stale-evidence bypass the audit described."""
    from lhpc.core import config as cfgmod
    svc, _applied = _narrowing_env(tmp_path, monkeypatch)
    _listeners(monkeypatch, ["0.0.0.0"])
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True)
    svc._invalidate_config()
    assert not svc.firewall_gate_activation({8443, 8445})[0]


def test_gate_never_names_a_script_it_could_not_render(tmp_path, monkeypatch):
    """No result may point at firewall-apply.sh unless THIS call rewrote it — a stale or missing
    script applies the wrong intent. Holds for the narrowing, the refusal and the
    partially-installed branch."""
    from lhpc.core import config as cfgmod
    svc, _applied = _narrowing_env(tmp_path, monkeypatch)
    _listeners(monkeypatch, ["0.0.0.0"])
    monkeypatch.setattr(type(svc), "firewall_render",
                        lambda self: ActionResult(False, "could not render firewall scripts: EACCES"))

    ok, msg, cmds = svc.firewall_gate_activation({8445})          # narrowing + render failure
    assert ok and "could not be regenerated" in msg and cmds == ["lhpc firewall --script"]

    cfgmod.save_stackweb_config(svc._paths, "meshtastic", allowed_cidrs=["10.0.0.0/8"])
    svc._invalidate_config()
    ok, msg, cmds = svc.firewall_gate_activation({8445})          # refusal + render failure
    assert not ok and "could NOT be regenerated" in msg
    assert not any("firewall-apply.sh" in c for c in cmds)

    monkeypatch.setattr(type(svc), "_fw_integration_state", lambda self: "partial")
    ok, msg, cmds = svc.firewall_gate_activation({8445})          # partial + render failure
    assert not ok and not any("firewall-apply.sh" in c for c in cmds)


# ---- directional coverage + containment verdict ------------------------------------------

def _sc(proto="tcp", family="dual", addr="*", port=4403, **kw):
    d = {"proto": proto, "family": family, "addr": addr, "port": port}
    d.update(kw)
    return d


def test_scope_covers_is_directional_not_overlap():
    # _scopes_overlap answers "could these touch?" and is deliberately permissive — right for
    # REFUSING an extra_allow, inverted for PROVING protection. Each row below is a case where
    # overlap says yes and coverage must say no; greening on overlap would put a green badge on a
    # port that is still reachable.
    from lhpc.core.firewall import _scopes_overlap, scope_covers
    ipv4_only, dual_listener = _sc(family="ipv4"), _sc(family="dual")
    concrete, wildcard = _sc(family="ipv4", addr="192.168.1.5"), _sc(family="ipv4", addr="*")
    for protector, listener in ((ipv4_only, dual_listener), (concrete, wildcard)):
        assert _scopes_overlap(protector, listener) is True      # the permissive answer
        assert scope_covers(protector, listener) is False        # the correct one
    assert scope_covers(_sc(), _sc(family="ipv4", addr="10.0.0.5")) is True   # dual covers ipv4
    assert scope_covers(_sc(), _sc(port=8080)) is False                        # port must match
    assert scope_covers(_sc(proto="udp"), _sc()) is False                      # proto must match


def test_ipv6_wildcard_listener_needs_dual_coverage():
    # tcp_listeners() tags each /proc record ipv4 or ipv6, never dual. A socket bound `::` with
    # the default bindv6only=0 ALSO accepts IPv4 while appearing only as one ipv6 record, so an
    # ipv6-only rule must not vouch for it.
    from lhpc.core.firewall import scope_covers
    v6_wildcard_listener = _sc(family="ipv6", addr="*")
    assert scope_covers(_sc(family="ipv6", addr="*"), v6_wildcard_listener) is False
    assert scope_covers(_sc(family="dual"), v6_wildcard_listener) is True


def _fwstat(mode="secure-default", eps=(), ing=(), extra=(), **kw):
    st = {"installed": True, "config_ok": True, "live_ok": True, "transitional": False,
          "candidate": {"mode": mode, "endpoints": list(eps),
                        "proxy_ingress": list(ing), "extra_allow": list(extra)}}
    st.update(kw)
    return st


def test_firewall_containment_verdicts(tmp_path):
    svc = _svc(tmp_path)
    from types import SimpleNamespace
    live = svc.listener_scopes(4403, [SimpleNamespace(family="ipv4", ip="0.0.0.0",
                                                      port=4403, inode=1)])
    allow = _sc(selected=True, allow_cidrs=["10.42.0.0/24"])
    deny = _sc(selected=False, allow_cidrs=[])
    open_ep = _sc(selected=True, allow_cidrs=[])
    cases = [
        # selected=False alone is NOT an early DROP: only a deny_default endpoint is dropped
        # ahead of the accepts. An ORDINARY unselected endpoint falls to the chain policy, where
        # a legal extra_allow may accept it first — so it must never read as denied/green.
        ("secure-default: deny_default unselected IS denied",
         _fwstat(eps=[dict(deny, deny_default=True)]), "denied"),
        ("secure-default: ORDINARY unselected is NOT denied",
         _fwstat(eps=[dict(deny, deny_default=False)]), "unknown"),
        ("ordinary unselected + overlapping extra_allow is never denied",
         _fwstat(eps=[dict(deny, deny_default=False)], extra=[_sc()]), "unknown"),
        ("secure-default LAN allow is a restriction", _fwstat(eps=[allow]), "restricted"),
        ("an unrestricted allow is open", _fwstat(eps=[open_ep]), "open"),
        # compatibility has chain policy ACCEPT: its CIDR allows are NOT installed as restrictions.
        ("compatibility CIDRs prove nothing", _fwstat("compatibility", eps=[allow]), "open"),
        ("compatibility still drops unselected", _fwstat("compatibility", eps=[deny]), "denied"),
        # A verified TRANSITIONAL ruleset may retain older transition_allow scopes that widen
        # reachability, so it never proves a restriction or an open port; its early DROPs still
        # come before every transition rule, so a dropped port stays denied.
        ("transitional keeps a deny_default drop",
         _fwstat(eps=[dict(deny, deny_default=True)], transitional=True), "denied"),
        ("transitional keeps a compatibility drop",
         _fwstat("compatibility", eps=[deny], transitional=True), "denied"),
        ("transitional proves no LAN restriction", _fwstat(eps=[allow], transitional=True), "unknown"),
        ("transitional proves no open allow", _fwstat(eps=[open_ep], transitional=True), "unknown"),
        ("stale config proves nothing", _fwstat(eps=[dict(deny, deny_default=True)], config_ok=False), "unknown"),
        ("unverified live proves nothing", _fwstat(eps=[dict(deny, deny_default=True)], live_ok=False), "unknown"),
        ("absent firewall proves nothing", _fwstat(eps=[dict(deny, deny_default=True)], installed=False), "unknown"),
        ("an unrelated port never matches", _fwstat(eps=[_sc(selected=False, port=8080)]), "unknown"),
        # extra_allow may overlap an ordinary endpoint and widen it; do not compute the union.
        ("a wider overlapping extra_allow kills a restriction claim",
         _fwstat(eps=[allow], extra=[_sc()]), "unknown"),
    ]
    for name, st, want in cases:
        assert svc.firewall_containment(live, st) == want, name


def test_containment_needs_proxy_ingress_or_endpoint_coverage(tmp_path):
    svc = _svc(tmp_path)
    from types import SimpleNamespace
    live = svc.listener_scopes(8443, [SimpleNamespace(family="ipv4", ip="0.0.0.0",
                                                      port=8443, inode=1)])
    ing = _sc(port=8443, allow_cidrs=["10.42.0.0/24"])
    assert svc.firewall_containment(live, _fwstat(ing=[ing])) == "restricted"
    # ...but not in compatibility mode, where proxy_ingress CIDRs are not restrictions.
    assert svc.firewall_containment(live, _fwstat("compatibility", ing=[ing])) == "open"
    assert svc.firewall_containment([], _fwstat(ing=[ing])) == "unknown"   # nothing listening


def _posture_row(**kw):
    from lhpc.core.webserver import posture
    return {"kind": "console", "posture": posture(**kw)}


def test_security_pill_only_claims_restricted_source_when_that_is_the_reason(tmp_path):
    # Every yellow used to read "lan-exposed / a no-auth port is reachable but restricted to
    # allowed sources". That is false for the other legitimate yellow, an authenticated listener
    # open to all source addresses. The reason is resolved where the row
    # is built and carried; security_pill stays a pure aggregator and never re-reads firewall state.
    svc = _svc(tmp_path)
    noauth_restricted = _posture_row(local=False, public=False, access_mode="no-auth",
                                     has_cidrs=True, scheme="https", firewall_contained=True)
    assert noauth_restricted["posture"]["sec_level"] == "warn"
    pill = svc.security_pill([noauth_restricted])
    assert pill["level"] == "warn" and pill["label"] == "lan-exposed"
    assert "restricted to allowed sources" in pill["title"]

    # authenticated but open to ALL source addresses -> yellow for a different reason
    authed_public = _posture_row(local=False, public=True, access_mode="auth-everywhere",
                                 has_cidrs=True, scheme="https")
    assert authed_public["posture"]["sec_level"] == "warn"
    p2 = svc.security_pill([authed_public])
    assert p2["level"] == "warn" and p2["label"] == "review"
    assert "restricted to allowed sources" not in p2["title"]

    # cleartext http that only this box can reach -> green, no line
    local_http = _posture_row(local=True, public=False, access_mode="no-auth",
                              has_cidrs=False, scheme="http")
    assert local_http["posture"]["sec_level"] == "ok"
    p3 = svc.security_pill([local_http])
    assert p3["label"] == "secure" and not p3["hints"]

    # MIXED yellow causes -> generic review, never the specific claim
    mixed = svc.security_pill([noauth_restricted, authed_public])
    assert mixed["level"] == "warn" and mixed["label"] == "review"


def test_a_yellow_port_row_only_claims_restriction_when_one_was_proven(tmp_path):
    # port_exposure("192.168.1.0/24") returns ("warn","LAN") with NO firewall input at all, and
    # two other paths in _dashboard_port_row also yield yellow without a verdict. Marking every
    # yellow port row `restricted_noauth` re-introduced the exact over-claim the reason plumbing
    # removes — and it bites a Zero where containment came back `unknown`.
    svc = _svc(tmp_path)
    proven = {"kind": "port", "exposure": {"level": "warn", "label": "LAN"},
              "warn_reason": "restricted_noauth", "live_scope": "exposed"}
    unproven = {"kind": "port", "exposure": {"level": "warn", "label": "LAN"},
                "warn_reason": "review", "live_scope": "exposed"}
    assert svc.security_pill([proven])["label"] == "lan-exposed"
    p = svc.security_pill([unproven])
    assert p["level"] == "warn" and p["label"] == "review"
    assert "restricted to allowed sources" not in p["title"]
    assert svc.security_pill([proven, unproven])["label"] == "review"     # mixed => generic


def test_an_absent_listener_never_claims_reachability(tmp_path):
    # A row may exist for status/UI purposes while nothing is listening. It is not an exposure,
    # so it must not contribute "a no-auth port is reachable" wording.
    svc = _svc(tmp_path)
    absent = {"kind": "port", "exposure": {"level": "warn", "label": "LAN"},
              "warn_reason": "", "live_scope": "absent", "in_summary": False}
    p = svc.security_pill([absent])
    assert p["level"] == "ok" and p["label"] != "lan-exposed"


# ---- production /proc/net/tcp6 evidence reaches the coverage rule in the right shape -------

def test_a_real_proc_net_tcp6_wildcard_row_is_wildcard_by_the_time_coverage_runs(tmp_path):
    # The `::` rule in scope_covers was right and production evidence never reached it: the kernel
    # writes the wildcard as 32 hex zeroes and the parser passed them through, so `listener_scopes`
    # (which recognises only "::") produced a CONCRETE address — and an ipv6-only rule then
    # "covered" a socket that still accepts IPv4. Drive the whole real chain, not scope_covers with
    # a hand-written addr="*", which is the test shape that missed this.
    from lhpc.core.probes.backends import parse_proc_net_tcp
    from lhpc.core.firewall import scope_covers
    table = ("  sl  local_address                         remote_address                        "
             "st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
             "   0: 00000000000000000000000000000000:1F63 00000000000000000000000000000000:0000 "
             "0A 00000000:00000000 00:00000000 00000000     0        0 26612 1 0000 100 0\n")
    listeners = parse_proc_net_tcp(table, "ipv6")
    assert [(l.family, l.port) for l in listeners] == [("ipv6", 0x1F63)]
    scopes = _svc(tmp_path).listener_scopes(0x1F63, listeners)
    assert scopes == [{"proto": "tcp", "family": "ipv6", "addr": "*", "port": 0x1F63}]
    v6_only = {"proto": "tcp", "family": "ipv6", "addr": "*", "port": 0x1F63}
    dual = {"proto": "tcp", "family": "dual", "addr": "*", "port": 0x1F63}
    assert scope_covers(v6_only, scopes[0]) is False    # `::` accepts IPv4 too
    assert scope_covers(dual, scopes[0]) is True


def test_other_ipv6_forms_stay_conservative():
    # Only the all-zero wildcard is normalised. ::1 and a concrete address keep their raw hex, so
    # they can never be mistaken for a wildcard (nor claimed as loopback on unproven grounds).
    from lhpc.core.probes.backends import _decode_hex_ip
    assert _decode_hex_ip("0" * 32) == "::"
    assert _decode_hex_ip("00000000000000000000000001000000") == "00000000000000000000000001000000"
    assert _decode_hex_ip("00000000000000000000FFFF0100007F") == "00000000000000000000ffff0100007f"


# ---- a genuinely ABSENT raw listener is not an exposure -----------------------------------

def _row(port, level, live_scope, warn_reason):
    return {"kind": "port", "port": port, "live_scope": live_scope,
            "exposure": {"level": level, "label": "LAN"}, "warn_reason": warn_reason,
            "in_summary": live_scope != "absent"}


def test_an_absent_raw_listener_contributes_no_exposure_at_all(tmp_path):
    # Clearing only `warn_reason` was not enough: security_pill bumped `worst` from the row's
    # LEVEL first, so a stopped helper with a LAN-shaped saved allow-list still made the whole box
    # read "Exposure present — verify the firewall / access mode."
    svc = _svc(tmp_path)
    pill = svc.security_pill([_row("5000", "warn", "absent", "")])
    assert pill["level"] == "ok"
    assert "Exposure" not in pill["title"] and "reachable" in pill["title"]
    # A red absent row is no different — the listener is DOWN, not reachable-and-open.
    assert svc.security_pill([_row("5000", "bad", "absent", "review")])["level"] == "ok"


def test_an_unverified_running_endpoint_stays_a_review_and_never_disappears(tmp_path):
    # UNVERIFIED is deliberately NOT absent: a listener exists, only its identity is in doubt.
    svc = _svc(tmp_path)
    pill = svc.security_pill([_row("8001", "warn", "unverified", "review")])
    assert pill["level"] == "warn" and pill["label"] == "review"


def test_a_restricted_live_endpoint_still_reads_lan_exposed(tmp_path):
    pill = _svc(tmp_path).security_pill([_row("8001", "warn", "exposed", "restricted_noauth")])
    assert pill["level"] == "warn" and pill["label"] == "lan-exposed"


def test_stack_start_gate_judges_the_saved_scope_only(tmp_path, monkeypatch):
    # a start runs exactly the saved configuration, so the gate's launch plan IS the saved
    # scope — a saved loopback kiss passes, a saved exposure with firewall changes pending refuses.
    svc = _svc(tmp_path)
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": False})
    assert svc.firewall_gate_stack_start("kiss", inst=KISS_R1)[0]        # saved config = loopback -> allowed
    _expose_kiss(svc)                                      # saved 0.0.0.0:9001
    allowed, msg, _cmds = svc.firewall_gate_stack_start("kiss", inst=KISS_R1)
    assert not allowed and "Firewall changes pending" in msg


def test_stack_start_gate_verified_refuses_a_saved_scope_the_model_lacks(tmp_path, monkeypatch):
    # The receipt vouches only for the modeled candidate: a saved port the applied model does not
    # cover (saved after the last apply) is refused until the firewall is applied again.
    svc = _svc(tmp_path)
    _expose_kiss(svc)                                      # saved 0.0.0.0:9001, modeled + verified
    monkeypatch.setattr(svc, "_fw_integration_state", lambda: "present")
    modeled = svc.firewall_candidate()
    monkeypatch.setattr(svc, "firewall_status",
                        lambda: {"config_ok": True, "live_ok": True, "candidate": modeled})
    assert svc.firewall_gate_stack_start("kiss", inst=KISS_R1)[0]        # exact saved scope -> allowed
    _save_inst(svc, "kiss", {"kiss_host": "0.0.0.0", "kiss_port": "9002"},
                           svc._config_band("kiss", ""))
    svc._invalidate_config()
    allowed, msg, _ = svc.firewall_gate_stack_start("kiss", inst=KISS_R1)
    assert not allowed
    assert "not covered by the applied firewall" in msg


def test_bootstrap_renders_the_firewall_scripts_the_console_names(tmp_path):
    # The dashboard, the Firewall panel and `lhpc firewall` all show `firewall-apply.sh` as the
    # apply command; a fresh install must therefore have the file — a copied command that ends
    # in "No such file or directory" is not an apply command.
    import os as _os
    svc = _svc(tmp_path)
    assert svc.bootstrap(apply=True).ok
    scripts = svc._fw_script_paths()
    for name in ("firewall-apply.sh", "firewall-reset.sh", "firewall-cleanup.sh"):
        assert _os.path.isfile(scripts[name]), name


def test_every_apply_sequence_ends_with_the_webserver_apply(tmp_path):
    # The firewall script alone leaves the gated listeners unactivated; every place that hands
    # the operator the apply sequence names `lhpc webserver apply` as its last line.
    from lhpc.core.service_base import ActionResult
    svc = _svc(tmp_path)
    assert svc._fw_apply_commands(ActionResult(True, "rendered"))[-1] == "lhpc webserver apply"
    assert svc.firewall_settings_view()["webserver_apply_cmd"] == "lhpc webserver apply"
    lines = svc._fw_apply_lines()
    assert lines == [f"lhpc firewall --script > /dev/null && sudo bash {svc._paths.under('config/files/firewall/firewall-apply.sh')}",
                     "sudo systemctl start lhpc-firewall-check.service", "lhpc webserver apply"]


def test_bootstrap_on_an_existing_root_restores_missing_firewall_scripts(tmp_path):
    # An older install (or a hand-deleted directory) has no scripts: the dry run plans the one
    # render, the apply writes it, a further bootstrap has nothing to do.
    import os as _os, shutil as _sh
    svc = _svc(tmp_path)
    assert svc.bootstrap(apply=True).ok
    _sh.rmtree(svc._paths.under("config/files/firewall"))
    dry = svc.bootstrap(apply=False)
    assert dry.data["changes"] == 1 and "render the firewall operator scripts" in "\n".join(dry.details)
    assert svc.bootstrap(apply=True).ok
    assert _os.path.isfile(svc._fw_script_paths()["firewall-apply.sh"])
    assert svc.bootstrap(apply=False).data["changes"] == 0


def test_a_gate_deferred_apply_raises_the_persistent_notice_until_the_marker_clears(web, tmp_path, monkeypatch):
    # End to end: the firewall gate refuses a console Apply -> the durable marker is set -> every
    # page carries the notice; the marker cleared (the watchdog's completion) -> the notice is gone.
    fw = {"installed": True, "config_ok": False, "boot_ok": True, "live_ok": False,
          "transitional": False, "foreign": [], "reason": "changes-pending",
          "line": "Firewall: Changes pending", "level": "warn", "candidate": None}
    svc = _svc_gate_pending(tmp_path, monkeypatch, fw)
    r = svc.webserver_apply()
    assert not r.ok and r.data.get("firewall_gate") == "pending"
    assert svc.webserver_apply_pending() is True
    client = web(service_factory=lambda: svc)
    body = client.get("/", headers={"Host": "127.0.0.1"}).get_data(as_text=True)
    assert 'id="fw-pending-notice"' in body and "#firewall-apply" in body
    svc._ws_apply_pending_clear()
    body = client.get("/", headers={"Host": "127.0.0.1"}).get_data(as_text=True)
    assert 'id="fw-pending-notice"' not in body


# --- finding 136: a routed-only table (NetworkManager's shared-AP NAT) is not "foreign" ----------

def _nm_shared_ruleset(*extra_chains):
    """The ruleset measured on a Zero 2 W running the product's Wi-Fi AP: lhpc's own table plus
    NetworkManager's `nm-shared-wlan0` with a postrouting NAT and a forward filter base chain."""
    return {"nftables": [
        {"metainfo": {"version": "1.1.3"}},
        {"table": {"family": "inet", "name": "lhpc", "handle": 1}},
        {"chain": {"family": "inet", "table": "lhpc", "name": "input", "handle": 1,
                   "type": "filter", "hook": "input", "prio": 0, "policy": "drop"}},
        {"table": {"family": "ip", "name": "nm-shared-wlan0", "handle": 2}},
        {"chain": {"family": "ip", "table": "nm-shared-wlan0", "name": "nat_postrouting",
                   "handle": 1, "type": "nat", "hook": "postrouting", "prio": 100,
                   "policy": "accept"}},
        {"chain": {"family": "ip", "table": "nm-shared-wlan0", "name": "filter_forward",
                   "handle": 2, "type": "filter", "hook": "forward", "prio": 0,
                   "policy": "accept"}},
        # NM's rules as measured: one masquerade on postrouting; accepts and rejects on forward.
        {"rule": {"family": "ip", "table": "nm-shared-wlan0", "chain": "nat_postrouting",
                  "handle": 5, "expr": [
                      {"match": {"op": "==", "left": {"payload": {"protocol": "ip",
                                                                   "field": "saddr"}},
                                 "right": {"prefix": {"addr": "10.42.0.0", "len": 24}}}},
                      {"masquerade": None}]}},
        {"rule": {"family": "ip", "table": "nm-shared-wlan0", "chain": "filter_forward",
                  "handle": 6, "expr": [
                      {"match": {"op": "==", "left": {"meta": {"key": "iifname"}},
                                 "right": "wlan0"}},
                      {"reject": None}]}},
        *extra_chains]}


def _foreign(listing, rc=0):
    from lhpc.core import firewall_helper as fh
    sysx = _FakeSys()
    sysx.tables_listing = listing
    if rc:
        sysx.run = lambda argv, timeout=30.0, stdin_text=None: (rc, "", "Error: permission denied")
    return fh.list_foreign_tables(sysx)


def test_foreign_tables_excuse_a_forward_postrouting_only_table():
    # Red before the fix: the table list alone named ip:nm-shared-wlan0, so the dashboard warned
    # that a foreign chain "may drop" although no chain of it sees the box's own traffic.
    assert _foreign(_nm_shared_ruleset()) == []


def test_foreign_tables_keep_a_table_with_an_input_hook():
    extra = {"chain": {"family": "ip", "table": "nm-shared-wlan0", "name": "filter_input",
                       "handle": 3, "type": "filter", "hook": "input", "prio": 0,
                       "policy": "accept"}}
    assert _foreign(_nm_shared_ruleset(extra)) == ["ip:nm-shared-wlan0"]


def test_foreign_tables_keep_a_table_without_a_base_chain():
    listing = {"nftables": [
        {"table": {"family": "inet", "name": "lhpc"}},
        {"table": {"family": "inet", "name": "custom"}},
        {"chain": {"family": "inet", "table": "custom", "name": "helper", "handle": 1}}]}
    assert _foreign(listing) == ["inet:custom"]


def test_foreign_tables_keep_a_table_with_a_malformed_chain():
    extra = {"chain": {"family": "ip", "table": "nm-shared-wlan0", "name": "odd", "hook": 7}}
    assert _foreign(_nm_shared_ruleset(extra)) == ["ip:nm-shared-wlan0"]


def test_foreign_tables_keep_every_table_when_a_chain_cannot_be_attributed():
    extra = {"chain": {"name": "orphan", "hook": "input"}}       # no family/table
    assert _foreign(_nm_shared_ruleset(extra)) == ["ip:nm-shared-wlan0"]


def test_foreign_tables_keep_a_filter_postrouting_chain():
    # A filter chain on postrouting sees the box's OWN output and can drop it: only a nat
    # postrouting chain (NM's nat_postrouting, still excused above) is harmless.
    extra = {"chain": {"family": "ip", "table": "nm-shared-wlan0", "name": "filter_post",
                       "handle": 4, "type": "filter", "hook": "postrouting", "prio": 0,
                       "policy": "drop"}}
    assert _foreign(_nm_shared_ruleset(extra)) == ["ip:nm-shared-wlan0"]


def test_foreign_tables_keep_a_base_chain_without_a_type():
    # A forward hook alone is not enough: a base chain whose type is missing is malformed.
    extra = {"chain": {"family": "ip", "table": "nm-shared-wlan0", "name": "untyped",
                       "handle": 7, "hook": "forward", "prio": 0, "policy": "accept"}}
    assert _foreign(_nm_shared_ruleset(extra)) == ["ip:nm-shared-wlan0"]


def test_foreign_tables_keep_a_nat_postrouting_chain_that_drops():
    # nft accepts a drop verdict in a nat chain; such a chain can drop the box's own output.
    extra = {"rule": {"family": "ip", "table": "nm-shared-wlan0", "chain": "nat_postrouting",
                      "handle": 8, "expr": [{"drop": None}]}}
    assert _foreign(_nm_shared_ruleset(extra)) == ["ip:nm-shared-wlan0"]


def test_foreign_tables_keep_a_nat_postrouting_chain_that_jumps():
    # A jump/goto could reach a regular chain that drops: not provably address-rewrite-only.
    extra = {"rule": {"family": "ip", "table": "nm-shared-wlan0", "chain": "nat_postrouting",
                      "handle": 9, "expr": [{"jump": {"target": "elsewhere"}}]}}
    assert _foreign(_nm_shared_ruleset(extra)) == ["ip:nm-shared-wlan0"]


def test_foreign_tables_keep_a_nat_postrouting_chain_with_a_verdict_map():
    # A named verdict map can hold a drop that the chain's own rule never spells out.
    extra = {"rule": {"family": "ip", "table": "nm-shared-wlan0", "chain": "nat_postrouting",
                      "handle": 10, "expr": [{"vmap": {"key": {"meta": {"key": "oifname"}},
                                                       "data": "@vm"}}]}}
    assert _foreign(_nm_shared_ruleset(extra)) == ["ip:nm-shared-wlan0"]


def test_foreign_tables_keep_a_nat_postrouting_chain_that_queues():
    # queue hands the packet to a userspace program, which may drop it.
    extra = {"rule": {"family": "ip", "table": "nm-shared-wlan0", "chain": "nat_postrouting",
                      "handle": 11, "expr": [{"queue": {"num": 0}}]}}
    assert _foreign(_nm_shared_ruleset(extra)) == ["ip:nm-shared-wlan0"]


def test_foreign_tables_unreadable_ruleset_is_unknown():
    assert _foreign(_nm_shared_ruleset(), rc=1) is None


def test_a_stacks_render_builds_the_firewall_candidate_once(web, monkeypatch):
    # The Stacks page built the firewall status for its wide reads and again for the settings
    # section (1.8 s for the two on a Zero); the section now takes the status the page has.
    from lhpc.core import service_firewall as sf
    n = []
    orig = sf.FirewallOpsMixin.firewall_candidate
    monkeypatch.setattr(sf.FirewallOpsMixin, "firewall_candidate",
                        lambda self, *a, **k: (n.append(1), orig(self, *a, **k))[1])
    assert web().get("/stacks").status_code == 200
    assert len(n) == 1


def test_the_firewall_settings_view_is_the_same_with_the_status_handed_in(tmp_path):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.firewall_settings_view(svc.firewall_status()) == svc.firewall_settings_view()


def test_the_firewall_listener_list_needs_no_status_snapshot(tmp_path, monkeypatch):
    # The listener list is the manifest's; building a whole status snapshot for it cost a firewall-
    # only read (the firewall page, the CLI) a full assessment of every stack.
    from lhpc.core import status as statusmod
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    mapped, unmapped = svc._fw_listener_endpoints()
    ids = [(s.id, c.id, e.address) for s, c, e in mapped + unmapped]
    assessed, orig = [], statusmod.StatusProber.assess_stacks
    monkeypatch.setattr(statusmod.StatusProber, "assess_stacks",
                        lambda self, stacks: (assessed.append(1), orig(self, stacks))[1])
    svc.invalidate_snapshot()
    mapped2, unmapped2 = svc._fw_listener_endpoints()
    assert [(s.id, c.id, e.address) for s, c, e in mapped2 + unmapped2] == ids and ids
    assert assessed == []


# --- open ports (docs/firewall.md "Open ports") --------------------------------------------------

def _range_entry(port, port_end, cidr="192.168.1.0/24", proto="tcp", family="ipv4"):
    return {"proto": proto, "family": family, "addr": "*", "port": port, "port_end": port_end, "cidr": cidr}


def _apply(tmp_path, cand):
    """op_apply of `cand` on a fake box whose live table matches; (exit code, loaded nft text, applied model)."""
    import json as _json
    from lhpc.core import firewall_helper as fh
    etc, run = str(tmp_path / "etc"), str(tmp_path / "run")
    _seed_meta(etc)
    sysx = _FakeSys()
    sysx.listing = _expected_live_json(cand)
    p = tmp_path / "c.json"
    p.write_text(_json.dumps(cand))
    rc = fh.op_apply(sysx, str(p), etc_dir=etc, run_dir=run)
    snap = tmp_path / "etc" / "firewall.snapshot.json"
    model = _json.loads(snap.read_text())["model"] if snap.exists() else None
    return rc, sysx.loaded_text or "", model


def test_a_port_range_renders_one_rule_with_the_whole_range(tmp_path):
    from lhpc.core import firewall_helper as fh
    rc, text, model = _apply(tmp_path, _candidate(extra_allow=[_range_entry(8000, 8010)]))
    assert rc == fh.EXIT_OK
    assert "\t\tip saddr 192.168.1.0/24 tcp dport 8000-8010 accept" in text.splitlines()
    ranged = [e["rule"]["expr"] for e in fh.expected_listing(model) if "rule" in e
              and any(x.get("match", {}).get("right") == {"range": [8000, 8010]} for x in e["rule"]["expr"])]
    assert ranged == [[
        {"match": {"op": "==", "left": {"payload": {"protocol": "ip", "field": "saddr"}},
                   "right": {"prefix": {"addr": "192.168.1.0", "len": 24}}}},
        {"match": {"op": "==", "left": {"payload": {"protocol": "tcp", "field": "dport"}},
                   "right": {"range": [8000, 8010]}}},
        {"accept": None}]]


@pytest.mark.parametrize("port_end", [7999, 65536, "8010", True], ids=["below-port", "over-65535", "text", "bool"])
def test_both_validators_refuse_a_bad_range_end(port_end):
    from lhpc.core import firewall_helper as fh
    ok = _candidate(extra_allow=[_range_entry(8000, 8010)])
    assert fw.validate_candidate(ok) == [] and fh.validate_candidate(ok) == []       # anchor
    bad = _candidate(extra_allow=[_range_entry(8000, port_end)])
    assert fw.validate_candidate(bad) and fh.validate_candidate(bad)


def test_a_range_over_a_deny_default_port_is_refused():
    from lhpc.core import firewall_helper as fh
    wide = _candidate(extra_allow=[_range_entry(4400, 4410, cidr="0.0.0.0/0")])
    assert any("deny" in e and "checkbox" in e for e in fw.validate_candidate(wide))
    assert fh.validate_candidate(wide)
    beside = _candidate(extra_allow=[_range_entry(4404, 4410, cidr="0.0.0.0/0")])
    assert fw.validate_candidate(beside) == [] and fh.validate_candidate(beside) == []   # anchor: next to it


def test_ssh_is_open_only_while_its_row_is_on(tmp_path):
    # The helper adds no SSH rule of its own: port 22 is open only through its open-port entries.
    from lhpc.core import firewall_helper as fh
    waev = [_range_entry(8792, 8792)]
    ssh = [_range_entry(22, 22, cidr="0.0.0.0/0"), _range_entry(22, 22, cidr="::/0", family="ipv6")]
    rc, text, _m = _apply(tmp_path / "off", _candidate(extra_allow=waev))
    assert rc == fh.EXIT_OK and "\t\tip saddr 192.168.1.0/24 tcp dport 8792 accept" in text.splitlines()
    assert "dport 22 " not in text
    rc, text, _m = _apply(tmp_path / "on", _candidate(extra_allow=waev + ssh))
    assert rc == fh.EXIT_OK
    assert [ln.strip() for ln in text.splitlines() if "dport 22 " in ln] == [
        "meta nfproto ipv4 tcp dport 22 accept", "meta nfproto ipv6 tcp dport 22 accept"]


def test_closing_ssh_unconfirmed_saves_and_renders_nothing(tmp_path):
    svc = _svc(tmp_path)
    assert svc.firewall_configure(mode="secure-default", open_ports=[_SSH_ROW, _WAEV_ROW]).ok
    script = tmp_path / "config" / "files" / "firewall" / "firewall-apply.sh"
    before = script.read_bytes()
    r = svc.firewall_configure(open_ports=[dict(_SSH_ROW, on=False), _WAEV_ROW])
    assert not r.ok and "this limits SSH" in r.summary and "port 22: nobody" in r.summary
    assert script.read_bytes() == before
    assert _saved_open_ports(tmp_path) == [_SSH_ROW, _WAEV_ROW]
    r = svc.firewall_configure(open_ports=[])
    assert not r.ok and "local access" in r.summary
    assert svc.firewall_configure(open_ports=[], confirm_close_ssh=True).ok
    assert _saved_open_ports(tmp_path) == [] and script.read_bytes() != before
    assert svc.firewall_configure(open_ports=[_WAEV_ROW]).ok     # SSH already off: no confirm again


def test_switching_off_one_of_two_ssh_rows_needs_the_confirm_for_its_port(tmp_path):
    svc = _svc(tmp_path)
    ssh2222 = dict(_SSH_ROW, name="SSH 2222", port="2222")
    assert svc.firewall_configure(mode="secure-default", open_ports=[_SSH_ROW, ssh2222]).ok
    r = svc.firewall_configure(open_ports=[dict(_SSH_ROW, on=False), ssh2222])
    assert not r.ok and "port 22: nobody" in r.summary and "2222" not in r.summary
    assert _saved_open_ports(tmp_path) == [_SSH_ROW, ssh2222]


def test_compatibility_mode_closes_ssh_without_a_confirm(tmp_path):
    svc = _svc(tmp_path)
    _seed_open_ports(tmp_path, [_SSH_ROW, _WAEV_ROW])
    assert svc.firewall_configure(open_ports=[_WAEV_ROW]).ok
    assert _saved_open_ports(tmp_path) == [_WAEV_ROW]


def test_the_post_update_reconcile_writes_the_first_rows_once(tmp_path, monkeypatch):
    import os as _os
    (tmp_path / "config").mkdir(exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text('[firewall]\nmode = "secure-default"\nssh_ports = "2222"\n')
    svc = _svc(tmp_path)
    _os.makedirs(svc._paths.under("state"), exist_ok=True)
    monkeypatch.setattr(svc, "firewall_render", lambda: ActionResult(True, "ok"))
    monkeypatch.setattr(svc, "firewall_update_after_advance", lambda: [])
    ssh_2222 = dict(_SSH_ROW, name="SSH 2222", port="2222")
    svc._fw_mark_post_update()
    svc.firewall_post_update_reconcile()
    assert _saved_open_ports(tmp_path) == [_SSH_ROW, ssh_2222]
    assert svc.firewall_configure(open_ports=[_SSH_ROW, dict(ssh_2222, on=False)], confirm_close_ssh=True).ok
    svc._fw_mark_post_update()
    svc.firewall_post_update_reconcile()
    assert _saved_open_ports(tmp_path) == [_SSH_ROW, dict(ssh_2222, on=False)]


def test_a_port_range_covers_the_listeners_inside_it_only():
    protector = _range_entry(8000, 8010, cidr="0.0.0.0/0")
    inside = {"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": 8005}
    assert fw.scope_covers(protector, inside)
    assert not fw.scope_covers(protector, dict(inside, port=8011))
    assert not fw.scope_covers(protector, dict(inside, port=7999))


def _active_line(tmp_path, monkeypatch, rows):
    """The status line of an applied, verified secure-default firewall with `rows` saved."""
    import time as _t
    tmp_path.mkdir()
    svc = _svc(tmp_path)
    _seed_open_ports(tmp_path, rows, mode="secure-default")
    rp = tmp_path / "check.json"
    monkeypatch.setattr(svc, "_fw_read_receipt", lambda path=None: _read_plain(rp))
    monkeypatch.setattr(svc, "_fw_integration_present", lambda: True)
    monkeypatch.setattr(svc, "_fw_units_enabled", lambda: True)
    monkeypatch.setattr(svc, "_fw_boot_id", lambda: "boot-x")
    _write_receipt(str(rp), intent_hash=fw.intent_hash(svc.firewall_candidate()),
                   boottime=_t.clock_gettime(_t.CLOCK_BOOTTIME),  # wallclock: the receipt is of this boot
                   boot_id="boot-x")
    st = svc.firewall_status()
    return st["level"], st["line"]


def test_the_status_line_names_the_open_ports(tmp_path, monkeypatch):
    outpost = {"name": "Outpost", "port": "8010", "proto": "tcp", "from": "anywhere", "on": True}
    level, line = _active_line(tmp_path / "a", monkeypatch, [_SSH_ROW, _WAEV_ROW])
    assert level == "ok" and " · open: Waev 8792 (home network) · " in line and "SSH" not in line
    level, line = _active_line(tmp_path / "b", monkeypatch, [dict(_SSH_ROW, on=False), _WAEV_ROW, outpost])
    assert level == "warn"
    assert " · open: Waev 8792 (home network), Outpost 8010 (anywhere) · SSH off · " in line
    level, line = _active_line(tmp_path / "c", monkeypatch, [_SSH_ROW, dict(outpost, **{"from": "0.0.0.0/0"})])
    assert level == "warn" and "Outpost 8010 (0.0.0.0/0)" in line                 # the same, typed as a CIDR


@pytest.mark.parametrize("values,rows", [
    ({"kiss_bind": "192.168.1.0/24"}, [("*", 8001, False)]),
    ({"kiss_bind": "0.0.0.0/0"}, [("*", 8001, False)]),
    ({}, []),                                                                           # controls from here on
    ({"kiss_bind": "192.168.1.0/24", "kiss_host": "127.0.0.1"}, []),
    ({"kiss_host": "0.0.0.0"}, [("*", 8001, False)]),
])
def test_the_firewall_page_lists_kiss_when_its_allow_list_is_open(tmp_path, values, rows):
    svc = _svc(tmp_path)
    _save_inst(svc, "kiss", values, svc._config_band("kiss", ""))
    eps = svc.firewall_candidate()["endpoints"]
    assert any(e["port"] == 4403 for e in eps)                            # the list is built: Meshtastic's row is there
    assert [(e["addr"], e["port"], e["selected"]) for e in eps if e["id"].startswith("loraham-kiss-tnc")] == rows
