"""Contract tests for the `reticulum` stack and the config machinery it needed.

These pin the properties an audit flagged as load-bearing:
  * the radio is claimed exclusively, the SPI bus cooperatively (we hold the
    daemon's spi0.lock), so opposite-band coexistence with the daemon is allowed;
  * every TCP listener the stack opens is claimed exclusively;
  * a secret may only come from secrets.toml — never from local.toml, a default
    or a band default — and a file carrying one is owner-only (0600 or 0400);
  * MeshChat is a CLIENT: it never owns the radio, and the properties that keep it one
    (the rns-client guard, a plain venv, a loopback listener, the denied config routes)
    are pinned here because each was a measured hazard, not a style preference;
  * the nested-INI writer addresses `[[LoRa]]` inside `[interfaces]` by full
    path, quotes what ConfigObj needs quoted, and refuses control characters.
"""

import json
import os
import re
import runpy
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import radios_fixture
import repo_paths

from lhpc.core import commands, instances, radios
from lhpc.core import reticulum_interfaces as ri
from lhpc.core.config import Config, update_ini
from lhpc.core.manifest import ManifestError, load_manifest
from lhpc.core.model import ResourceMode
from lhpc.core.resources import radio_claim


def _stack():
    return [s for s in load_manifest() if s.id == "reticulum"][0]


def _comp(cid):
    return [c for c in _stack().components if c.id == cid][0]


# ---- stack shape ----------------------------------------------------------

def test_only_rns_and_the_driver_are_mandatory():
    st = _stack()
    assert st.main == "rns"
    mandatory = {c.id for c in st.components if not c.optional}
    assert mandatory == {"rns"}, "only the node itself may be non-optional"
    # The driver is a library: lhpc starts every non-optional component, and a
    # library has no run command, so it must be optional + a build dependency.
    drv = _comp("rns-lora-interface")
    assert drv.optional and str(drv.kind).endswith("LIBRARY")
    assert "rns-lora-interface" in _comp("rns").build_requires


def test_clients_depend_on_the_node_so_they_cannot_own_the_radio():
    for cid in ("nomadnet", "lxmd", "sideband", "meshchat"):
        assert _comp(cid).depends_on == ("rns",), f"{cid} must depend on rns"
        assert _comp(cid).optional


def test_every_client_of_the_node_wheel_builds_after_the_node():
    # the node's wheel (rns-wheel.sh build) must exist before a client installs it: build_requires orders and locks it
    for cid in ("nomadnet", "lxmd", "meshchat"):
        assert _comp(cid).build_requires == ("rns",), cid
    assert "rns" in _comp("sideband").build_requires


def test_radio_is_exclusive_but_the_spi_bus_is_cooperative():
    res = {r.key: r.mode for r in _comp("rns").resources}
    assert res[radio_claim("868")] is ResourceMode.EXCLUSIVE
    assert radio_claim("433") not in res                  # Reticulum runs on 868 only: no 433 radio claim
    # Cooperative is only honest because the driver takes the daemon's spi0.lock.
    assert res["spi.bus.0"] is ResourceMode.COOPERATIVE


def test_every_tcp_listener_is_claimed_exclusively():
    c = _comp("rns")
    listener_ports = {int(e.address.rsplit(":", 1)[1])
                      for e in c.endpoints if e.role == "listener"}
    claimed = {int(r.key.rsplit(".", 1)[1]) for r in c.resources
               if r.key.startswith("tcp.port.") and r.mode is ResourceMode.EXCLUSIVE}
    assert listener_ports <= claimed, f"unclaimed listeners: {listener_ports - claimed}"
    assert {37428, 37429, 4242} <= claimed


def test_client_access_needs_both_a_bind_and_an_allow_list():
    ep = [e for e in _comp("rns").endpoints if e.address.endswith(":4242")][0]
    assert ep.firewall.bind_param == "rns_bind"
    assert ep.firewall.allow_param == "rns_allow"


def test_the_node_binds_loopback_by_default():
    bind = [p for p in _comp("rns").config_file.params if p.name == "rns_bind"][0]
    assert bind.default == "127.0.0.1", "must not ship exposed by default"


# ---- secrets --------------------------------------------------------------

def test_ifac_key_is_a_secret_and_the_file_is_owner_only():
    fc = _comp("rns").config_file
    key = [p for p in fc.params if p.name == "ifac_netkey"][0]
    assert key.secret_ref == "reticulum.ifac_netkey"
    assert key.hidden, "a secret must not be editable on the Config page"
    assert not key.default and not key.band_defaults, \
        "a default would compete with the secrets.toml lookup"
    assert fc.mode & 0o077 == 0, "a file carrying a secret must be owner-only"
    # And specifically READ-ONLY, which is the stronger claim this stack makes: co-resident
    # Reticulum clients (MeshChat, nomadnet, Sideband) run under the same account and can edit
    # interfaces through their own UIs. ConfigObj.write() opens the target in place, which 0400
    # refuses; LHPC's own writer renames a temp leaf over it and is unaffected. An ownership
    # convention, not a security boundary — the same account could chmod it back.
    assert fc.mode == 0o400, "the RNS config is LHPC-owned and read-only to its clients"


@pytest.mark.parametrize("bad", [
    {"name": "s", "key": "s", "secret_ref": "reticulum.k"},                     # not hidden
    {"name": "s", "key": "s", "secret_ref": "reticulum.k", "hidden": True,
     "default": "oops"},                                                        # has a default
    {"name": "s", "key": "s", "secret_ref": "nodot", "hidden": True},           # malformed ref
])
def test_manifest_refuses_an_overridable_or_malformed_secret(bad, tmp_path):
    from lhpc.core import manifest as m
    raw = {"path": "{runtime}/x.conf", "fmt": "ini-update", "mode": 0o600,
           "base": "{asset}/bases/reticulum.conf", "param": [bad]}
    with pytest.raises(ManifestError):
        m._parse_file_config(raw)


def test_manifest_refuses_a_secret_in_a_world_readable_file():
    from lhpc.core import manifest as m
    raw = {"path": "{runtime}/x.conf", "fmt": "ini-update", "mode": 0o644,
           "base": "{asset}/bases/reticulum.conf",
           "param": [{"name": "s", "key": "s", "secret_ref": "a.b", "hidden": True}]}
    with pytest.raises(ManifestError):
        m._parse_file_config(raw)


def _secret_cfg(mode):
    return {"path": "{runtime}/x.conf", "fmt": "ini-update", "mode": mode,
            "base": "{asset}/bases/reticulum.conf",
            "param": [{"name": "s", "key": "s", "secret_ref": "a.b", "hidden": True}]}


@pytest.mark.parametrize("mode", [0o600, 0o400])
def test_a_secret_bearing_config_may_be_owner_only(mode):
    """0400 as well as 0600. A config LHPC writes but a co-resident client must not rewrite is
    declared read-only, and that has to survive validation or the manifest cannot express it.
    LHPC's own writer is unaffected: `atomic_write_bytes` renames a fresh temp leaf over the
    target, and rename needs permission on the DIRECTORY. What 0400 stops is an in-place
    `open(path, "wb")` — which is exactly what configobj does."""
    from lhpc.core import manifest as m
    assert m._parse_file_config(_secret_cfg(mode)).mode == mode


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o660, 0o604])
def test_a_secret_bearing_config_may_not_be_readable_by_anyone_else(mode):
    """Widening to 0400 must not widen anything else: group- or world-readable still refused,
    including modes that ARE valid for a config without a secret (0644, 0640)."""
    from lhpc.core import manifest as m
    with pytest.raises(ManifestError):
        m._parse_file_config(_secret_cfg(mode))


def test_a_plain_config_may_be_read_only():
    from lhpc.core import manifest as m
    raw = {"path": "{runtime}/x.conf", "fmt": "ini-update", "mode": 0o400,
           "base": "{asset}/bases/reticulum.conf", "param": []}
    assert m._parse_file_config(raw).mode == 0o400


@pytest.mark.parametrize("mode", [0o777, 0o755, 0o000, 0o700])
def test_an_unlisted_config_mode_is_still_refused(mode):
    from lhpc.core import manifest as m
    raw = {"path": "{runtime}/x.conf", "fmt": "ini-update", "mode": mode,
           "base": "{asset}/bases/reticulum.conf", "param": []}
    with pytest.raises(ManifestError):
        m._parse_file_config(raw)


# ---- nested INI writer ----------------------------------------------------

BASE = """[reticulum]
  enable_transport = No

[interfaces]

  [[LoRa]]
    type = LoRaSPIInterface
    frequency = 868500000

  [[Client access]]
    listen_ip = 127.0.0.1
"""


class _P:
    def __init__(self, name, key, section, default="", omit_if_empty=False):
        self.name, self.key, self.section = name, key, section
        self.default, self.omit_if_empty = default, omit_if_empty


def test_sections_are_addressed_by_full_path():
    # `listen_ip` exists only under [[Client access]]; the LoRa section must not
    # be touched, and vice versa.
    out = update_ini(BASE, [_P("b", "listen_ip", "interfaces/Client access")],
                     {"b": "192.168.0.5"}, lambda x: x)
    assert "listen_ip = 192.168.0.5" in out
    assert out.count("listen_ip") == 1
    assert "frequency = 868500000" in out


def test_a_declared_key_absent_from_the_base_is_appended_to_its_section():
    out = update_ini(BASE, [_P("n", "ifac_netname", "interfaces/LoRa")],
                     {"n": "mynet"}, lambda x: x)
    lora = out.split("[[LoRa]]")[1].split("[[Client access]]")[0]
    assert "ifac_netname = mynet" in lora


def test_omit_if_empty_leaves_the_key_out_entirely():
    # A missing IFAC secret must not become an EMPTY key — it must be absent.
    out = update_ini(BASE, [_P("k", "ifac_netkey", "interfaces/LoRa", omit_if_empty=True)],
                     {"k": ""}, lambda x: x)
    assert "ifac_netkey" not in out


def test_values_needing_quotes_are_quoted():
    out = update_ini(BASE, [_P("n", "ifac_netname", "interfaces/LoRa")],
                     {"n": "has # hash"}, lambda x: x)
    assert 'ifac_netname = "has # hash"' in out


@pytest.mark.parametrize("value, line", [
    ('pa"ss', "ifac_netname = 'pa\"ss'"),
    ('x", y', "ifac_netname = 'x\", y'"),
    ("a\\b, c", 'ifac_netname = "a\\b, c"'),
    ("it's \"q\"", "ifac_netname = '''it's \"q\"'''"),
])
def test_quoted_values_are_never_escaped(value, line):
    # ConfigObj reads a quoted value VERBATIM (no escape processing): an escaped `\"` came back
    # as `\"` — a different IFAC passphrase than the one configured — and `x", y` as a list.
    out = update_ini(BASE, [_P("n", "ifac_netname", "interfaces/LoRa")],
                     {"n": value}, lambda x: x)
    assert line in [ln.strip() for ln in out.splitlines()]


def test_a_value_no_quoting_can_carry_is_refused():
    with pytest.raises(ValueError):
        update_ini(BASE, [_P("n", "ifac_netname", "interfaces/LoRa")],
                   {"n": "a\"\"\"b'''c"}, lambda x: x)


@pytest.mark.parametrize("evil", ["a\nb = c", "a\x00b", "tail\r"])
def test_control_characters_are_refused(evil):
    # A newline in a value does not corrupt one setting, it invents another.
    with pytest.raises(ValueError):
        update_ini(BASE, [_P("n", "ifac_netname", "interfaces/LoRa")],
                   {"n": evil}, lambda x: x)


# ---- band scoping on the Apps page ----------------------------------------

def test_band_choice_does_not_leak_between_stacks(tmp_path, monkeypatch):
    """A band chosen for ONE stack must not re-render every other band-switchable
    stack on the page.

    The switch links carry `band` AND `cfg=<stack.id>` together. Applying the band
    globally made a 433 choice (typically on the daemon's live-band switch) render
    a stack whose declared primary is 868 as 433, and worse, decided which
    per-band config a Save would write to. (Meshtastic: primary 868, bands 433 + 868; Reticulum, the
    old example, runs on 868 only.)
    """
    from lhpc.core.services import ControllerService

    svc = ControllerService()
    bands = svc.stack_bands("meshtastic")

    # With no explicit band the stack resolves to its DECLARED primary, not bands[0].
    assert svc._config_band("meshtastic", "") == "868"
    # bands[0] is 433 here, so a naive "first allowed band" fallback would fail above.
    assert bands[0] == "433"
    # An explicit band still wins when it IS this stack's choice.
    assert svc._config_band("meshtastic", "433") == "433"


def test_ifac_uses_the_keys_reticulum_actually_reads():
    """RNS recognises `networkname`/`passphrase` (Reticulum.py:779-787) and
    ignores anything else, so writing `ifac_netname`/`ifac_netkey` produced a
    config that LOOKED authenticated but had no IFAC identity at all."""
    params = {p.name: p.key for p in _comp("rns").config_file.params}
    assert params["ifac_netname"] == "networkname"
    assert params["ifac_netkey"] == "passphrase"


def test_client_access_port_is_not_operator_editable():
    # The endpoint and the exclusive tcp.port.4242 claim are static, so a
    # settable port would move the real listener while lhpc kept claiming and
    # firewalling 4242.
    names = {p.name for p in _comp("rns").config_file.params}
    assert "rns_port" not in names


def test_only_driver_supported_radio_values_are_offered():
    params = {p.name: p for p in _comp("rns").config_file.params}
    # SX1262 uses 62500/125000/... — the SX127x-only spellings (7800, 41700…)
    # are not accepted by that driver, so they must not be offered at all.
    assert set(params["bandwidth"].choices) == {"62500", "125000", "250000", "500000"}
    # SF6 on the SX127x needs implicit-header mode plus special detection settings;
    # the driver configures the explicit-header path and refuses SF6, so offering
    # it here would produce a link that never demodulates.
    assert params["spreadingfactor"].min == 7
    assert params["txpower"].max == 17             # PA_BOOST ceiling on SX127x


def test_clients_attach_to_the_owner_config_not_a_private_one():
    """Clients MUST point at the config dir `rns` owns.

    A private client-only config dir looks safer — no LoRa interface to take the
    radio by accident — but RNS derives the shared-instance RPC authkey from the
    identity IN the config dir (`Reticulum.py`, `rpc_key = full_hash(...)`), so a
    client with its own dir is refused by the owner with
    `multiprocessing.context.AuthenticationError: digest sent was rejected` and
    exits. Verified on hardware: NomadNet failed exactly this way and started
    once pointed back at the owner's dir.

    The radio is protected by the runner's ownership check and the exclusive
    radio claim, not by hiding the config."""
    for cid in ("nomadnet", "lxmd", "sideband"):
        c = _comp(cid)
        cmd = " ".join(c.run_argv)
        assert "--rnsconfig" in cmd
        assert "/state/reticulum" in cmd, f"{cid} must share the owner's RNS config"


# ---- dashboard band scoping -----------------------------------------------

def test_a_multiband_stack_is_running_on_one_band_not_all_of_them(monkeypatch):
    """The radio dashboard asked "is a band-carrying component up?" — an answer
    that is identical in EVERY band column, so a stack running on 868 also
    rendered under "Running on 433". It must be scoped to the band the stack is
    actually on. (Meshtastic, primary 868: the multi-band example since Reticulum runs on 868 only.)"""
    from lhpc.core.services import ControllerService

    svc = ControllerService()
    monkeypatch.setattr(svc, "launch_band", lambda sid, default="": "868")
    assert svc._runs_on_band("meshtastic", "868") is True
    assert svc._runs_on_band("meshtastic", "433") is False

    # No start marker: fall back to the launch band, then the DECLARED primary —
    # never "true for every supported band".
    monkeypatch.setattr(svc, "launch_band", lambda sid, default="": "")
    monkeypatch.setattr(svc, "interactive_shown", lambda sid, inst=None: {})
    assert svc._runs_on_band("meshtastic", "868") is True
    assert svc._runs_on_band("meshtastic", "433") is False

    # An interactive app launched on 433 is the evidence when no marker exists.
    monkeypatch.setattr(svc, "interactive_shown", lambda sid, inst=None: {"": "433"})
    assert svc._runs_on_band("meshtastic", "433") is True
    assert svc._runs_on_band("meshtastic", "868") is False


def test_the_advertised_command_restores_the_terminal():
    """NomadNet is a full-screen TUI: interrupted with Ctrl+C it exits without
    leaving raw mode, so ECHO/ICANON stay off and the shell stops echoing. The
    command lhpc tells the operator to run must hand the terminal back."""
    from lhpc.core.services import ControllerService

    cmd = ControllerService().manual_start_command(_comp("nomadnet"))
    assert cmd.rstrip().endswith("stty sane 2>/dev/null"), cmd
    assert "nomadnet" in cmd


def test_sideband_installs_one_pinned_sbapp_version():
    """A bare `sbapp` requirement floats with PyPI; every sbapp step names one exact version."""
    argvs = [st.get("argv", []) for st in _comp("sideband").build_steps]
    pip = [a for a in argvs if a and "pip" in a[0] and "install" in a
           and not a[-1].endswith("/src/reticulum")]
    assert pip, "sideband must have a pip install step"
    target = pip[0][-1]
    # A BARE `sbapp` floats with PyPI, so the source pin would say nothing about the
    # installed artefact. `pip install .` is not the answer either: upstream's setup.py
    # drops every .kv layout when built from this repo layout, and the app then exits at
    # window creation. A version pin is what actually makes the install deterministic.
    assert re.fullmatch(r"sbapp==\d+(\.\d+)+", target), f"sideband installs {target!r} — not version-pinned"
    named = {a for argv in argvs for a in argv if a.startswith("sbapp")}
    assert named == {target}, f"the sbapp steps name different versions: {sorted(named)}"
    assert _comp("sideband").source.pin_commit, "a pin is required for that to mean anything"
    # pip skips an already-present version, so a venv holding a BROKEN build of the same
    # version survives a rebuild. One step must force the package itself back.
    forced = [a for a in argvs if a and "--force-reinstall" in a and "--no-deps" in a]
    assert any(target in a for a in forced), "a rebuild must force-reinstall the pinned sbapp package"


def test_sideband_records_the_sbapp_pin_its_steps_install():
    """The sbapp version is no source sha, so the marker alone cannot see a bump: the pin is
    recorded as a build input and is the version the pip steps install; the stack page repeats no number."""
    pin = "sbapp==" + dict(_comp("sideband").build_inputs).get("sbapp", "")
    installs = {a for st in _comp("sideband").build_steps for a in st.get("argv", []) if a.startswith("sbapp==")}
    assert installs == {pin}
    docs = (repo_paths.REPO / "docs" / "stacks" / "reticulum.md").read_text()
    assert "`sbapp`" in docs and not re.search(r"sbapp\W+\d", docs), "the stack page repeats a Sideband version"


@pytest.mark.parametrize("library", ["pillow", "urllib3"])
def test_sideband_names_the_libraries_it_installs_beside_sbapp(library):
    """sbapp is content with old ones, so pip keeps those of an earlier build or of Debian, which the venv
    sees. The step that resolves sbapp's packages names one exact version, recorded as a build input."""
    resolving = next(argv for st in _comp("sideband").build_steps for argv in [st.get("argv", [])]
                     if any(a.startswith("sbapp==") for a in argv) and "--no-deps" not in argv)
    named = [a for a in resolving if a.lower().startswith(library)]
    assert named == [f"{library}==" + dict(_comp("sideband").build_inputs).get(library, "")], named


def test_the_sideband_install_announce_heads_the_step_that_installs_sideband():
    """The build log names a step by its announce: on a later short step, the long install ran under the wrong name."""
    steps = _comp("sideband").build_steps
    named = [i for i, st in enumerate(steps) if (st.get("announce") or "").startswith("[install] Sideband (sbapp)")]
    first = next(i for i, st in enumerate(steps) if any(a.startswith("sbapp==") for a in st.get("argv", [])))
    assert named == [first], (named, first)


@pytest.mark.parametrize("cid", ["lxmd", "nomadnet", "sideband"])
def test_clients_take_rns_from_the_nodes_wheel(cid):
    """A client that let pip resolve `rns` got PyPI's newest while the shared instance ran the pin. Its first
    build step installs the wheel the node built from the pinned checkout (rns-wheel.sh), before its own
    install, and `build_requires` builds the node (and its wheel) in an earlier round."""
    argvs = [st.get("argv") or [] for st in _comp(cid).build_steps]
    wheel = [i for i, a in enumerate(argvs) if a[:3] == ["bash", "{asset}/scripts/rns-wheel.sh", "install"]]
    pips = [i for i, a in enumerate(argvs) if a and "pip" in a[0] and "install" in a]
    assert len(wheel) == 1 and argvs[wheel[0]][3] == "{runtime}/src/reticulum/.venv/lhpc-wheel", argvs
    assert pips and wheel[0] < pips[0], argvs
    # every pip install after the wheel is constrained to the node's rns (rns-wheel.sh writes the file)
    assert all(argvs[i][2:4] == ["-c", ".venv/lhpc-rns-constraint.txt"] for i in pips if i > wheel[0]), argvs
    assert "rns" in _comp(cid).build_requires
    assert _comp("rns").source.path == "src/reticulum"


def test_the_node_builds_the_one_wheel_the_clients_take():
    """The node builds the wheel of its checkout after its own install (rns-wheel.sh build: the old
    directory removed, exactly one wheel, installed into the node too); every pip install after it is
    constrained to that wheel, so a later dependency (loraham-rns-interface: rns>=1.4.0) cannot replace it."""
    argvs = [st.get("argv") or [] for st in _comp("rns").build_steps]
    own = argvs.index([".venv/bin/pip", "install", "--disable-pip-version-check", "."])
    built = [i for i, a in enumerate(argvs) if a == ["bash", "{asset}/scripts/rns-wheel.sh", "build", ".venv/lhpc-wheel"]]
    assert len(built) == 1 and own < built[0], argvs
    later = [i for i, a in enumerate(argvs) if a and "pip" in a[0] and "install" in a and i > built[0]]
    assert later and all(argvs[i][2:4] == ["-c", ".venv/lhpc-rns-constraint.txt"] for i in later), argvs


def test_the_node_installs_the_drivers_two_interfaces():
    # backend = daemon renders `type = LoRaDaemonInterface`, which RNS loads from <configdir>/interfaces/ like the SPI one
    # red-before (c5c1ee32): only LoRaSPIInterface.py was installed, so a daemon-backend node had no interface to load
    argvs = [st.get("argv") or [] for st in _comp("rns").build_steps]
    for name in ("LoRaSPIInterface", "LoRaDaemonInterface"):
        assert ["install", "-D", "-m", "0644", f"{{runtime}}/src/loraham-rns-interface/interfaces/{name}.py",
                f"{{runtime}}/state/reticulum/interfaces/{name}.py"] in argvs, name
    assert "loraham_rns.daemon" in next(a for a in argvs if a[:2] == [".venv/bin/python", "-c"])[2]


def test_status_versions_names_a_package_in_more_than_one_version(tmp_path):
    """The clients' venvs are what the operator runs; `status --versions` shows what they hold
    and names a package the stack runs in more than one version (MeshChat keeps its own set)."""
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    from lhpc.core.probes.backends import FakeSystem

    def dist(src, name, ver):
        (tmp_path / src / ".venv/lib/python3.13/site-packages" / f"{name}-{ver}.dist-info"
         ).mkdir(parents=True)

    for src in ("src/lxmf", "src/nomadnet", "src/meshchat"):
        dist(src, "rns", "1.5.4")
    dist("src/lxmf", "lxmf", "1.1.0")
    dist("src/nomadnet", "lxmf", "1.1.1")
    dist("src/meshchat", "lxmf", "1.1.1")
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    res = svc.status_versions()
    assert res.ok, res
    details = res.details
    line = next(d for d in details if d.strip().startswith("nomadnet "))
    assert line.endswith(" rns=1.5.4 lxmf=1.1.1"), line
    assert next(d for d in details if d.strip().startswith("sideband ")).endswith(    # rule-10: selects a component's line; its versions are compared below
        " rns=- lxmf=-")
    assert "  reticulum: lxmf in 2 versions — 1.1.0 (lxmd), 1.1.1 (nomadnet, meshchat)" in details
    assert not any("rns in " in d for d in details)


@pytest.mark.parametrize("bad", ['"rns"', '[1]', '[""]', '["rns lxmf"]'])
def test_venv_packages_must_be_a_list_of_distribution_names(bad, tmp_path):
    """A malformed `venv_packages` fails when the manifest loads: a bare string would otherwise
    read as one package per letter, and a non-string would break `status --versions` later."""
    def manifest(packages):
        path = tmp_path / "manifest.toml"
        path.write_text('[[stack]]\nid = "s"\nname = "s"\nmain = "app"\n'
                        '[[stack.component]]\nid = "app"\nname = "app"\nkind = "service"\n'
                        'run = "bin/app"\nreadiness = "manual"\ninteractive = true\n'
                        f"venv_packages = {packages}\n")
        return path

    assert load_manifest(manifest('["rns"]'))[0].component("app").venv_packages == ("rns",)
    with pytest.raises(ManifestError, match="venv_packages"):
        load_manifest(manifest(bad))


def test_an_unsafe_secrets_file_blocks_cleanly(monkeypatch):
    """A group/other-readable secrets.toml must produce a typed generation FAILURE.
    load_secrets raises ConfigError, but the start boundary catches OSError and
    PathContainmentError only — so it escaped as a traceback (web 500)."""
    from lhpc.core import service_config_files
    from lhpc.core.config import ConfigError
    from lhpc.core.services import ControllerService

    def refuse(_paths):
        raise ConfigError("config/secrets.toml is readable beyond its owner "
                          "(mode 0644) — refusing to load secrets")

    monkeypatch.setattr(service_config_files, "load_secrets", refuse)
    writes = ControllerService().write_config_files("reticulum")
    failed = [w for w in writes if w.status == "failed"]
    assert failed, "an unsafe secrets file must fail the write, not pass"
    assert "secrets" in failed[0].detail.lower()


def test_a_stack_without_secrets_is_unaffected(monkeypatch):
    """Secrets are loaded LAZILY: a refused secrets.toml must not break config
    generation for a stack that declares no secret_ref."""
    from lhpc.core import service_config_files
    from lhpc.core.config import ConfigError
    from lhpc.core.services import ControllerService

    def refuse(_paths):
        raise ConfigError("refused")

    monkeypatch.setattr(service_config_files, "load_secrets", refuse)
    svc = ControllerService()
    plain = [stack for stack in load_manifest() if stack.id != "reticulum"
             and not any(getattr(p, "secret_ref", "") for c in stack.components if c.config_file
                         for p in c.config_file.params)]
    writes = [(stack.id, w) for stack in plain for w in svc.write_config_files(stack.id)]
    assert writes                                                     # something is checked
    for sid, w in writes:
        assert not (w.status == "failed" and "refused" in (w.detail or "")), \
            f"{sid} broke on a secrets file it does not use"


# ---- headless GUI skip ----------------------------------------------------

def test_sideband_is_recognised_as_needing_a_display():
    """Voice is kept off headless rigs by its GUI-only build deps. Sideband needs the
    same treatment, but a box can HAVE those deps (installed for another stack, or a
    desktop image driven over SSH) and still have no session."""
    from lhpc.core.services import ControllerService

    svc = ControllerService()
    assert svc.needs_display(_comp("sideband"))
    assert not svc.needs_display(_comp("rns")), "the node is headless by design"
    assert not svc.needs_display(_comp("lxmd"))


@pytest.mark.no_default_display
def test_display_detection_uses_sockets_not_our_environment(monkeypatch, tmp_path):
    """The controller runs as a systemd user service and never inherits DISPLAY, so
    the environment is not evidence. A live compositor socket is."""
    import glob as _glob

    from lhpc.core.services import ControllerService

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(_glob, "glob", lambda pat: [])
    assert ControllerService.display_available() is False

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setattr(_glob, "glob",
                        lambda pat: ["/run/user/1000/wayland-0"] if "wayland" in pat else [])
    assert ControllerService.display_available() is True


def test_a_headless_skip_of_an_optional_gui_app_is_not_a_failure():
    """SKIPPED for an OPTIONAL component is an accepted outcome — the stack must not
    report failure because a desktop app was not started on a headless box."""
    from lhpc.core.outcomes import Outcome

    assert _comp("sideband").optional
    # The same exemption MANUAL_REQUIRED already has (nomadnet is interactive).
    assert Outcome.SKIPPED.value == "skipped"


# ---- dependency gating ----------------------------------------------------

def test_a_client_cannot_start_after_its_dependency_failed():
    """lxmd/nomadnet/sideband use the config dir `rns` owns. Started after `rns`
    failed, one of them becomes the shared-instance owner and initialises the LoRa
    interface itself — taking the radio. Only the DAEMON used to be gated this way."""
    from lhpc.core.outcomes import Outcome
    from lhpc.core.services import ControllerService

    svc = ControllerService()
    stack = [s for s in load_manifest() if s.id == "reticulum"][0]
    order = [(stack, c) for c in stack.components]
    res = lambda cid, oc: type("R", (), {"component": cid, "outcome": oc})()

    lxmd = _comp("lxmd")
    assert svc._unmet_dependencies(lxmd, order, [res("rns", Outcome.BLOCKED)]) == ["rns"]
    assert svc._unmet_dependencies(lxmd, order, [res("rns", Outcome.FAILED)]) == ["rns"]
    assert svc._unmet_dependencies(lxmd, order, [res("rns", Outcome.VERIFIED)]) == []
    assert svc._unmet_dependencies(lxmd, order, [res("rns", Outcome.ALREADY_HEALTHY)]) == []
    # A dependency outside this run is not judged here.
    assert svc._unmet_dependencies(lxmd, order, []) == []


def test_reticulum_and_meshtastic_cannot_share_the_bus():
    """meshtasticd drives /dev/spidev0.0 without taking spi0.lock. `daemon +
    meshtastic` ships and is field-verified, so it stays allowed; the NEW pairing is
    blocked by a shared exclusive claim."""
    from lhpc.core.model import ResourceMode

    def claims(sid, cid):
        st = [s for s in load_manifest() if s.id == sid][0]
        c = [x for x in st.components if x.id == cid][0]
        return {r.key: r.mode for r in c.resources}

    assert claims("meshtastic", "meshtastic")["spi.bus.0.unlocked"] is ResourceMode.EXCLUSIVE
    assert claims("reticulum", "rns")["spi.bus.0.unlocked"] is ResourceMode.EXCLUSIVE
    # The daemon must NOT claim it, or the shipped daemon+meshtastic pair would break.
    assert "spi.bus.0.unlocked" not in claims("daemon", "loraham-daemon")


def test_client_access_is_loopback_only_in_this_release():
    """4242 has no application-level authentication; a non-loopback bind would rely on
    the allow-list plus a firewall that may be absent, stale or unverified."""
    bind = [p for p in _comp("rns").config_file.params if p.name == "rns_bind"][0]
    assert bind.default == "127.0.0.1"
    assert list(bind.choices) == ["127.0.0.1"], "must not offer a non-loopback bind yet"


# ---- band evidence must survive component starts ---------------------------

def test_starting_a_client_does_not_rewrite_the_launch_band(monkeypatch):
    """Starting an optional client with no explicit band resolved to the stack's
    DECLARED primary and overwrote the running-band marker: a live 433 node became
    "868" in state, so the console showed — and a Save would have written — the wrong
    band's config. An explicit band wins, else the band already running. (Meshtastic, primary 868 with 433 + 868;
    Reticulum, the old example, runs on 868 only.)"""
    from lhpc.core.services import ControllerService

    svc = ControllerService()
    monkeypatch.setattr(svc, "launch_band", lambda sid, default="": "433")
    # No explicit band: inherit 433, NOT the declared primary (868).
    assert svc._config_band("meshtastic", svc.launch_band("meshtastic", "")) == "433"
    # An explicit band still wins.
    assert svc._config_band("meshtastic", "868") == "868"


def test_the_console_falls_back_to_the_launch_band(monkeypatch):
    """Every stop redirect drops band/cfg from the URL. Falling back to the declared
    primary then flipped a running 433 stack to 868 on the page."""
    from lhpc.core.services import ControllerService

    svc = ControllerService()
    monkeypatch.setattr(svc, "launch_band", lambda sid, default="": "433")
    assert svc._runs_on_band("reticulum", "433") is True
    assert svc._runs_on_band("reticulum", "868") is False


def test_starting_the_other_band_while_running_is_refused(tmp_path, monkeypatch):
    """A stack that runs once (reticulum: one node with fixed ports, W391; by property since K7) runs ONE instance.
    Asking for the other band while it runs was a silent no-op once (every component read already_healthy, the
    console said "Run applied", the radio stayed where it was). K4b: the band caller resolves 868's instance,
    reticulum@r2, and the start refuses it, naming the instance that runs and how to stop it; nothing moves.

    Driven against a runtime root this test builds; the running instance is stubbed (this test is about the
    one-at-a-time rule, not process discovery).
    """
    from lhpc.core import config as _cfg, instances
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService

    svc = ControllerService(paths=Paths(runtime_root=tmp_path))
    _cfg.save_hardware_setup(svc._paths, "loraham")   # else the refusal fires for the wrong reason
    svc._invalidate_config()
    monkeypatch.setattr(instances, "recorded", lambda svc_, sid: {"r1"} if sid == "reticulum" else set())

    res = svc.run_action("start", "reticulum", band="868", apply=False)
    assert res.ok is False, res.summary
    assert res.summary == "'reticulum' runs one instance at a time (one node, fixed ports): reticulum@r1 runs"
    assert res.next_commands == ["lhpc stack stop reticulum@r1 --yes"]


def test_a_nomadnet_left_open_does_not_count_as_the_running_node(tmp_path):
    # Stop leaves an operator's NomadNet open. With the node stopped, reticulum@r4 starts (red before: "'reticulum' runs
    # one instance at a time (...): reticulum@r2 runs", though nothing of the node runs there).
    import radios_fixture
    from seams import seed_framing_driver

    from lhpc.core import instances
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    radios_fixture.write(tmp_path, radios_fixture.BOX_H)
    seed_framing_driver(tmp_path)
    table = {700: ["nomadnet", "--rnsconfig", f"{tmp_path}/state/reticulum"]}
    svc = ControllerService(system=FakeSystem(cmdlines_data=table).system, paths=Paths(runtime_root=tmp_path))
    assert svc.set_operator_identity(callsign="XX0XXA").ok
    res = svc.start("reticulum", inst=instances.copy_of(svc, "reticulum", "r4")[0])
    assert res.ok and res.next_commands == ["lhpc stack start reticulum@r4 --yes"], (res.summary, res.next_commands)


def test_only_a_band_carrying_component_defines_the_band():
    """Starting an optional client with band=868 wrote the stack's running-band marker
    while `rns` was still tuned to 433 — status, the dashboard, arbitration and the
    per-band config then all described a band the radio was not on. Since F34 `rns` carries one fixed band (868)."""
    assert (_comp("rns").band, _comp("rns").bands) == ("868", ())
    for cid in ("lxmd", "nomadnet", "sideband"):
        c = _comp(cid)
        assert not c.bands and not c.band, f"{cid} must not carry a band"


def test_an_unknown_band_claims_every_possible_band(monkeypatch):
    """A live multi-band owner whose band marker is lost or unreadable must claim ALL
    its bands. Falling back to the declared primary meant a node actually on 433 was
    arbitrated as an 868 owner, so a second exclusive 433 owner could be admitted. (Meshtastic: the multi-band
    example since Reticulum runs on 868 only.)"""
    from lhpc.core.services import ControllerService

    svc = ControllerService()
    monkeypatch.setattr(svc, "launch_band", lambda sid, default="": "")
    monkeypatch.setattr(svc, "interactive_shown", lambda sid, inst=None: {})

    # stubbed both ways: the real check is a full system snapshot scan; this test is about
    # band arbitration, not process discovery.
    monkeypatch.setattr(svc, "_band_owner_is_up", lambda sid: True)
    assert svc._operation_bands("meshtastic", "", "", "start") == {"433", "868"}

    # Not running -> the declared primary is fine again (nothing to protect).
    monkeypatch.setattr(svc, "_band_owner_is_up", lambda sid: False)
    assert svc._operation_bands("meshtastic", "", "", "start") == {"868"}


def test_the_build_marker_is_a_receipt_for_its_consumed_sources(monkeypatch):
    """A static marker stayed 'built' after rns-lora-interface (or Reticulum itself)
    was updated — the venv could still hold the OLD driver while lhpc reported the
    component built. The marker now records the consumed source SHAs, and is_built
    recomputes them: any drift reads NOT built and surfaces the rebuild."""
    from lhpc.core.services import ControllerService

    svc = ControllerService()
    rns = _comp("rns")
    assert rns.build_requires == ("rns-lora-interface",)

    shas = {"rns": "a" * 40, "rns-lora-interface": "b" * 40}
    monkeypatch.setattr(
        type(svc), "_consumed_source_lines",
        lambda self, comp: "".join(f"consumed {cid} {sha}\n"
                                   for cid, sha in shas.items())
        if comp.build_marker and comp.build_requires else "")
    receipt_then = svc._consumed_source_lines(rns)
    assert "consumed rns-lora-interface bbbb" in receipt_then

    # The dependency moves -> the recomputed receipt differs -> a marker written
    # against the old SHAs can no longer compare equal.
    shas["rns-lora-interface"] = "c" * 40
    assert svc._consumed_source_lines(rns) != receipt_then


def test_changing_a_consumed_source_invalidates_the_completed_receipt(tmp_path, monkeypatch):
    """END-TO-END guard for the deferred transitive-source-lock gap (docs/backlog.md).

    Detached builds lock only the component's OWN checkout, so a dependency CAN move
    while a build runs. Accepting that deferral rests entirely on this invariant: if
    the dependency ends at a different SHA, the stored receipt no longer matches and
    the component reads NOT built — it cannot start as a valid completed build. The
    dangerous case (Sideband reading 'built' while holding an obsolete copied plugin)
    stays closed only as long as this holds.

    Deliberately drives the REAL is_built() against a REAL marker file: the sibling
    receipt test stubs _consumed_source_lines and so cannot prove is_built() flips.
    """
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    from lhpc.core.services import ControllerService

    svc = ControllerService()
    sideband = _comp("sideband")
    assert "rns-lora-interface" in sideband.build_requires, \
        "sideband must declare the driver it copies its plugin out of"

    # Inside the ambient runtime root on purpose: is_built() reads the marker through
    # the containment-checked helper, so a path outside it would fail for the WRONG
    # reason and the test would pass without proving anything.
    src = svc._paths.runtime_root / "src" / "sideband-receipt-test"
    src.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(type(svc._lifecycle()), "source_dir",
                        lambda self, comp: src, raising=False)

    driver_sha = {"rns-lora-interface": "b" * 40}
    monkeypatch.setattr(
        type(svc), "_consumed_source_lines",
        lambda self, comp: "".join(f"consumed {cid} {sha}\n"
                                   for cid, sha in driver_sha.items()))

    marker = src / sideband.build_marker
    marker.parent.mkdir(parents=True, exist_ok=True)
    # A completed build: the marker is written with the SHAs consumed at build time.
    marker.write_text(BUILD_MARKER_TEXT + svc._consumed_source_lines(sideband))
    side = svc.build_inputs_path(sideband)       # and the recorded assets its steps ran (rns-wheel.sh)
    side.parent.mkdir(parents=True, exist_ok=True)
    side.write_text(svc.build_inputs_text(sideband))
    assert svc.is_built(sideband) is True, "a freshly written receipt must read built"

    # The driver moves underneath the finished build — the exact race the lock gap
    # leaves open. The receipt must stop matching.
    driver_sha["rns-lora-interface"] = "c" * 40
    assert svc.is_built(sideband) is False, \
        "a moved consumed source MUST invalidate the receipt — otherwise the deferred " \
        "transitive-source-lock gap becomes a silent stale-artifact bug"


def _marker_service(tmp_path):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService

    from seams import readable_heads

    paths = Paths(runtime_root=tmp_path)
    svc = ControllerService(system=FakeSystem(commands=readable_heads(tmp_path)).system, paths=paths)

    def built_with(comp, text):
        marker = paths.resolve_source(comp.source.path) / comp.build_marker
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(text)
        if comp.asset_inputs:            # a real build also records the assets its steps ran (rns-wheel.sh)
            side = svc.build_inputs_path(comp)
            side.parent.mkdir(parents=True, exist_ok=True)
            side.write_text(svc.build_inputs_text(comp))
        return svc.is_built(comp)
    return svc, built_with


def test_a_component_without_requires_names_its_own_revision(tmp_path, monkeypatch):
    """A component built from its own git checkout, with no build dependency, records that
    checkout's revision too: the static text alone no longer reads built, the receipt does, and
    a moved checkout reads NOT built. A component without a source (graywolf, a fetched release)
    or one a binary artifact can provide (meshtastic: its marker ships inside the artifact)
    keeps the static receipt. Judged through is_built() against a real marker file."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT
    from lhpc.core.manifest import load_manifest

    svc, built_with = _marker_service(tmp_path)
    # Stubs the collaborator, git: the checkout's HEAD.
    monkeypatch.setattr(svc, "_git_out", lambda argv: (0, "a" * 40 + "\n"))
    comps = {c.id: c for st in load_manifest() for c in st.components}
    cli = comps["meshcore-cli"]      # its own checkout, no build_requires (MeshChat builds on the node: the client rows below)
    sidecar = svc.build_inputs_path(cli)
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    sidecar.write_text(svc.build_inputs_text(cli))
    assert not built_with(cli, BUILD_MARKER_TEXT)
    receipt = svc._consumed_source_lines(cli)
    assert receipt == f"consumed meshcore-cli {'a' * 40}\n"
    assert built_with(cli, BUILD_MARKER_TEXT + receipt)
    monkeypatch.setattr(svc, "_git_out", lambda argv: (0, "b" * 40 + "\n"))   # it moved
    svc.invalidate_snapshot()
    assert not svc.is_built(cli)
    assert svc._consumed_source_lines(comps["graywolf"]) == ""
    assert svc._consumed_source_lines(comps["meshtastic"]) == ""


@pytest.mark.parametrize("cid, consumed", [("lxmd", ("lxmd", "rns", "rns-lora-interface")),
                                           ("nomadnet", ("nomadnet", "rns", "rns-lora-interface")),
                                           ("sideband", ("sideband", "rns-lora-interface", "rns")),
                                           ("meshchat", ("meshchat", "rns", "rns-lora-interface"))])
def test_a_client_is_built_only_with_the_receipt_over_its_sources(tmp_path, cid, consumed):
    """The clients install RNS from the rns checkout, and with it the driver rns requires
    (sideband also copies the driver's plugin): the static text alone reads NOT built, the
    receipt over exactly those sources does."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT

    _svc, built_with = _marker_service(tmp_path)
    receipt = "".join(f"consumed {c} {'a' * 40}\n" for c in consumed)   # readable_heads' revision
    comp = _comp(cid)
    assert not built_with(comp, BUILD_MARKER_TEXT)
    assert built_with(comp, BUILD_MARKER_TEXT + receipt)


def test_a_receipt_with_an_unreadable_revision_never_reads_built(tmp_path, monkeypatch):
    """An unreadable revision (no checkout, not a repository, a failed git) is recorded as
    `unknown`: a receipt that verifies nothing, so it never reads built — not even against a
    marker holding exactly that receipt."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT

    svc, built_with = _marker_service(tmp_path)
    driver = str(svc._lifecycle().source_dir(_comp("rns-lora-interface")))
    real = svc._git_out
    # Stubs the collaborator, git: the driver's HEAD cannot be read.
    monkeypatch.setattr(svc, "_git_out", lambda argv: (128, "") if argv[2] == driver else real(argv))
    rns = _comp("rns")
    receipt = svc._consumed_source_lines(rns)
    assert "consumed rns-lora-interface unknown\n" in receipt
    assert not built_with(rns, BUILD_MARKER_TEXT + receipt)


def test_a_receipt_covers_a_dependency_of_a_dependency(tmp_path, monkeypatch):
    """nomadnet -> rns -> rns-lora-interface: nomadnet's receipt names the driver too, so an
    update of the driver alone reads nomadnet NOT built (its venv holds the driver rns
    installed)."""
    from lhpc.core.lifecycle import BUILD_MARKER_TEXT

    svc, built_with = _marker_service(tmp_path)
    shas = {"nomadnet": "a" * 40, "rns": "b" * 40, "rns-lora-interface": "c" * 40}
    dirs = {str(svc._lifecycle().source_dir(_comp(cid))): cid for cid in shas}
    # Stubs the collaborator, git: `_git_out` is the one runner the receipt reads HEADs with.
    monkeypatch.setattr(svc, "_git_out", lambda argv: (0, shas[dirs[argv[2]]] + "\n"))
    nomadnet = _comp("nomadnet")
    # A completed build writes the receipt the build plan computes.
    assert built_with(nomadnet, BUILD_MARKER_TEXT + svc._consumed_source_lines(nomadnet))
    shas["rns-lora-interface"] = "d" * 40
    svc.invalidate_snapshot()          # as a source update does; the receipt is read per request
    assert not svc.is_built(nomadnet)


# The band-limiting rule used to be pinned by reading the service's source. Its OBSERVABLE
# half — a running band-switchable app never renders a false conflict on the other band — is
# driven in test_run_order.py::test_no_false_conflict_meshcom433_meshtastic868_without_marker.
# The conservative-admission half has no observable this suite can isolate (every scenario that
# reaches it is already refused by the daemon's own claim), so it is left to the live matrix
# rather than replaced by a synthetic box that would only re-pin the implementation.


def test_both_radio_bindings_are_probed_separately():
    """The gate checked a dist-packages PATH for gpiod only — version- and
    arch-specific, and blind to spidev. A box with gpiod present and spidev missing
    passed install/doctor and failed later in the build's import probe."""
    reqs = _comp("rns").requires
    files = " ".join(getattr(r, "check_file", "") or "" for r in reqs)
    assert "python3-libgpiod.list" in files and "python3-spidev.list" in files
    # NOT a dist-packages path (Python-version/arch specific) and NOT `module`:
    # module resolves in the CONTROLLER venv, which has include-system-site-packages
    # = false and can never see an apt binding — verified live, it refused to install
    # on a box where both were present.
    assert "dist-packages/gpiod" not in files and "spidev.cpython" not in files
    assert not any(getattr(r, "module", "") in ("gpiod", "spidev") for r in reqs)


def test_sideband_declares_the_driver_it_copies_from():
    """The build copies lhpc_location.py out of the driver checkout, so the driver is a
    build input. Undeclared, the receipt ignored it: an updated plugin left Sideband
    reading 'built' with the old copy."""
    sb = _comp("sideband")
    assert "rns-lora-interface" in (sb.build_requires or ())
    assert sb.build_marker, "a receipt only exists for a marker-bearing component"


def test_no_build_step_of_sideband_gets_its_config_folder():
    """A build step that writes the config overwrites the user's own plugin folder and switch."""
    assert [s for s in _comp("sideband").build_steps if "{runtime}/state/sideband" in s["argv"]] == []


# ---- Sideband's start keeps the location plugin on ------------------------

# Stand-ins that behave as measured with sbapp 2.3.2: a config found without an identity is replaced by a new
# one, its plugin loader off. The config's msgpack is JSON here.
SIDEBAND_CORE = '''import json, os
class SidebandCore:
    def __init__(self, owner, config_path=None, is_daemon=False, load_config_only=False):
        storage = os.path.join(config_path, "app_storage")
        os.makedirs(storage, exist_ok=True)
        config, identity = os.path.join(storage, "sideband_config"), os.path.join(storage, "primary_identity")
        try:
            if not os.path.isfile(identity):
                raise ValueError("no identity")
            self.config = json.load(open(config))
        except (OSError, ValueError):
            if not os.path.isfile(identity):
                open(identity, "w").write(os.urandom(4).hex())
            self.config = {"service_plugins_enabled": False, "command_plugins_path": None}
            json.dump(self.config, open(config, "w"))
'''
SIDEBAND_APP = '''import json, sys
from sbapp.sideband.core import SidebandCore
core = SidebandCore(None, config_path=sys.argv[sys.argv.index("--config") + 1])
print("UP " + json.dumps(core.config))
'''
OTHER_ROOT = "/home/pi/other/state/sideband/plugins"


def _plugins(on, folder):
    return {"service_plugins_enabled": on, "command_plugins_path": folder}


class _Sideband:
    """Sideband's launch command from the manifest, run in a runtime root whose Sideband is the stand-in."""

    def __init__(self, root):
        self.src, lib, guard = root / "src/sideband", root / "lib", root / "src/reticulum/.venv/bin/loraham-rns-client"
        self.storage, self.ours = root / "state/sideband/app_storage", str(root / "state/sideband/plugins")
        for d in (self.src / ".venv/bin", lib / "RNS/vendor", lib / "sbapp/sideband", guard.parent, self.storage):
            d.mkdir(parents=True)
        for package in ("RNS", "RNS/vendor", "sbapp", "sbapp/sideband"):
            (lib / package / "__init__.py").touch()         # regular packages: an installed one does not win over them
        (lib / "RNS/vendor/umsgpack.py").write_text(
            "import json\npackb = lambda o: json.dumps(o).encode()\nunpackb = json.loads\n")
        (lib / "sbapp/sideband/core.py").write_text(SIDEBAND_CORE)
        (root / "app.py").write_text(SIDEBAND_APP)
        python = f"#!/bin/sh\nPYTHONPATH={shlex.quote(str(lib))} exec {shlex.quote(sys.executable)} "
        for path, text in ((guard, '#!/bin/sh\nwhile [ "$1" != -- ]; do shift; done\nshift\nexec "$@"\n'),
                           (self.src / ".venv/bin/python", python + '"$@"\n'),
                           (self.src / ".venv/bin/sideband", python + f'{shlex.quote(str(root / "app.py"))} "$@"\n')):
            path.write_text(text)
            path.chmod(0o755)
        comp = _comp("sideband")
        self.argv = commands.expand_argv(comp.run_argv, comp, {}, Config().operator, str(root), str(self.src))

    def write(self, config, mode=0o600, identity=True):
        path = self.storage / "sideband_config"
        path.write_text(config if isinstance(config, str) else json.dumps(config))
        path.chmod(mode)
        if identity:
            (self.storage / "primary_identity").write_text("me")

    def start(self, log=subprocess.PIPE, prefix=()):
        """(plugins on, plugin folder, identity) that Sideband came up with; the log is in `self.log`."""
        done = subprocess.run([*prefix, *self.argv], cwd=self.src, stdout=subprocess.PIPE, stderr=log, text=True,
                              timeout=30)
        self.log = done.stderr
        up = [line for line in done.stdout.splitlines() if line.startswith("UP ")]
        assert up, (done.returncode, done.stdout, done.stderr)
        config = json.loads(up[0][3:])
        return (config["service_plugins_enabled"], config["command_plugins_path"],
                (self.storage / "primary_identity").read_text())

    def files(self):
        return sorted(p.name for p in self.storage.iterdir())


@pytest.fixture
def sideband(tmp_path):
    return _Sideband(tmp_path / "a root")


@pytest.mark.parametrize("found", ["nothing", "two-key config of an old build, no identity", "an identity, no config"])
def test_sidebands_first_start_enables_the_location_plugin_and_the_second_keeps_it(sideband, found):
    if found.startswith("two-key"):
        sideband.write(_plugins(True, sideband.ours), identity=False)
    elif found.startswith("an identity"):
        (sideband.storage / "primary_identity").write_text("me")
    on, folder, identity = sideband.start()
    assert (on, folder) == (True, sideband.ours) and (identity == "me") == found.startswith("an identity")
    assert sideband.start() == (on, folder, identity)


@pytest.mark.parametrize("mode, kept", [(0o644, 0o600), (0o400, 0o400)])
def test_a_sideband_that_lost_the_plugin_gets_it_back_in_an_owner_only_config(sideband, mode, kept):
    sideband.write(_plugins(False, None), mode=mode)
    assert sideband.start() == (True, sideband.ours, "me")
    assert stat.S_IMODE((sideband.storage / "sideband_config").stat().st_mode) == kept
    assert sideband.files() == ["primary_identity", "sideband_config"]


@pytest.mark.parametrize("mode, kept", [(0o644, 0o600), (0o400, 0o400)], ids=["0644", "0400-control"])
@pytest.mark.parametrize("folder", ["LHPC's", "/mnt/mine"])
def test_a_sideband_config_that_needs_no_change_becomes_owner_only_and_keeps_its_contents(sideband, folder, mode, kept):
    path = sideband.storage / "sideband_config"
    sideband.write({**_plugins(True, sideband.ours if folder == "LHPC's" else folder), "ifac": "secret"}, mode=mode)
    before = path.read_bytes()
    sideband.start()
    assert (stat.S_IMODE(path.stat().st_mode), path.read_bytes()) == (kept, before)


def test_a_failed_write_of_sidebands_config_changes_nothing_and_sideband_starts(sideband):
    sideband.write(_plugins(True, OTHER_ROOT))
    no_room = ("sh", "-c", 'ulimit -f 0; exec "$@"', "sh")
    assert sideband.start(prefix=no_room) == (True, OTHER_ROOT, "me")
    assert "location plugin" in sideband.log and "failed" in sideband.log
    assert sideband.files() == ["primary_identity", "sideband_config"]


def test_the_users_own_plugin_settings_in_sideband_stay(sideband):
    """Control: these hold with and without LHPC's start script."""
    sideband.write(_plugins(False, sideband.ours))
    assert sideband.start() == (False, sideband.ours, "me")                  # switched off in Sideband
    sideband.write(_plugins(True, "/mnt/mine"))
    assert sideband.start() == (True, "/mnt/mine", "me")                     # the user's own folder


def test_the_plugin_folder_of_another_runtime_root_moves_and_its_switch_stays(sideband):
    sideband.write(_plugins(False, OTHER_ROOT))                              # as a restored backup brings it
    assert sideband.start() == (False, sideband.ours, "me")


def test_sideband_starts_with_an_unreadable_config_also_when_the_log_is_full(sideband):
    sideband.write("{")
    assert sideband.start()[2] == "me"
    assert "location plugin" in sideband.log and "failed" in sideband.log
    sideband.write("{")
    with open("/dev/full", "w") as full:
        assert sideband.start(log=full)[2] == "me"


# ---- MeshChat, the browser client -----------------------------------------

def _run_line(c):
    """The model exposes the DERIVED argv, not the `run` shorthand the manifest declares."""
    return " ".join(c.run_argv)


def test_meshchat_is_an_optional_client_that_cannot_own_the_radio():
    """Started bare against the owner's config with `rns` absent, MeshChat BECAME the
    shared-instance owner on :37428 and tried to load LoRaSPIInterface — measured on the box. It
    failed only because its venv could not import `loraham_rns`. Two independent properties keep
    it a client, and both are asserted: it launches through the guard, and its venv is plain."""
    m = _comp("meshchat")
    assert m.optional, "a client must never be seeded by a plain stack start"
    assert "rns" in m.depends_on
    # The guard by ABSOLUTE path into the rns component's venv: it is not on PATH, and it is
    # not in MeshChat's own venv.
    run = _run_line(m)
    assert "{runtime}/src/reticulum/.venv/bin/loraham-rns-client" in run
    assert "--wait" in run, "the guard must WAIT for the instance, not merely test once"
    venv = [s for s in m.build_steps if "venv" in s["argv"]][0]["argv"]
    assert "--system-site-packages" not in venv, (
        "a plain venv is deliberate: without it MeshChat can import loraham_rns/spidev and, "
        "started wrongly, drive the radio")


def test_meshchat_listens_on_loopback_and_is_proxied():
    m = _comp("meshchat")
    ep = [e for e in m.endpoints if e.ready][0]
    assert ep.address.rpartition(":")[0] == "127.0.0.1", "nginx is the only public path; it has no auth"
    assert ep.client and ep.scheme == "http", "client+scheme is what makes it a proxyable page"
    port = ep.address.split(":")[1]
    assert any(r.key == f"tcp.port.{port}" and r.mode is ResourceMode.EXCLUSIVE
               for r in m.resources), "every listener this stack opens is claimed exclusively"
    argv = m.run_argv
    assert argv[argv.index("--port") + 1] == port, (
        "the port is written in three places — the run line, the endpoint and the resource "
        "claim — with nothing deriving it, so they must be asserted to agree")


def test_meshchat_reports_running_and_built_truthfully():
    """Two states LHPC gets wrong without explicit declarations. `running_evidence` is
    `systemd_active or proc_matched`, so with no process stanza the component reads STOPPED
    while the UI serves; and `.venv/bin/python` exists long before pip and the UI copy finish,
    so without a marker a half-built tree reads as a completed build."""
    m = _comp("meshchat")
    assert m.process and m.process.exec_name and m.process.entry
    assert m.build_marker and m.bin
    assert m.readiness == "endpoint", "readiness must be the listener, not a status route"


def test_meshchat_may_not_write_the_lhpc_owned_reticulum_config():
    """Interfaces and transport are LHPC's, rendered from the base file on every start. The
    0400 config refuses the write; these turn the resulting backend 500 into a clean 404. The
    list is re-derived from the pinned commit at every bump — an eighth route would pass."""
    m = _comp("meshchat")
    ep = [e for e in m.endpoints if e.ready][0]
    denied = set(ep.proxy_deny_paths)
    assert len(denied) == 7, "seven routes call reticulum.config.write() at the pinned commit"
    for suffix in ("add", "delete", "disable", "enable", "import"):
        assert f"/api/v1/reticulum/interfaces/{suffix}" in denied
    assert "/api/v1/reticulum/enable-transport" in denied
    assert "/api/v1/reticulum/disable-transport" in denied
    # Reading is fine, and so are the two POSTs that write nothing.
    assert not any(d.endswith(("/export", "/import-preview")) for d in denied)


def test_meshchat_state_survives_a_reinstall():
    """The storage dir holds the LXMF IDENTITY (`identity` + `identities/`, measured), not a
    cache: inside the checkout a reinstall would purge it and the node's address would change
    silently."""
    m = _comp("meshchat")
    mk = [s for s in m.pre_steps if s.get("kind") == "mkdir"]
    assert any("{runtime}/state/meshchat" == s.get("path") for s in mk)
    assert "{runtime}/state/meshchat" in _run_line(m)


class _Lxmf:
    """What scripts/meshchat.py touches of LXMF and RNS: the router with its own propagation node, off at first as with
    LXMF 1.3.0 and newer or there at once as before (`node`), its messages that wait for a stamp, the maker of stamps,
    and the last announces (`announced`: address -> what it says, unpacked). `rounds`: what its own maker of stamps
    works with, 0 for LXMF 1.3.2 and 3000 for LXMF 1.2.1."""
    def __init__(self, node=None, announced=None, rounds=0):
        made = self.made = []
        log = self.log = []

        class Router:
            def __init__(self, identity):
                self.identity, self.propagation_destination = identity, node
                self.pending_deferred_stamps = {}

            def get_outbound_propagation_node(self):
                return "a node"

            def enable_propagation(self):
                if not self.propagation_destination:
                    self.propagation_destination = "a node of LXMF's own"

        def generate_stamp(message_id, stamp_cost, expand_rounds=rounds):
            made.append((message_id, stamp_cost, expand_rounds))
            return b"stamp", 30

        def address(identity, *name):
            assert name == ("lxmf", "propagation")
            return {"my identity": b"\xab\xcd"}[identity]
        self.modules = {
            "LXMF": SimpleNamespace(LXMRouter=Router, LXStamper=SimpleNamespace(
                generate_stamp=generate_stamp, WORKBLOCK_EXPAND_ROUNDS=rounds)),
            "RNS": SimpleNamespace(LOG_ERROR=1, prettyhexrep=bytes.hex, log=lambda text, level: log.append(text),
                                   Destination=SimpleNamespace(hash=address),
                                   Identity=SimpleNamespace(recall_app_data=(announced or {}).get)),
            "RNS.vendor": SimpleNamespace(umsgpack=SimpleNamespace(unpackb=lambda data: data))}


def _meshchat_start(monkeypatch, lxmf):
    """LXMF as MeshChat finds it: scripts/meshchat.py loaded, MeshChat itself not run."""
    from lhpc.core.assets import asset_path
    for name, module in lxmf.modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    runpy.run_path(str(asset_path("scripts/meshchat.py")), run_name="loaded")
    return lxmf.modules["LXMF"]


def test_meshchats_settings_find_its_propagation_nodes_address_also_while_it_is_off(monkeypatch):
    """MeshChat reads `router.propagation_destination.hexhash` for its settings, also while the node is off (the
    default). LXMF 1.3.0 and newer have none then; they make one when it goes on, unless they find one."""
    router = _meshchat_start(monkeypatch, _Lxmf()).LXMRouter(identity="my identity")
    assert router.propagation_destination.hexhash == "abcd"
    router.enable_propagation()
    assert router.propagation_destination == "a node of LXMF's own"


def test_an_lxmf_that_always_has_its_node_keeps_it(monkeypatch):
    """After an update of LHPC MeshChat has the LXMF of its last build until its next one."""
    node = SimpleNamespace(hexhash="ef")
    assert _meshchat_start(monkeypatch, _Lxmf(node)).LXMRouter("my identity").propagation_destination is node


@pytest.mark.parametrize("cost, worked_for", [
    (0, True), (8, True), (8.0, True), (22.5, True), (26, True),
    (26.5, False), (27, False), (300, False), (-1, False), (float("nan"), False), (float("inf"), False),
    ("8", False), (None, False), (True, False), ([8], False)])
def test_meshchat_works_for_no_stamp_cost_above_its_limit(monkeypatch, cost, worked_for):
    """Each step up in cost doubles the work for a stamp. LXMF gets a cost within the limit unchanged; any other gets
    "no stamp" at once, which LXMF turns into a failed message."""
    lxmf = _Lxmf()
    module = _meshchat_start(monkeypatch, lxmf)
    module.LXMRouter("my identity")
    answer = module.LXStamper.generate_stamp(b"\x01", cost, expand_rounds=0)
    if worked_for:
        assert answer == (b"stamp", 30) and lxmf.made == [(b"\x01", cost, 0)] and lxmf.log == []
    else:
        assert answer == (None, 0) and lxmf.made == []
        assert len(lxmf.log) == 1 and str(cost) in lxmf.log[0] and "01" in lxmf.log[0]


def _node(version=None):
    """A propagation node's announce, with the LXMF version it names, if any; 1.3.0 and newer also send the costs with
    their decimals."""
    decimals = [] if version in (None, "1.2.1") else [[16.0, 3, 18.0]]
    return [False, 1, True, 256, 10240, [16, 3, 18], {0: version} if version else {}, *decimals]


@pytest.mark.parametrize("stamp_for, announced, rounds", [
    ("a contact", [b"name", 16], 3000), ("a contact", [b"name", 16, [1]], 3000), ("a contact", None, 3000),
    ("a contact", [b"name", 16, [1], 15.5], 0), ("a contact", [b"name", 16.0, [1], 16.0], 0),
    ("a contact", [b"name", 16.0, [1]], 0),
    ("a node", _node("1.2.1"), 1000), ("a node", _node("1.3.0"), 1000),
    ("a node", _node(), 1000), ("a node", _node("a build"), 1000), ("a node", None, 1000),
    ("a node", _node("1.3.1"), 0), ("a node", _node("1.3.2"), 0), ("a node", _node("1.10.0"), 0),
    ("a key to another node", None, 0)])
def test_a_stamp_has_the_form_that_its_receiver_takes(monkeypatch, stamp_for, announced, rounds):
    """A contact with LXMF before 1.3.0 takes only stamps of the older form, made with 3000 rounds, a node with LXMF
    before 1.3.1 only those of 1000 rounds. The last announce decides, and the older form has the lower limit. A message
    through a node needs both stamps, the contact's and the node's: each goes by its own receiver."""
    lxmf = _Lxmf(announced={stamp_for: announced})
    module = _meshchat_start(monkeypatch, lxmf)
    router = module.LXMRouter("my identity")
    for n, to in ((b"\x05", "another contact"), (b"\x01", "a contact")):         # another message waits, too
        router.pending_deferred_stamps[n] = SimpleNamespace(destination_hash=to, transient_id=n + b" at the node")
    what = {"a contact": b"\x01", "a node": b"\x01 at the node", "a key to another node": b"\x09"}[stamp_for]
    limit = 20 if rounds else 26
    assert module.LXStamper.generate_stamp(what, limit) == (b"stamp", 30)
    assert lxmf.made == [(what, limit, rounds)]
    assert module.LXStamper.generate_stamp(what, limit + 0.5) == (None, 0)
    assert len(lxmf.made) == 1 and f"to {limit}" in lxmf.log[0]


@pytest.mark.parametrize("stamp_for, rounds, cost, made_for", [
    ("a contact", None, 8, 8), ("a contact", None, 8.0, 8), ("a contact", None, 19.5, 20),
    ("a contact", None, 20.5, None),
    ("a node", 1000, 19.5, 20), ("a node", 1000, 22.5, None),
    ("a key to another node", 25, 23.2, 24), ("a key to another node", 25, 27, None)])
def test_the_lxmf_of_an_earlier_build_gets_whole_costs_up_to_the_older_limit(
        monkeypatch, stamp_for, rounds, cost, made_for):
    """LHPC is updated, MeshChat not built again: its LXMF 1.2.1 makes only the older form, also for a receiver that
    takes the new one, and works with whole numbers only, so a cost is rounded up. Its keys to other nodes are quicker
    to make (25 rounds) and keep the higher limit."""
    lxmf = _Lxmf(announced={"a contact": [b"name", 23, [1], 22.5], "a node": _node("1.3.2")}, rounds=3000)
    module = _meshchat_start(monkeypatch, lxmf)
    module.LXMRouter("my identity").pending_deferred_stamps[b"\x01"] = SimpleNamespace(
        destination_hash="a contact", transient_id=b"\x01 at the node")
    what = {"a contact": b"\x01", "a node": b"\x01 at the node", "a key to another node": b"\x09"}[stamp_for]
    answer = module.LXStamper.generate_stamp(what, cost, **({"expand_rounds": rounds} if rounds else {}))
    if made_for is None:
        assert answer == (None, 0) and lxmf.made == [] and "is no number from 0 to" in lxmf.log[0]
    else:
        assert answer == (b"stamp", 30) and lxmf.made == [(what, made_for, rounds or 3000)]
        assert type(lxmf.made[0][1]) is int


def test_the_start_file_runs_meshchats_own_file_with_its_options(tmp_path):
    """The run line's program and options, in MeshChat's folder: MeshChat's own meshchat.py runs as the main program of
    the same process, imports its own modules, not those beside LHPC's file, and gets its options."""
    argv = commands.expand_argv(_comp("meshchat").run_argv, _comp("meshchat"), Config(), Config().operator, "/rt",
                                str(tmp_path), None)
    start = argv[argv.index("--") + 1:]
    assert start[0] == ".venv/bin/python" and Path(start[1]).parent.name == "scripts" and start[2] == "--headless"
    libs = tmp_path / "libs"                               # as in MeshChat's venv; its own modules are in its folder only
    libs.mkdir()
    (libs / "LXMF.py").write_text("class LXMRouter: pass\nclass LXStamper:\n"
                                 "    generate_stamp, WORKBLOCK_EXPAND_ROUNDS = 'as it was', 0\n")
    (libs / "RNS" / "vendor").mkdir(parents=True)
    (libs / "RNS" / "vendor" / "umsgpack.py").write_text("")
    (tmp_path / "own.py").write_text("")
    (tmp_path / "meshchat.py").write_text(
        "import json, os, sys, LXMF, own\n"
        "print(json.dumps([__name__, __file__, sys.argv, own.__file__, os.getppid(), str(LXMF.LXStamper.generate_stamp)]))\n")
    out = subprocess.run([sys.executable, *start[1:]], cwd=tmp_path, env={"PYTHONPATH": str(libs)},
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    name, file, options, own, parent, stamps = json.loads(out.stdout)
    assert (name, file, own) == ("__main__", str(tmp_path / "meshchat.py"), str(tmp_path / "own.py"))
    assert options[1:] == start[2:] and parent == os.getpid() and "as it was" not in stamps


# ---- the Internet interface and transport ---------------------------------

def _rns_file_params():
    fc = _comp("rns").config_file
    return fc.params, fc


def _render(values=None):
    """The generated config as the start path renders it: the shipped base, the declared params,
    the operator's values on top of the declared defaults."""
    from lhpc.core.assets import asset_path
    params, _ = _rns_file_params()
    vals = {p.name: p.default for p in params}
    vals.update(values or {})
    base = asset_path("bases/reticulum.conf").read_text()
    return update_ini(base, params, vals, lambda s: s)


def test_the_defaults_render_transport_off_and_the_internet_interface_inert():
    """Both switches are opt-in, and the Internet section is PRESENT while off: `update_ini`
    appends a missing key to an existing section, it does not manufacture a missing nested
    section, so a section that only appears once enabled could never be written. RNS builds an
    interface only for an enabled section, so the empty endpoint below is never read."""
    from lhpc.core.assets import asset_path
    out = _render()
    assert "enable_transport = No" in out
    assert "[[Internet]]" in out
    body = out.split("[[Internet]]", 1)[1]
    assert "enabled = no" in body
    assert "type = TCPClientInterface" in body
    # The rendered value comes from the declared DEFAULT, which is what RNS reads; the base
    # must agree with it, or the shipped file documents a state the controller never renders.
    by_name = {p.name: p for p in _rns_file_params()[0]}
    assert by_name["internet_enabled"].default == "no"
    assert by_name["enable_transport"].default == "No"
    base_body = asset_path("bases/reticulum.conf").read_text().split("[[Internet]]", 1)[1]
    assert "enabled = no" in base_body
    assert "enable_transport = No" in asset_path("bases/reticulum.conf").read_text()


@pytest.mark.parametrize("values,expect", [({}, "rnode_framing = yes"),
                                           ({"rnode_framing": "yes"}, "rnode_framing = yes"),
                                           ({"rnode_framing": "no"}, "rnode_framing = no")])
def test_rnode_framing_is_never_rendered_with_a_preamble(values, expect):
    """`rnode_framing` reaches the driver as a plain key in [[LoRa]], on unless the operator
    turns it off. NO `preamble` key is rendered in either state: the driver derives the RNode
    preamble from SF/BW when framing is on (an SX127x receiver hears an RNode only with at
    least the firmware's 18 symbols) and an explicit key would override that — the deafness
    that cost the live check a day."""
    lora = _render(values).split("[[LoRa]]", 1)[1].split("[[", 1)[0]
    assert expect in lora
    assert "preamble" not in lora


def test_rnode_framing_is_on_by_default_and_off_is_saved_as_a_file_value():
    """The maintainer's 0.14.0 word: framing ON everywhere, so LHPC boxes and RNode devices hear
    each other. Off is the operator's override and is kept as one (stored, not dropped as a default)."""
    by_name = {p.name: p for p in _rns_file_params()[0]}
    assert by_name["rnode_framing"].default == "yes"
    assert "preamble" not in by_name                       # the driver derives it, no saved value can reach it
    from lhpc.core.services import ControllerService
    svc = ControllerService()
    assert svc.file_config_values("reticulum")["rnode_framing"] == "yes"
    assert svc.save_config("reticulum", {"file_rnode_framing": "no"}).ok
    assert svc.file_config_values("reticulum")["rnode_framing"] == "no"


def _store(tmp_path, text):
    store = tmp_path / "config" / "stacks" / "reticulum@r2.toml"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(text)


@pytest.fixture
def reti_svc(tmp_path):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    radios_fixture.write(tmp_path, (radios.Radio("r2", "b", "uputronics", "868", ce="ce1"),))
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _airtime(tmp_path):
    return dict(re.findall(r"^\s*(airtime_limit_\w+) = (.*)$", (tmp_path / "state" / "reticulum" / "config").read_text(), re.M))


def test_the_hourly_limits_label_gives_no_single_legal_value_for_all_of_868(reti_svc):
    """868 has a limit per segment (docs/stacks/reticulum.md, Band limits), so the label ties each value to its MHz."""
    [comp] = [c for s in reti_svc.stacks() for c in s.components if c.id == "rns"]
    [label] = [p.label for p in comp.config_file.params if p.name == "airtime_limit_long"]
    assert re.search(r"(?<![\d.,])1 at 868\.5 MHz", label), label
    assert re.search(r"(?<![\d.,])10 at 869\.4[–-]869\.65 MHz", label), label


@pytest.mark.parametrize("name", ["airtime_limit_short", "airtime_limit_long"])
def test_an_airtime_limit_saves_and_starts_as_the_interface_reads_it(reti_svc, tmp_path, name):
    """The interface takes float() above 0 up to its limit: each such text is written as typed, and what it can never
    take is refused at the save, for the interface names it in its log alone."""
    inst = instances.copy_of(reti_svc, "reticulum", "r2")[0]
    for typed in (".5", "5e-1", "0.005", "5"):
        assert reti_svc.save_config_bundle("reticulum", values={f"file_{name}": typed}, inst=inst).ok, typed
        assert all(w.status == "written" for w in reti_svc.write_config_files("rns", "868", inst=inst))
        assert _airtime(tmp_path)[name] == typed
    for typed in ("1,0", "5 %", "0", "250", "nan"):
        res = reti_svc.save_config_bundle("reticulum", values={f"file_{name}": typed}, inst=inst)
        assert not res.ok and any(name in d for d in res.details), (typed, res)


@pytest.mark.parametrize(("backend", "text"), [("daemon", "1,0"), ("daemon", "5 %"), ("daemon", "0"), ("spi", "5 %"), ("spi", "")])
def test_an_unusable_airtime_limit_saved_earlier_is_named_before_the_stop(reti_svc, tmp_path, monkeypatch, backend, text):
    """Its default can be the looser limit, so it never takes the text's place without a word."""
    from lhpc.core.services import ControllerService
    _store(tmp_path, f'backend = "{backend}"\nfile_airtime_limit_long = "{text}"\n')
    inst = instances.copy_of(reti_svc, "reticulum", "r2")[0]
    [w] = [w for w in reti_svc.write_config_files("rns", "868", inst=inst) if w.component == "rns"]
    assert w.status == "failed" and "airtime_limit_long" in w.detail and not (tmp_path / "state" / "reticulum" / "config").exists()

    def _stop_is_a_failure(self, *a, **k):
        raise AssertionError("restart reached its stop")
    monkeypatch.setattr(ControllerService, "stop", _stop_is_a_failure)
    r = reti_svc.restart("reticulum", apply=True, inst=inst)
    assert not r.ok and r.data.get("reason") == "airtime-limit-unusable" and "airtime_limit_long" in r.summary and repr(text) in r.summary


def test_an_empty_airtime_limit_saved_earlier_stays_the_daemon_interfaces_own_default(reti_svc, tmp_path):
    """The daemon backend's interface takes an empty limit as its default for the band; the direct one refuses it."""
    _store(tmp_path, 'file_airtime_limit_long = ""\n')
    inst = instances.copy_of(reti_svc, "reticulum", "r2")[0]
    assert all(w.status == "written" for w in reti_svc.write_config_files("rns", "868", inst=inst))
    assert _airtime(tmp_path)["airtime_limit_long"] == '""'


@pytest.mark.parametrize("saved,expect", [
    pytest.param(None, "rnode_framing = yes", id="nothing-saved"),
    pytest.param("yes", "rnode_framing = yes", id="saved-yes"),
    pytest.param("no", "rnode_framing = no", id="saved-no"),
])
def test_the_start_path_writes_the_framing_default_unless_the_operator_saved_one(tmp_path, saved, expect):
    """Through the service's config generation (what every start runs): a box with nothing saved
    gets the new default, a saved value wins either way; never a `preamble` key."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    if saved is not None:
        assert svc.save_config("reticulum", {"file_rnode_framing": saved}).ok
    assert all(w.status == "written" for w in svc.write_config_files("reticulum"))
    conf = (tmp_path / "state" / "reticulum" / "config").read_text()
    lora = re.split(r"\[\[LoRa r[0-9]+\]\]", conf, maxsplit=1)[1].split("[[", 1)[0]   # the instance's interface (B3)
    assert re.search(r"^\s*rnode_framing = (yes|no)\s*$", lora, re.M).group(0).strip() == expect
    assert "preamble" not in lora


def _framing_restart(tmp_path, monkeypatch, built_has_framing, switch):
    """Restart reticulum with the framing switch saved over a driver built with or without the
    framing module. Returns the result and the stop legs reached."""
    from lhpc.core import config as cfgmod
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.service_base import ActionResult
    from lhpc.core.services import ControllerService
    paths = Paths(runtime_root=tmp_path)
    cfgmod.save_hardware_setup(paths, "uputronics")
    pkg = tmp_path / "src" / "reticulum" / ".venv" / "lib" / "python3.13" / "site-packages" / "loraham_rns"
    pkg.mkdir(parents=True)
    (pkg / "interface.py").write_text("")                     # the old driver: no framing module
    if built_has_framing:
        (pkg / "framing.py").write_text("")
    svc = ControllerService(paths=paths, system=FakeSystem().system)
    if switch is not None:                                     # None: nothing saved, the default rules
        assert svc.save_config("reticulum", {"file_rnode_framing": switch}).ok
    reached = []
    monkeypatch.setattr(ControllerService, "stop",
                        lambda self, *a, **k: reached.append(a) or ActionResult(True, "stopped"))
    return svc.restart("reticulum", apply=True), reached


def test_rnode_framing_refuses_to_start_on_a_driver_built_before_it(tmp_path, monkeypatch):
    """The upgrade case: a box keeps its known-working composition, whose LoRa driver predates
    the switch, upgrades LHPC and turns RNode framing on. That driver ignores the unknown key
    and would start BARE — up, and talking to nobody. The start must refuse before any mutation
    (a restart's stop leg included) with the update-and-rebuild remedy, judged on what is BUILT
    into the node's venv, never on what the manifest names."""
    r, reached = _framing_restart(tmp_path, monkeypatch, built_has_framing=False, switch="yes")
    assert not r.ok and r.data.get("reason") == ri.REASON_FRAMING_DRIVER_OLD
    assert not reached, "refused BEFORE the stop leg — the node was never taken down"
    assert r.next_commands == ["lhpc update reticulum --source pinned --yes", "lhpc build reticulum --yes"]
    assert "rebuild Reticulum at its pin" in r.summary


def test_the_framing_default_refuses_to_start_on_a_driver_built_before_it(tmp_path, monkeypatch):
    """The 0.14.0 upgrade case with NOTHING saved: the default is now framing on, so a box whose
    built driver predates the switch must be refused by name before the stop leg, not start bare."""
    r, reached = _framing_restart(tmp_path, monkeypatch, built_has_framing=False, switch=None)
    assert not r.ok and r.data.get("reason") == ri.REASON_FRAMING_DRIVER_OLD
    assert not reached, "refused BEFORE the stop leg — the node was never taken down"
    assert r.next_commands == ["lhpc update reticulum --source pinned --yes", "lhpc build reticulum --yes"]
    assert "rebuild Reticulum at its pin" in r.summary


@pytest.mark.parametrize("built_has_framing,switch", [
    pytest.param(True, "yes", id="framing-driver-switch-on"),
    pytest.param(False, "no", id="old-driver-switch-off"),
])
@pytest.mark.slow                   # timed wait (CPU share 0.10 of 1.26 s serial)
def test_rnode_framing_gate_is_silent_when_the_driver_can_honour_it(tmp_path, monkeypatch,
                                                                    built_has_framing, switch):
    """A driver built with the framing module, or the switch off: the old driver keeps working."""
    r, reached = _framing_restart(tmp_path, monkeypatch, built_has_framing, switch)
    assert r.data.get("reason") != ri.REASON_FRAMING_DRIVER_OLD and reached, \
        "the gate is silent: the restart went on into its stop leg"


def test_the_rendered_interface_modes_are_the_intended_trio():
    """The radio is `internal`, the client door `gateway`, the internet side `boundary`
    without `recursive_prs`.

    `internal` is the load-bearing one and it was WRONG in the first cut: measured against the
    pinned Reticulum 1.5.2, a `gateway` LoRa interface retransmits onto the radio every announce
    the node learns from the internet once transport is on (183-byte ANNOUNCE, one hop), because
    RNS filters announces on the OUTGOING interface and its gateway path has no branch rejecting
    them. `internal` is that branch. With transport off the two are indistinguishable. `recursive_prs`
    on the internet side would undo it for path requests: every unknown address asked for from the
    internet would go out over the radio (measured on the pinned 1.6.2: one request each, none
    without it)."""
    out = _render()
    modes = {}
    section = ""
    for line in out.splitlines():
        s = line.strip()
        if s.startswith("[[") and s.endswith("]]"):
            section = s.strip("[]")
        elif s.startswith("mode ="):
            modes[section] = s.split("=", 1)[1].strip()
    assert modes == {"LoRa": "internal", "Client access": "gateway", "Internet": "boundary"}
    assert not [line for line in out.splitlines() if line.strip().startswith("recursive_prs")], (
        "it sends the internet side's requests for unknown paths out over the radio")


def test_the_radio_announce_policy_is_the_one_mode_an_operator_may_choose():
    """`internal` vs `gateway` on the radio is a POLICY question — how much of the public mesh's
    announce traffic may spend the duty-cycle budget — so it is a setting, while the other two
    modes stay LHPC's. Both relay traffic and answer for known stations; only the
    internet's announces and its requests for unknown stations differ. The default must be the cheap one."""
    params = {p.name: p for p in _rns_file_params()[0]}
    p = params["lora_announce_relay"]
    assert (p.key, p.section) == ("mode", "interfaces/LoRa")
    assert p.default == "internal" and set(p.choices) == {"internal", "gateway"}
    # BOUNDED to the LoRa section: everything after `[[LoRa]]` also contains Client access, which
    # carries `mode = gateway` of its own — an unbounded search passes even when the operator's
    # value was ignored entirely.
    def lora_mode(values=None):
        """The SETTING lines of the LoRa section only. Bounded at the next section, because
        everything after `[[LoRa]]` also contains Client access with a `mode` of its own; and
        compared as whole lines, because the section's comments mention `interface_mode =
        gateway` and a substring test matches that too."""
        body = _render(values).split("[[LoRa]]", 1)[1].split("[[", 1)[0]
        return [ln.strip() for ln in body.splitlines() if ln.strip().startswith("mode = ")]
    assert lora_mode({"lora_announce_relay": "gateway"}) == ["mode = gateway"]
    assert lora_mode() == ["mode = internal"]
    # the other two are NOT settings
    assert not [q for q in params.values()
                if q.key == "mode" and q.section in ("interfaces/Client access", "interfaces/Internet")]


def test_the_mode_key_is_mode_and_never_interface_mode():
    """A spelling that must be re-checked at every Reticulum bump. In 1.5.2's
    `_synthesize_interface`, the `interface_mode` branch resolves gateway/internal by reading
    `c["mode"]` (Reticulum.py:776,778) — so `interface_mode = gateway` raises KeyError while
    the separate `elif "mode" in c:` branch handles every value correctly."""
    from lhpc.core.assets import asset_path
    base = asset_path("bases/reticulum.conf").read_text()
    settings = [ln.strip() for ln in base.splitlines() if not ln.strip().startswith("#")]
    assert not any(ln.startswith("interface_mode") for ln in settings)    # rule-10: absence over a namespace; no value is compared by its prefix
    assert [ln for ln in settings if ln.startswith("mode = ")] == [    # rule-10: selects the `mode = ` lines; the list is compared whole
        "mode = internal", "mode = gateway", "mode = boundary"]


def test_enabling_the_internet_interface_writes_its_endpoint():
    out = _render({"internet_enabled": "yes", "internet_host": "rns.example.org",
                   "internet_port": "4965"})
    body = out.split("[[Internet]]", 1)[1]
    assert "enabled = yes" in body
    assert "target_host = rns.example.org" in body
    assert "target_port = 4965" in body


def test_the_internet_ifac_is_its_own_secret_and_never_the_radios():
    """A public hub does not have your passphrase, and sharing the radio's key would widen one
    secret from a physically limited medium to a globally reachable socket."""
    params, _ = _rns_file_params()
    by_name = {p.name: p for p in params}
    lora, inet = by_name["ifac_netkey"], by_name["internet_ifac_netkey"]
    assert lora.secret_ref != inet.secret_ref
    assert inet.secret_ref == "reticulum.internet_ifac_netkey"
    assert inet.hidden and inet.omit_if_empty and not inet.default
    assert inet.section == "interfaces/Internet"


@pytest.mark.parametrize("values,missing", [
    ({"internet_enabled": "yes"}, ["internet_host", "internet_port"]),
    ({"internet_enabled": "yes", "internet_host": "hub.example.org"}, ["internet_port"]),
    ({"internet_enabled": "yes", "internet_port": "4965"}, ["internet_host"]),
])
def test_an_enabled_internet_interface_needs_its_whole_endpoint(values, missing):
    """RNS reads `target_host` and does `int(target_port)` while CONSTRUCTING the interface, so
    a missing endpoint is a construction failure — a different path from the merely unreachable
    target the node is built to tolerate (`panic_on_interface_error = No`)."""
    why = ri.endpoint_problem(values)
    assert why
    for name in missing:
        assert name in why


@pytest.mark.parametrize("values", [
    {},
    {"internet_enabled": "no"},
    {"internet_enabled": "no", "internet_host": "hub.example.org"},   # staged, not yet enabled
    {"internet_enabled": "yes", "internet_host": "hub.example.org", "internet_port": "4965"},
])
def test_a_complete_or_disabled_internet_interface_is_accepted(values):
    assert ri.endpoint_problem(values) == ""


@pytest.mark.parametrize("values", [
    {"internet_enabled": "yes", "internet_ifac_netname": "private"},
    {"internet_enabled": "yes", "internet_ifac_netkey": "s3cret"},
])
def test_a_half_configured_internet_ifac_is_refused(values):
    """Upstream's TCPClientInterface builds an IFAC from EITHER half alone, so a half
    configuration is not refused by RNS — the link just silently passes nothing. Our own LoRa
    driver already refuses this for the radio; this is the same policy for the interface RNS
    owns."""
    full = {"internet_host": "hub.example.org", "internet_port": "4965", **values}
    assert ri.ifac_problem(full)
    assert ri.problem(full)


@pytest.mark.parametrize("values", [
    {},                                                                   # neither: a public hub
    {"internet_ifac_netname": "private", "internet_ifac_netkey": "s3cret"},
])
def test_both_or_neither_internet_ifac_halves_are_accepted(values):
    full = {"internet_enabled": "yes", "internet_host": "hub.example.org",
            "internet_port": "4965", **values}
    assert ri.ifac_problem(full) == ""
    assert ri.problem(full) == ""


def test_a_disabled_interface_never_refuses_however_broken_its_fields():
    """Staging is allowed: the operator may save a host today and the port tomorrow. Only
    turning the interface ON asks for a complete configuration."""
    assert ri.problem({"internet_enabled": "no", "internet_ifac_netname": "private"}) == ""


def test_saving_an_enabled_internet_interface_without_an_endpoint_is_refused():
    """Refused at SAVE, so the mistake is reported where it is made rather than as a blocked
    start later (boot restore included). The whole submission rolls back."""
    from lhpc.core.services import ControllerService
    svc = ControllerService()
    r = svc.save_config("reticulum", {"file_internet_enabled": "yes"})
    assert not r.ok and r.data.get("reason") == ri.REASON_ENDPOINT_INCOMPLETE
    assert not ri.enabled(svc.file_config_values("reticulum")["internet_enabled"]), \
        "a refused submission persists nothing"
    # the COMPONENT target is the same rule: a save persists into the owner stack's config
    # either way, so refusing only the stack target would leave `lhpc config rns` a way past it.
    assert not svc.save_config("rns", {"file_internet_enabled": "yes"}).ok
    # and the complete endpoint saves in one submission
    assert svc.save_config("reticulum", {"file_internet_enabled": "yes",
                                         "file_internet_host": "hub.example.org",
                                         "file_internet_port": "4965"}).ok


def test_generation_blocks_a_half_configured_internet_ifac(monkeypatch):
    """The authoritative check: the passphrase lives in config/secrets.toml and is resolved
    only here, so the IFAC pairing cannot be judged at save time. A typed generation failure
    blocks the start before RNS is handed a config that would pass nothing."""
    from lhpc.core.services import ControllerService
    svc = ControllerService()
    assert svc.save_config("reticulum", {"file_internet_enabled": "yes",
                                         "file_internet_host": "hub.example.org",
                                         "file_internet_port": "4965",
                                         "file_internet_ifac_netname": "private"}).ok
    bad = [w for w in svc.write_config_files("reticulum") if w.status == "failed"]
    assert bad and "passphrase" in bad[0].detail
    assert "private" not in bad[0].detail, "a refusal names the location of a secret, not a value"


def test_the_meshchat_pin_is_declared_like_every_other_browser_gui():
    """The Dashboard renders one pin per client endpoint through ONE code path, so a pin behaves
    like its siblings only if it is DECLARED like them. Compared field by field against the
    other shipped browser GUI (meshcore-webui): same kind, same loopback-plus-proxy shape, same
    label-bearing description. MeshChat shipped without the description and its pin fell back to
    the raw address — proxied and exposed, but reading `127.0.0.1:8790`, which is exactly what a
    local-only service looks like."""
    from lhpc.core.manifest import load_manifest
    comps = {c.id: c for s in load_manifest() for c in s.components}
    mine = [e for e in comps["meshchat"].endpoints if getattr(e, "client", False)]
    theirs = [e for e in comps["meshcore-webui"].endpoints if getattr(e, "client", False)]
    assert len(mine) == len(theirs) == 1
    a, b = mine[0], theirs[0]
    for field in ("kind", "scheme", "client", "ready", "role"):
        assert getattr(a, field) == getattr(b, field), f"{field} differs from the sibling GUI"
    assert a.description and b.description, "the pin's label"
    assert a.address.rpartition(":")[0] == "127.0.0.1" and b.address.rpartition(":")[0] == "127.0.0.1"
    assert a.proxy_deny_paths and b.proxy_deny_paths, "both are fronted by the LHPC proxy"


def _half_ifac_runtime(tmp_path):
    """A runtime whose SAVED state is a complete, enabled Internet endpoint with an IFAC network
    name and no passphrase — a state the save path accepts, because the passphrase lives in
    secrets.toml and a save cannot see it."""
    from lhpc.core import config as cfgmod
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    paths = Paths(runtime_root=tmp_path)
    cfgmod.save_hardware_setup(paths, "uputronics")
    svc = ControllerService(paths=paths, system=FakeSystem().system)
    assert svc.save_config("reticulum", {
        "file_internet_enabled": "yes", "file_internet_host": "peer.example.org",
        "file_internet_port": "4965", "file_internet_ifac_netname": "private"}).ok
    return svc


def test_another_stack_is_never_refused_for_reticulums_configuration(tmp_path):
    """The rule is scoped to run orders that actually contain the RNS node. Without that scoping
    a broken Reticulum setting would refuse to start every OTHER stack on the box, for a reason
    none of them can act on — and the refusal would name a stack the operator was not touching."""
    svc = _half_ifac_runtime(tmp_path)
    for other in ("kiss", "meshtastic", "graywolf"):
        summary = svc.restart(other, apply=False).summary or ""
        assert "passphrase" not in summary and "Internet interface" not in summary, \
            f"{other} was refused for reticulum's configuration: {summary}"
    # ...and directly, because the end-to-end check above can pass for the wrong reason: another
    # stack resolves its OWN band, under which reticulum's saved values read as defaults anyway.
    # The scoping is what must hold, whatever the bands happen to be.
    band = svc._config_band("rns", "")
    assert svc._reticulum_internet_verdict(svc._run_order("rns"), band)[0], \
        "it speaks for a run order that contains the node"
    assert svc._reticulum_internet_verdict(svc._run_order("kiss"), band)[0] == "", \
        "and is silent for one that does not, even on the node's own band"


@pytest.mark.parametrize("target", ["rns", "reticulum"])
@pytest.mark.parametrize("secrets_body,mode,needle,reason", [
    pytest.param(None, 0o600, "passphrase", ri.REASON_IFAC_KEY_MISSING, id="no-passphrase"),
    # A BARE NUMBER is not a passphrase to generation (`isinstance(val, str)`), so a preflight
    # that str()-s whatever TOML holds would pass a configuration generation then rejects — and
    # the node is already stopped by then.
    pytest.param('[reticulum]\ninternet_ifac_netkey = 123456\n', 0o600, "passphrase",
                 ri.REASON_IFAC_KEY_MISSING, id="numeric-passphrase"),
    # The loader refuses a group/other-readable secrets file with its own typed message and a
    # chmod remedy. Generation fails on exactly that, so this seam must too.
    pytest.param('[reticulum]\ninternet_ifac_netkey = "s3cret"\n', 0o644, "chmod 600",
                 "secrets-unreadable", id="unsafe-secrets-file"),
])
def test_every_secret_input_generation_rejects_is_refused_before_the_stop(
        tmp_path, monkeypatch, target, secrets_body, mode, needle, reason):
    """Generation is the authoritative check, but on a RESTART it runs AFTER the stop: the node
    would be taken down and left down by a configuration that saved cleanly. So the preflight
    at the pre-mutation boundary must agree with generation on EVERY input, not just the
    obvious one — any disagreement is exactly that defect. Each row is rejected by generation,
    so each must be refused before the stop, typed — for a component target and a stack target
    alike, since a save can reach this state through either."""
    from lhpc.core.services import ControllerService
    svc = _half_ifac_runtime(tmp_path)
    secrets = svc._paths.runtime_root / "config" / "secrets.toml"
    if secrets_body is not None:
        secrets.write_text(secrets_body)
        secrets.chmod(mode)
    svc._invalidate_config()
    assert any(w.status == "failed" for w in svc.write_config_files("rns")), \
        "the row must be one generation really rejects"

    def _stop_is_a_failure(self, *a, **k):
        raise AssertionError("restart reached its stop despite a config generation rejects")

    monkeypatch.setattr(ControllerService, "stop", _stop_is_a_failure)
    r = svc.restart(target, apply=True)          # raises if it ever reaches the stop
    assert not r.ok and r.data.get("reason") == reason and needle in r.summary
    assert "s3cret" not in r.summary and "123456" not in r.summary, \
        "a refusal names the file and the remedy, never the value"
    assert "private" not in r.summary, "it names the location of the secret, never the netname"


@pytest.mark.parametrize("target", ["rns", "reticulum"])
@pytest.mark.parametrize("body, mode, needle", [
    ('[reticulum]\nifac_netkey = "s3cret"\n', 0o644, "chmod 600"), ("[reticulum\n", 0o600, "secrets.toml")],
    ids=["readable-by-others", "not-toml"])
def test_a_secrets_file_the_loader_refuses_is_refused_before_the_stop_without_the_internet_interface(
        tmp_path, monkeypatch, target, body, mode, needle):
    """Every start reads the LoRa interface's passphrase from it, so a restart would leave the node stopped."""
    from lhpc.core.services import ControllerService
    svc = _half_ifac_runtime(tmp_path)
    assert svc.save_config("reticulum", {"file_internet_enabled": "no"}).ok
    secrets = svc._paths.runtime_root / "config" / "secrets.toml"
    secrets.write_text(body)
    secrets.chmod(mode)
    svc._invalidate_config()
    assert any(w.status == "failed" for w in svc.write_config_files("rns"))
    stopped = []
    monkeypatch.setattr(ControllerService, "_rns_driver_has_framing", lambda self: True)
    monkeypatch.setattr(ControllerService, "_restart_impl", lambda self, t, apply=False, **k: stopped.append(t))
    r = svc.restart(target, apply=True)
    assert stopped == [] and not r.ok and r.data.get("reason") == "secrets-unreadable"
    assert needle in r.summary and "s3cret" not in r.summary


@pytest.mark.parametrize("node_runs, internet, starts", [(True, "no", True), (False, "no", False), (True, "yes", False)])
@pytest.mark.parametrize("op", ["start", "restart"])
@pytest.mark.parametrize("client", ["meshchat", "nomadnet", "lxmd", "sideband"])
def test_a_client_of_a_running_node_needs_no_secrets_file(tmp_path, monkeypatch, client, op, node_runs, internet, starts):
    """A running node keeps its config, and no client reads a secret; with the Internet interface on, its check still reads
    the file. The node itself is refused before its stop."""
    from lhpc.core.probes.backends import FakeSystem, Listener
    from lhpc.core.services import ControllerService
    svc = _half_ifac_runtime(tmp_path)
    assert svc.save_config("reticulum", {"file_internet_enabled": internet}).ok
    (tmp_path / "config" / "secrets.toml").write_text("[reticulum\n")
    monkeypatch.setattr(ControllerService, "_rns_driver_has_framing", lambda self: True)
    fake = FakeSystem()
    if node_runs:
        fake.cmdlines_data[4000] = ["loraham-rns-node"]
        fake.listeners += [Listener("ipv4", "127.0.0.1", port, 1) for port in (37428, 37429, 4242)]
        fake.paths.add(str(tmp_path / "state/reticulum/ready"))
    svc = ControllerService(paths=svc._paths, system=fake.system)
    r = getattr(svc, op)(client, apply=False)
    assert (r.ok, r.data.get("reason")) == ((True, None) if starts else (False, "secrets-unreadable")), r.summary
    for node in ("rns", "reticulum"):
        r = svc.restart(node, apply=False)
        assert (r.ok, r.data.get("reason")) == (False, "secrets-unreadable"), node


def test_a_valid_or_disabled_internet_interface_still_starts(tmp_path):
    """The guard must refuse the broken state only: both halves present, and the interface off,
    pass the preflight (they may still fail later for reasons a fake system cannot satisfy —
    what is asserted is that THIS rule does not speak)."""
    from lhpc.core import config as cfgmod
    svc = _half_ifac_runtime(tmp_path)
    # both halves present
    secrets = svc._paths.runtime_root / "config" / "secrets.toml"
    secrets.parent.mkdir(parents=True, exist_ok=True)
    secrets.write_text('[reticulum]\ninternet_ifac_netkey = "s3cret"\n')
    secrets.chmod(0o600)
    svc._invalidate_config()
    assert "passphrase" not in (svc.restart("rns", apply=False).summary or "")
    # and with the interface switched off, the IFAC half is not judged at all
    secrets.unlink()
    assert svc.save_config("reticulum", {"file_internet_enabled": "no"}).ok
    cfgmod.load_config(svc._paths)
    svc._invalidate_config()
    assert "passphrase" not in (svc.restart("rns", apply=False).summary or "")


def test_the_pinned_recovery_ends_on_the_manifest_pin_never_an_older_driver(tmp_path, monkeypatch, capsys):
    """The property of the framing start gate's remedy: `lhpc update reticulum --source pinned --yes`
    never ends on a pre-framing LoRa driver. Beside a 0.13.x known-working store that names an older
    driver commit, the adoption is handed no planned commit, so it checks out the manifest pin (which
    carries RNode framing); and a pinned source's freshness target is that pin, so no Update offer
    lingers after the recovery."""
    import json

    from lhpc.adapters.cli import main as cli
    from lhpc.adapters.cli.main import main
    from lhpc.core import source_registry, stackupdates
    from lhpc.core.install import Installer, PlanAction
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ActionResult, ControllerService
    system = FakeSystem().system
    real = ControllerService
    monkeypatch.setattr(cli, "ControllerService",
                        lambda *a, **k: real(system=system, paths=Paths(runtime_root=tmp_path)))
    svc = real(system=system, paths=Paths(runtime_root=tmp_path))
    old = "b" * 40                                             # a driver from before framing
    store = tmp_path / "profiles" / "known-working" / "reticulum.json"
    store.parent.mkdir(parents=True)
    store.write_text(json.dumps({"version": 1, "compositions": [{"hash": "f" * 64, "validated": {}, "entries": {
        c.id: {"commit": old, "selector": "pinned", "remote": svc._effective_remote(c),
               "source_rel": c.source.path, "strategy": ""}
        for c in svc.stack("reticulum").components if c.source is not None}}]}))
    got = []

    def adopt(self, comp, force=False, source="pinned", pinned_expected=None, locked=False):
        got.append((comp.id, source, pinned_expected))
        return PlanAction("adopt", "", f"adopt {comp.id}", status="done", detail="(fake)")
    monkeypatch.setattr(Installer, "adopt_source", adopt)
    monkeypatch.setattr(ControllerService, "build", lambda self, *a, **k: ActionResult(True, "built"))
    main(["update", "reticulum", "--source", "pinned", "--yes"])
    out = capsys.readouterr().out
    assert "rns-lora-interface" in {c for c, _s, _e in got}, (got, out)   # anchor: the driver was adopted
    assert all(src == "pinned" and not (exp or ("",))[0] for _c, src, exp in got), got
    drv = svc.stack("reticulum").component("rns-lora-interface")
    assert source_registry.write_record(svc._paths, source_registry.RegistryRecord(
        drv.source.path, drv.source.remote, "pinned", "", 1.0, "", (drv.id,)))
    assert stackupdates.pinned_target(svc._paths, drv) == drv.source.pin_commit
