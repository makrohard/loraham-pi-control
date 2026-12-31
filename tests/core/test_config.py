"""Tests for layered configuration (defaults + runtime-local overrides + secrets)."""


from __future__ import annotations
import dataclasses
import errno
import json
import re
import tomllib
import pytest
import stores_fixture
import os
import threading
from pathlib import Path
from lhpc.adapters.cli.main import main as cli_main
from lhpc.core.assets import asset_path, asset_text
from lhpc.core.config import load_config, load_secrets, ConfigError, load_stack_config, _stack_config_path, save_operator_config, save_stack_config, _atomic_write, config_lock, ConfigLockBusy
from lhpc.core.paths import Paths, PathContainmentError
from lhpc.core.provenance import load_trusted_signers
from lhpc.core.radio_daemon import Tri, old_config_state
from lhpc.core.services import ControllerService
from lhpc.core import config as cfgmod
from lhpc.core.manifest import load_manifest
from lhpc.core.model import Component, ComponentKind, SourceSpec, FileConfig, web_pages
from lhpc.core.probes.backends import FakeSystem
from seams import LifecycleSeam, observe_refused_writes, outcomes, seed_built


def _paths(tmp_path: Path) -> Paths:
    return Paths(runtime_root=tmp_path)


def test_defaults_loaded(tmp_path):
    cfg = load_config(_paths(tmp_path))
    assert cfg.get("web", "update_check_hours") == 12
    assert cfg.get("install", "adopt_search_root") == ""


def _shipped(tmp_path, monkeypatch, switched_on=None):
    """The shipped defaults as config/local.toml, with the settings behind a `#` switched on whose line passes
    `switched_on`: the settings that LHPC reads then, and the file's text. None: no file."""
    monkeypatch.setattr("lhpc.core.gps.local_gpsd_listening", lambda: False)      # else `auto` asks this PC
    text, local = None, tmp_path / "config" / "local.toml"
    if switched_on:
        text = "\n".join(re.sub(r'^# (?=("[^"]+"|[a-z_-]+) = )', "", line) if switched_on(line) else line
                         for line in asset_text("defaults.toml").splitlines())
        local.parent.mkdir(exist_ok=True)
        local.write_text(text)
    cfg = load_config(_paths(tmp_path))
    return {f.name: getattr(cfg, f.name) for f in dataclasses.fields(cfg) if f.name != "values"}, text


def test_the_shipped_defaults_are_a_settings_file_that_changes_nothing(tmp_path, monkeypatch):
    """On a box they lie beside config/local.toml as `.default`: what is switched off there shows the default, unless the
    line says that it is an example (e.g.)."""
    without, _ = _shipped(tmp_path, monkeypatch)
    as_it_is, plain = _shipped(tmp_path, monkeypatch, lambda line: False)
    assert old_config_state(_paths(tmp_path)) is Tri.NO                          # an empty [radio] would be an old one
    with_defaults, text = _shipped(tmp_path, monkeypatch, lambda line: "# e.g." not in line)
    assert as_it_is == with_defaults == without and without["diagnostics"] == []
    shown = tomllib.loads(text)
    assert tomllib.loads(plain).get("gps") == {} and shown["gps"]["source"] == "auto"
    # the loader reads most of [gps], and ap_enabled, only beside another setting: the lines themselves are compared
    assert shown["gps"] == {key: getattr(without["gps"], key) for key in shown["gps"]}
    assert shown["firewall"]["ap_enabled"] is without["firewall"].ap_enabled


def test_the_shipped_defaults_show_every_setting(tmp_path, monkeypatch):
    seen, text = _shipped(tmp_path, monkeypatch, lambda line: True)
    assert seen["diagnostics"] == [] and seen["unreadable"] == "" and seen["remotes"] and seen["pins"]
    shown = tomllib.loads(text)
    shown["stackweb"] = {key.partition("_")[2] for key in shown["stackweb"]}      # "<page>_<setting>"
    not_saved = {"valid", "reason", "auto_listening", "stack_id", "ssh_ports", "extra_allow"}     # the last two: retired
    for table in ("operator", "radio", "webserver", "stackweb", "firewall", "network", "boot", "gps"):
        kind = seen[table]["graywolf@r1"] if table == "stackweb" else seen[table]
        assert set(shown[table]) == {f.name for f in dataclasses.fields(kind)} - not_saved, table
    signers, problems = load_trusted_signers(load_config(_paths(tmp_path)))
    assert len(signers) == 1 and problems == [] and set(shown["provenance"]) == {"trusted_signers"}


@pytest.mark.parametrize("example", ["as shipped", "from an older LHPC", None])
@pytest.mark.parametrize("text, act, folder", [
    ("[operator\n", lambda paths: load_config(paths).strict(), True), (b"\xff\n", lambda paths: load_config(paths).strict(), True),
    (None, lambda paths: load_config(paths).strict(), True), ("webserver = 1\n", lambda paths: load_config(paths).strict(), True),
    ('network = "x"\n', load_config, False), ('[network]\nap_cidr = "x"\n', load_config, False),
    ("[operator\n", lambda paths: save_operator_config(paths, callsign="XX0XXA"), True),
    ('operator = "x"\n', lambda paths: save_operator_config(paths, callsign="XX0XXA"), False),
    ('boot = "x"\n', lambda paths: cfgmod.save_boot_restore(paths, True), False),
    ('gps = "x"\n', lambda paths: cfgmod.save_gps(paths, source="off"), False)],
    ids=["syntax", "not text", "a link", "wrong table", "wrong network", "wrong subnet", "a save, syntax", "a save, wrong table",
         "a save, wrong boot table", "a save, wrong gps table"])
def test_an_error_of_the_settings_names_the_file_and_a_valid_one(tmp_path, text, act, folder, example):
    """`folder`: with the full path. Without it the error reaches a message on a page, which names nothing of the box."""
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir()
    if text is None:
        local.symlink_to("elsewhere.toml")
    else:
        local.write_bytes(text if isinstance(text, bytes) else text.encode())
    valid = local.with_name("local.toml.default")
    if example:
        valid.write_text(asset_text("defaults.toml") if example == "as shipped" else "[operator]\n")
    with pytest.raises(ConfigError) as refused:
        act(_paths(tmp_path))
    said = str(refused.value)
    if folder:
        named = local, valid if example == "as shipped" else asset_path("defaults.toml")
    else:
        named = "config/local.toml", "config/local.toml.default" if example == "as shipped" else "LHPC's own lhpc/data/defaults.toml"
    assert said.startswith(f"{named[0]}: ") and said.endswith(f"; compare with {named[1]}")


ODD, SECRET = "a setting with an unusual name", "hunter2-/home/me"


@pytest.mark.parametrize("text, named", [
    ('callsign = "DL9OP"\n[webserver]\nport = "x"\nprot = 1\n[provenence]\n', "callsign, [webserver] port, [webserver] prot, [provenence]"),
    ('gps = "auto"\n[[firewall]]\n', "gps, firewall"),
    ('firewall = 1\n[webserver]\nport = 0\n', "firewall, [webserver] port"),
    ('[boot]\nrestore = "yes"\nvalid = true\nreason = ""\n[gps]\nsorce = "auto"\nauto_listening = true\n',
     "[boot] restore, [boot] valid, [boot] reason, [gps] sorce, [gps] auto_listening"),
    ('[provenance]\ntrusted_signers = ["0123"]\n', "[provenance] trusted_signers"),
    ('[firewall]\nmode = "x"\nopen_ports = [{name = "a", port = 81, proto = "tcp"}, {name = "A", port = 82, proto = "tcp"}]\n',
     "[firewall] mode, [firewall] open_ports"),
    ("[firewall]\nopen_ports = 5\n", "[firewall] open_ports"), ("[firewall]\nopen_ports = '{}'\n", "[firewall] open_ports"),
    ('[webserver]\nscheme = "http"\naccess_mode = "x"\n', "[webserver] access_mode"),
    ('[webserver]\nscheme = "http"\naccess_mode = "auth-everywhere"\n', "[webserver] access_mode"),
    ('[stackweb]\n"graywolf@r1_scheme" = "http"\n"graywolf@r1_access_mode" = "auth-everywhere"\n"meshcom@r2_access_mode" = '
     '"auth-everywhere"\n', "[stackweb] graywolf@r1_access_mode"),
    ('[stackweb]\nscheme = "http"\n"graywolf@r1_port" = 8451\n"graywolf@r1_access_mode" = "auth-everywhere"\n', "[stackweb] scheme"),
    ('[stackweb]\n"graywolf@r1_portscheme" = "http"\n"graywolf@r1_port" = 8451\n', "[stackweb] graywolf@r1_portscheme"),
    (f'"{SECRET}" = 1\n["{SECRET}/x"]\n', f"{ODD}, [{ODD}]"), (f'[boot]\n"{SECRET}" = 1\n', f"[boot] {ODD}"),
    ('"a\\nb" = 1\n["c\\nd"]\n', f"{ODD}, [{ODD}]"), ('[boot]\n"a\\nb" = 1\n"restore\\n" = true\n', f"[boot] {ODD}, [boot] {ODD}"),
    (f"[boot]\n{'x' * 40} = 1\n{'x' * 41} = 1\n", f"[boot] {'x' * 40}, [boot] {ODD}"),
    ("".join(f'[{table}]\n{name} = "{SECRET}"\n' for table, name in (("webserver", "bind"), ("boot", "restore"), ("firewall", "mode"),
     ("stackweb", '"graywolf@r1_port"'), ("provenance", "trusted_signers"), ("gps", "x"))),
     "[webserver] bind, [boot] restore, [firewall] mode, [stackweb] graywolf@r1_port, [provenance] trusted_signers, [gps] x"),
    ('[webserver]\nscheme = "http"\n[stackweb]\n"graywolf@r1_scheme" = "http"\n"graywolf@r1_port" = 8451\n[nope]\n', "[nope]"),
    ('[webserver]\nscheme = "http"\naccess_mode = "no-auth"\n[nope]\n', "[nope]"), ("[operator\n", ""), ("", "")])
def test_what_is_not_used_as_written_is_named_and_its_value_never_shown(tmp_path, text, named):
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir()
    local.write_text(text)
    line = cfgmod.unused_entries(_paths(tmp_path))
    assert line == (f"{named}; {cfgmod.compare_with(_paths(tmp_path))}" if named else "")
    assert SECRET not in line and "\n" not in line


def test_a_wrong_setting_of_each_page_is_shown_by_its_name(tmp_path):
    names = [f"{page.page_id}@r1_allowed_cidrs" for stack in load_manifest() for page in web_pages(stack)]
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "local.toml").write_text("[stackweb]\n" + "".join(f'"{name}" = ["x"]\n' for name in names))
    line = cfgmod.unused_entries(_paths(tmp_path))
    assert len(names) > 3 and line.partition(";")[0].split(", ") == [f"[stackweb] {name}" for name in names]


@pytest.mark.parametrize("switched_on", [lambda line: False, lambda line: "# e.g." not in line, lambda line: True],
                         ids=["as shipped", "all but the examples", "every line"])
def test_the_shipped_defaults_hold_nothing_that_is_not_used(tmp_path, monkeypatch, switched_on):
    _shipped(tmp_path, monkeypatch, switched_on)
    with open(tmp_path / "config" / "local.toml", "a") as local:
        local.write("\n[nope]\n")                                                # it is read, and this alone is named
    assert cfgmod.unused_entries(_paths(tmp_path)).startswith("[nope]; ")


@pytest.mark.parametrize("text", ["[operator\n", 'boot = "x"\ngps = "x"\n', '[boot]\nrestore = 1\n[gps]\nsource = "x"\n'],
                         ids=["syntax", "wrong tables", "wrong values"])
def test_what_is_off_for_a_fault_in_the_settings_names_a_valid_file(tmp_path, text):
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir()
    local.write_text(text)
    svc = ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))        # one running console

    def reasons():
        return [getattr(svc.config(), table).reason for table in ("boot", "gps")]
    assert all(r.endswith("; compare with LHPC's own lhpc/data/defaults.toml") for r in reasons())
    local.with_name("local.toml.default").write_text(asset_text("defaults.toml"))
    assert all(r.endswith("; compare with config/local.toml.default") for r in reasons())
    front = ["config/local.toml cannot be read"] * 2 if text == "[operator\n" else ["config/local.toml: ", "config/local.toml: [gps] "]
    assert all(map(str.startswith, reasons(), front))


def test_deeply_nested_extra_allow_is_ignored(tmp_path):
    # a hand-edited local.toml must never crash config load (the TOML layer already holds this)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "local.toml").write_text('[firewall]\nextra_allow = "' + "[" * 3000 + '"\n')
    assert load_config(_paths(tmp_path)).firewall.extra_allow == ()


def test_firewall_open_ports_round_trip_and_retire_the_old_keys(tmp_path):
    from lhpc.core.config import save_firewall_config
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "local.toml").write_text(
        '[firewall]\nssh_ports = "2222"\nextra_allow = \'[{"proto": "tcp", "family": "ipv4", "addr": "*", '
        '"port": 8792, "cidr": "0.0.0.0/0"}]\'\n')
    assert load_config(_paths(tmp_path)).firewall.open_ports is None       # not written yet
    rows = [{"name": "SSH", "port": "22", "proto": "tcp", "from": "anywhere", "on": True},
            {"name": "Outpost", "port": "8000-8010", "proto": "udp", "from": "home", "on": False}]
    save_firewall_config(_paths(tmp_path), open_ports=rows)
    fw = load_config(_paths(tmp_path)).firewall
    assert fw.open_ports == tuple(rows)
    assert (fw.ssh_ports, fw.extra_allow) == ((), ())


def test_deeply_nested_config_journal_blocks(tmp_path):
    from lhpc.core import config as cfgmod
    paths = _paths(tmp_path)
    (tmp_path / "state").mkdir()
    cfgmod._txn_journal(paths).write_text("[" * 3000)
    assert cfgmod.recover_config_transaction(paths)[0] is cfgmod.ConfigRecovery.BLOCKED             # BLOCK, no exception


def test_non_utf8_pre_image_is_a_typed_refusal(tmp_path):
    # the config transaction journals each target's pre-image; a non-UTF-8 one escaped as
    # UnicodeDecodeError instead of a typed, nothing-written refusal
    from stores_fixture import own_file
    svc = ControllerService(paths=_paths(tmp_path))
    p = own_file(svc, "chat")                                      # K6: chat@r1's own file
    p.write_bytes(b"# \xff\n")
    res = svc.save_config_bundle("chat", values={"file_tx_freq": "434.500"})
    assert res.ok is False and p.read_bytes() == b"# \xff\n"


@pytest.mark.no_default_hardware
@pytest.mark.parametrize("body", [b"# \xff\n", b"node_name = \n"], ids=["non-utf8", "malformed"])
def test_a_backend_save_over_a_file_that_does_not_read_is_a_typed_refusal(tmp_path, body):
    # MT A1e: a stored backend has no default, read before the transaction for a posted backend only (no hardware
    # list: the stack's own file, no instance ports to check first)
    from stores_fixture import own_file
    svc = ControllerService(paths=_paths(tmp_path))
    p = own_file(svc, "meshtastic")
    p.write_bytes(body)
    res = svc.save_config_bundle("meshtastic", values={"backend": "spi"})
    assert res.ok is False and p.read_bytes() == body, res


def test_operator_absent_by_default(tmp_path):
    cfg = load_config(_paths(tmp_path))
    assert not cfg.operator.configured
    assert cfg.operator.callsign == ""


def test_local_overrides_merge(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "local.toml").write_text(
        '[operator]\ncallsign = "OE1XYZ"\n[web]\nupdate_check_hours = 24\n'
    )
    cfg = load_config(_paths(tmp_path))
    assert cfg.operator.callsign == "OE1XYZ"
    assert cfg.operator.configured
    assert cfg.get("web", "update_check_hours") == 24   # override wins
    assert cfg.get("install", "adopt_search_root") == ""     # default preserved


def test_stack_config_roundtrip(tmp_path):
    from lhpc.core.config import load_stack_config, save_stack_config
    paths = _paths(tmp_path)
    save_stack_config(paths, "daemon", {"radio": "433", "cadrssi_433": "-95"})
    loaded = load_stack_config(paths, "daemon")
    assert loaded["radio"] == "433" and loaded["cadrssi_433"] == "-95"


def test_save_stack_config_validates(tmp_path):
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))
    bad = svc.save_stack_config("daemon", {"cadrssi": "999"})       # out of range
    assert not bad.ok
    good = svc.save_stack_config("daemon", {"radio": "868", "cadrssi": "-100"})
    assert good.ok and svc.stack_config("daemon")["radio"] == "868"


@pytest.mark.contract
def test_save_operator_writes_callsign_locally(tmp_path):
    from lhpc.core.config import save_operator_config
    paths = _paths(tmp_path)
    save_operator_config(paths, "n0call-10")           # fresh file: writes ONLY callsign
    cfg = load_config(paths)
    assert cfg.operator.callsign == "n0call-10"
    import dataclasses
    assert {f.name for f in dataclasses.fields(cfg.operator)} == {"callsign"}   # only callsign remains


def test_save_operator_preserves_unrelated_keys(tmp_path):
    # A callsign save patches ONLY callsign — any other [operator] scalar and other tables survive.
    import tomllib
    from lhpc.core.config import save_operator_config
    paths = _paths(tmp_path)
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "local.toml").write_text(
        '[operator]\ncallsign = "OLD"\nnote = "keep"\n[web]\nupdate_check_hours = 12\n')
    save_operator_config(paths, "XX0XXB")
    data = tomllib.loads((tmp_path / "config" / "local.toml").read_text())
    assert data["operator"]["callsign"] == "XX0XXB"
    assert data["operator"]["note"] == "keep"          # unrelated [operator] key preserved
    assert data["web"]["update_check_hours"] == 12     # unrelated table preserved


def test_config_view_splits_basic_advanced_and_operator(tmp_path):
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))
    view = svc.config_view("daemon")
    assert "operator" not in view            # the shared Operator box is gone entirely
    # The daemon's start options (radio/tx/CAD/…) are NOT on the Config page — they
    # are chosen on confirm:start. What the radio uses now is on the daemon's radio parameters page.
    assert view["components"] == []
    assert view["radios"][0].keys() == {"band", "rid", "reachable", "ready", "radio_state", "error"}     # no values here
    # The shared Operator box is GONE from every stack page (callsign-identities): the
    # global operator callsign is edited only on its own card / `lhpc config operator`;
    # stack pages carry the per-stack identity params instead.
    assert "operator" not in svc.config_view("voice")
    # A plain daemon client has no shared Operator box either, and its run params still
    # split into basic/advanced.
    kiss = svc.config_view("kiss")
    assert "operator" not in kiss
    params = kiss["components"][0]["params"]
    assert any(p.advanced for p in params) and any(not p.advanced for p in params)


def test_save_config_writes_operator_and_params(tmp_path):
    # callsign-identities: a stack save can no longer carry the global callsign — the ONE
    # authoritative mutation is set_operator_identity (atomic restart-marker handling).
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))
    assert svc.set_operator_identity(callsign="xx0xxb").ok
    assert svc.config().operator.callsign == "XX0XXB"   # normalised upper
    r = svc.save_config("kiss", {"tx_freq": "434.000"})
    assert r.ok
    assert svc.config_view("kiss")["values"]["tx_freq"] == "434.000"


def test_save_warns_apply_workflow_and_reset(tmp_path):
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))
    r = svc.save_config("kiss", {"tx_freq": "434.000"})    # start-time change
    assert r.ok and any("Run" in d or "Restart" in d for d in r.details)
    assert svc.stack_config("kiss")["tx_freq"] == "434.000"
    rr = svc.reset_config("kiss")                           # back to running defaults
    assert rr.ok and svc.stack_config("kiss")["tx_freq"] == "433.775"


def test_remaining_stacks_expose_real_cli_options(tmp_path):
    from lhpc.core.model import emit_param
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))

    def names(stack, comp):
        return {p.name for p in svc.stack(stack).component(comp).run_params}

    # only the verified-real CLI options are exposed
    assert {"kiss_port", "rx_freq", "tx_freq", "data_socket", "conf_socket"} <= names("kiss", "loraham-kiss-tnc")
    assert {"port", "bind", "backend"} <= names("meshcom", "meshcom-bridge")
    assert {"host", "port"} <= names("meshcore", "meshcore-cli")
    assert {"env"} <= names("meshcom", "meshcom-qemu")

    # a saved value flows into the effective run command
    assert svc.save_config("meshcom", {"port": "7001", "backend": "fake"}).ok
    c = svc.stack("meshcom").component("meshcom-bridge")
    vals = svc.stack_config("meshcom")
    # emit_param now returns argv TOKENS (option and value are separate entries).
    tokens = []
    for p in c.run_params:
        tokens += emit_param(p, vals[p.name])
    assert tokens[tokens.index("--port") + 1] == "7001"
    assert tokens[tokens.index("--backend") + 1] == "fake"


def test_update_toml_uncomments_sets_and_skips_blank():
    from lhpc.core.config import update_toml
    from lhpc.core.model import FileParam
    base = '[interface.x]\npreset = "a"\n# txpower = 14\n[device.y]\nname = "old"\n'
    params = [
        FileParam("preset", "preset", "interface.x", kind="enum", default="a"),
        FileParam("txpower", "txpower", "interface.x", kind="int", default=""),
        FileParam("node", "name", "device.y", kind="str", default="old"),
    ]
    out = update_toml(base, params, {"preset": "b", "txpower": "", "node": "new"}, lambda s: s)
    assert 'preset = "b"' in out          # enum updated
    assert "# txpower = 14" in out        # blank -> base/commented left as-is
    assert 'name = "new"' in out          # nested-section key updated
    out2 = update_toml(base, params, {"txpower": "17"}, lambda s: s)
    assert "txpower = 17" in out2 and "# txpower" not in out2   # set -> uncommented


@pytest.mark.parametrize("writer, base, want", [
    ("update_toml", "[s]\nfast = true\n", "[s]\nfast = false\n"), ("update_yaml", "s:\n  fast: true\n", "s:\n  fast: false\n")])
def test_an_unchecked_flag_writes_false_even_where_a_blank_key_is_left_out(writer, base, want):
    # "" is an unchecked flag (the web form's value): false, never an unset key (omit_if_empty omits blank values only)
    from lhpc.core import config
    from lhpc.core.model import FileParam
    params = [FileParam("fast", "fast", "s", kind="flag", omit_if_empty=True)]
    assert getattr(config, writer)(base, params, {"fast": ""}, lambda s: s) == want


def test_render_keyval_file():
    from lhpc.core.config import render_keyval
    from lhpc.core.model import FileParam
    params = [FileParam("call", "CALL", kind="str", default="N0CALL"),
              FileParam("dbg", "DEBUG", kind="flag", default="on")]
    text = render_keyval(params, {"call": "N0CALL-10"}, lambda s: s)
    assert "CALL = N0CALL-10" in text and "DEBUG = 1" in text


def test_meshcore_file_config_exposed(tmp_path):
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))
    names = {p.name for p in svc.config_view("meshcore")["file_params"]}
    assert {"preset", "enable_tx", "node_name"} <= names
    assert not {"txpower", "frequency"} & names                # the radio values are on the daemon panel


def test_secrets_loaded_separately(tmp_path):
    (tmp_path / "config").mkdir()
    secrets_file = tmp_path / "config" / "secrets.toml"
    secrets_file.write_text('[meshcom]\nbridge_password = "x"\n')
    # 0600 is the contract: `lhpc install` writes it that way (install.py), and
    # load_secrets refuses anything group/other-readable.
    secrets_file.chmod(0o600)
    secrets = load_secrets(_paths(tmp_path))
    assert secrets["meshcom"]["bridge_password"] == "x"
    # Secrets never leak into the effective config.
    cfg = load_config(_paths(tmp_path))
    assert "meshcom" not in cfg.values


def test_a_group_readable_secrets_file_is_refused(tmp_path):
    """A 0600 generated config is pointless if the source of the key is world-readable.
    The refusal is typed (ConfigError) so callers turn it into a blocked start rather
    than a traceback."""
    from lhpc.core.config import ConfigError

    (tmp_path / "config").mkdir()
    secrets_file = tmp_path / "config" / "secrets.toml"
    secrets_file.write_text('[meshcom]\nbridge_password = "x"\n')
    for mode in (0o644, 0o640, 0o604):
        secrets_file.chmod(mode)
        with pytest.raises(ConfigError, match="readable beyond its owner"):
            load_secrets(_paths(tmp_path))
    secrets_file.chmod(0o600)
    assert load_secrets(_paths(tmp_path))["meshcom"]["bridge_password"] == "x"


def test_run_param_default_uses_operator_callsign(tmp_path):
    # The Start-page default for an operator-token run-param (graywolf 'call' = '{callsign}')
    # must resolve to the configured operator callsign — matching the Config page — not
    # show the literal placeholder. A SAVED value is used verbatim.
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.config import save_operator_config, save_stack_config
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    save_operator_config(svc._paths, "XX0XXB"); svc._config = None
    assert svc.stack_config("graywolf")["call"] == "XX0XXB"      # default substituted, not '{callsign}'
    # an explicitly saved value is NOT re-substituted
    from stores_fixture import inst_of
    save_stack_config(svc._paths, "graywolf", {"call": "DK0XYZ"}, inst=inst_of(svc, "graywolf"))   # K6: its own file
    assert svc.stack_config("graywolf")["call"] == "DK0XYZ"


def test_run_param_default_empty_when_operator_unset(tmp_path):
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert svc.stack_config("graywolf")["call"] == ""           # no '{callsign}' literal leaks


def test_load_config_ignores_symlinked_local_toml(tmp_path):
    # A symlinked runtime local.toml must never contribute data from outside the root.
    import os
    from lhpc.core.config import load_config
    from lhpc.core.paths import Paths
    (tmp_path / "config").mkdir()
    outside = tmp_path / "evil.toml"; outside.write_text('[operator]\ncallsign = "EVIL"\n')
    os.symlink(outside, tmp_path / "config" / "local.toml")
    cfg = load_config(Paths(runtime_root=tmp_path))
    assert cfg.operator.callsign != "EVIL"          # symlinked-out data never contributes
    assert cfg.diagnostics                          # surfaced as a diagnostic, not a crash


def _seed_stack_toml(paths, stack_id, raw, band="", inst=None):
    from lhpc.core.config import _stack_config_path
    p = _stack_config_path(paths, stack_id, inst)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(raw)
    return p


def test_update_preserves_manual_bool_int_float(tmp_path):
    from lhpc.core.config import update_stack_config, load_stack_config
    paths = _paths(tmp_path)
    _seed_stack_toml(paths, "meshcom", 'my_flag = true\nmy_int = 42\nmy_float = 1.5\n')
    update_stack_config(paths, "meshcom", {"dp_433_CADIDLE": "40"})
    cfg = load_stack_config(paths, "meshcom")
    assert cfg["my_flag"] is True                                         # bool kept
    assert cfg["my_int"] == 42 and type(cfg["my_int"]) is int             # int kept (not bool/str)
    assert cfg["my_float"] == 1.5 and type(cfg["my_float"]) is float      # finite float kept
    assert cfg["dp_433_CADIDLE"] == "40"                                  # daemon param stays str


def test_update_preserves_unrelated_strings_and_other_band(tmp_path):
    from lhpc.core.config import update_stack_config, load_stack_config
    paths = _paths(tmp_path)
    _seed_stack_toml(paths, "voice", 'autostart_x = "on"\nc_foo = "bar"\ndp_868_CADIDLE = "77"\n')
    update_stack_config(paths, "voice", {"dp_433_CADIDLE": "40"})
    cfg = load_stack_config(paths, "voice")
    assert cfg["autostart_x"] == "on" and cfg["c_foo"] == "bar"           # unrelated strings kept
    assert cfg["dp_868_CADIDLE"] == "77" and cfg["dp_433_CADIDLE"] == "40"  # other band kept


def test_update_clear_removes_only_requested_key(tmp_path):
    from lhpc.core.config import update_stack_config, load_stack_config
    paths = _paths(tmp_path)
    _seed_stack_toml(paths, "voice",
                     'my_flag = true\ndp_433_CADIDLE = "40"\ndp_868_CADIDLE = "77"\n')
    update_stack_config(paths, "voice", {"dp_433_CADIDLE": ""})           # "" clears 433 only
    cfg = load_stack_config(paths, "voice")
    assert "dp_433_CADIDLE" not in cfg
    assert cfg["dp_868_CADIDLE"] == "77" and cfg["my_flag"] is True       # everything else kept


@pytest.mark.parametrize("seed", [
    pytest.param('bad = [1, 2]\nkeep = "x"\n', id="list-value"),
    pytest.param('[nested]\nx = 1\n', id="table-value"),
])
def test_update_rejects_non_scalar_value_and_leaves_file_unchanged(tmp_path, seed):
    from lhpc.core.config import update_stack_config, ConfigError
    paths = _paths(tmp_path)
    p = _seed_stack_toml(paths, "meshcom", seed)
    before = p.read_text()
    with pytest.raises(ConfigError):
        update_stack_config(paths, "meshcom", {"dp_433_CADIDLE": "40"})
    assert p.read_text() == before                                       # original untouched


def test_update_rejects_nan_and_inf(tmp_path):
    import pytest
    from lhpc.core.config import update_stack_config, ConfigError
    paths = _paths(tmp_path)
    for raw in ("bad = nan\n", "bad = inf\n", "bad = -inf\n"):
        p = _seed_stack_toml(paths, "meshcom", raw)
        before = p.read_text()
        with pytest.raises(ConfigError):
            update_stack_config(paths, "meshcom", {"dp_433_CADIDLE": "40"})
        assert p.read_text() == before


def test_update_string_only_config_behavior_unchanged(tmp_path):
    from lhpc.core.config import update_stack_config, load_stack_config
    paths = _paths(tmp_path)
    _seed_stack_toml(paths, "kiss", 'radio = "433"\nautostart_x = "on"\n')
    update_stack_config(paths, "kiss", {"dp_433_CADWAIT": "1200"})
    cfg = load_stack_config(paths, "kiss")
    assert cfg == {"radio": "433", "autostart_x": "on", "dp_433_CADWAIT": "1200"}   # all strings


def test_manual_bool_survives_daemon_param_save_end_to_end(tmp_path):
    # The full path: services.save_daemon_params -> update_stack_config keeps a manual bool.
    from lhpc.core.services import ControllerService
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.config import load_stack_config
    from lhpc.core.commands import Instance
    svc = ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))
    _seed_stack_toml(svc._paths, "meshcom", 'operator_ready = true\nretries = 3\n', inst=Instance("r1"))
    assert svc.save_daemon_params("meshcom", rid="r1", values={"CADIDLE": "40"}).ok    # DEC-W384az: meshcom@r1's set
    cfg = load_stack_config(svc._paths, "meshcom", inst=Instance("r1"))
    assert cfg["operator_ready"] is True and cfg["retries"] == 3          # typed values survive
    assert cfg["dp_CADIDLE"] == "40"


def _svc(tmp_path):
    from lhpc.core.services import ControllerService
    from lhpc.core.probes.backends import FakeSystem
    return ControllerService(system=FakeSystem().system, paths=_paths(tmp_path))


def test_daemon_override_survives_save_config(tmp_path):
    from lhpc.core.config import load_stack_config
    from lhpc.core.commands import Instance
    svc = _svc(tmp_path)
    assert svc.save_daemon_params("meshcom", rid="r1", values={"CADIDLE": "40"}).ok
    assert svc.save_config_bundle("meshcom", values={}, inst=Instance("r1", band="433")).ok   # normal save of meshcom@r1
    assert svc.save_config("meshcom", {}).ok
    assert load_stack_config(svc._paths, "meshcom", inst=Instance("r1"))["dp_CADIDLE"] == "40"


def test_daemon_override_survives_save_config_bundle(tmp_path):
    from lhpc.core.config import load_stack_config
    from lhpc.core.commands import Instance
    svc = _svc(tmp_path)
    assert svc.save_daemon_params("meshcom", rid="r1", values={"CADIDLE": "40"}).ok
    assert svc.save_config_bundle("meshcom", values={}, remotes={}, inst=Instance("r1", band="433")).ok
    assert load_stack_config(svc._paths, "meshcom", inst=Instance("r1"))["dp_CADIDLE"] == "40"


def test_daemon_override_survives_public_save_stack_config(tmp_path):
    from lhpc.core.config import load_stack_config
    from stores_fixture import inst_of, own_file
    svc = _svc(tmp_path)
    p = own_file(svc, "daemon")                                    # K6: the save's own file keeps the unrelated key
    p.write_text('dp_433_CADIDLE = "40"\n')
    assert svc.save_stack_config("daemon", {"radio": "868"}).ok       # a normal run param
    stored = load_stack_config(svc._paths, "daemon", inst=inst_of(svc, "daemon"))
    assert stored["radio"] == "868" and stored["dp_433_CADIDLE"] == "40"


def test_daemon_override_survives_normal_reset(tmp_path):
    from lhpc.core.config import load_stack_config
    from stores_fixture import inst_of, own_file
    svc = _svc(tmp_path)
    p = own_file(svc, "daemon")                                   # K6: the reset's instance's own file
    p.write_text('radio = "868"\ndp_433_CADIDLE = "40"\n')
    assert svc.reset_config("daemon").ok
    stored = load_stack_config(svc._paths, "daemon", inst=inst_of(svc, "daemon"))
    assert "radio" not in stored and stored["dp_433_CADIDLE"] == "40"


def test_normal_and_autostart_survive_daemon_save_and_reset(tmp_path):
    from lhpc.core.commands import Instance
    from lhpc.core.config import load_stack_config, _stack_config_path
    svc = _svc(tmp_path)
    p = _stack_config_path(svc._paths, "meshcom", Instance("r1"))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('autostart_meshcom-gps-relay = "on"\nfile_x = "y"\ndp_868_CADIDLE = "77"\n')
    assert svc.save_daemon_params("meshcom", rid="r1", values={"CADIDLE": "40"}).ok
    st = load_stack_config(svc._paths, "meshcom", inst=Instance("r1"))
    assert st["autostart_meshcom-gps-relay"] == "on" and st["file_x"] == "y"
    assert st["dp_868_CADIDLE"] == "77" and st["dp_CADIDLE"] == "40"   # an old key is kept, unread
    assert svc.reset_daemon_params("meshcom", rid="r1").ok
    st = load_stack_config(svc._paths, "meshcom", inst=Instance("r1"))
    assert st["dp_868_CADIDLE"] == "77" and "dp_CADIDLE" not in st     # only the set cleared
    assert st["autostart_meshcom-gps-relay"] == "on"                      # normal untouched


def test_bundle_transaction_failure_preserves_both_files(tmp_path):
    # A stack-file merge that raises (unsupported manual value already in the file) rolls the whole
    # transaction back — local.toml AND the stack file keep their prior bytes.
    svc = _svc(tmp_path)
    local = svc._paths.runtime_root / "config" / "local.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text('[operator]\ncallsign = "N0AAA"\n')
    from stores_fixture import own_file
    sp = own_file(svc, "meshcom")                                     # K6: meshcom@r1's own file
    sp.write_text('bad = [1, 2]\n')                                   # unsupported -> render raises
    local_before, stack_before = local.read_text(), sp.read_text()
    res = svc.save_config_bundle("meshcom", values={}, remotes={"meshcom-bridge": "https://x/y.git"})
    assert not res.ok
    assert local.read_text() == local_before and sp.read_text() == stack_before   # both intact


def test_toml_control_char_and_unicode_round_trip(tmp_path):
    from lhpc.core.config import render_stack_config
    import tomllib
    vals = {"s": "a\tb\nc\r\\\"\x00\x08\x0c\x1f\x7fé中"}
    assert tomllib.loads(render_stack_config("t", vals)) == vals      # exact round-trip


def test_toml_tricky_keys_stay_flat(tmp_path):
    from lhpc.core.config import render_stack_config
    import tomllib
    vals = {"custom.key": "x", "spaced key": "y", "a#b": "z", "bare-_1": "w"}
    back = tomllib.loads(render_stack_config("t", vals))
    assert back == vals and set(back) == set(vals)                    # no nesting/dotting


def test_toml_rejects_control_char_key(tmp_path):
    from lhpc.core.config import render_stack_config, ConfigError
    import pytest
    with pytest.raises(ConfigError):
        render_stack_config("t", {"bad\x01key": "x"})


def test_update_rejects_control_key_leaves_file_unchanged(tmp_path):
    import pytest
    from lhpc.core.config import update_stack_config, ConfigError, _stack_config_path
    paths = _paths(tmp_path)
    p = _stack_config_path(paths, "meshcom")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('keep = "x"\n')
    before = p.read_text()
    with pytest.raises(ConfigError):
        update_stack_config(paths, "meshcom", {"bad\x01k": "v"})
    assert p.read_text() == before


def _svc_config_bundle(tmp_path):
    from lhpc.core.probes.backends import FakeSystem
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _snapshot(tmp_path):
    out = {}
    for p in (tmp_path / "config").rglob("*.toml"):
        out[str(p)] = p.read_text()
    return out


def _seed(svc, tmp_path):
    # A known-good baseline (local.toml + stacks/daemon.toml). `radio=868` is a non-default single
    # band (the daemon `radio` param no longer offers `both`).
    assert svc.set_operator_identity(callsign="XX0XXA").ok
    r = svc.save_config_bundle("daemon", values={"radio": "868"},
                               remotes={"loraham-daemon": "", "radiolib": ""})
    assert r.ok
    return _snapshot(tmp_path)


def test_valid_first_remote_invalid_second_changes_nothing(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    before = _seed(svc, tmp_path)
    r = svc.save_config_bundle("daemon", values={"radio": "433"},
                               remotes={"loraham-daemon": "https://github.com/x/y.git",
                                        "radiolib": "--upload-pack=evil"})
    assert not r.ok
    assert _snapshot(tmp_path) == before          # neither file changed


def test_valid_operator_invalid_stack_setting_changes_nothing(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    before = _seed(svc, tmp_path)
    r = svc.save_config_bundle("daemon", values={"radio": "999"})   # invalid enum
    assert not r.ok and _snapshot(tmp_path) == before


def test_unknown_field_rejected_zero_mutation(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    before = _seed(svc, tmp_path)
    r = svc.save_config_bundle("daemon", values={"radio": "433", "bogus_key": "x"})
    assert not r.ok and any("unknown config field" in d for d in r.details)
    assert _snapshot(tmp_path) == before


def test_failure_after_first_replacement_restores_all(tmp_path, monkeypatch):
    svc = _svc_config_bundle(tmp_path)
    before = _seed(svc, tmp_path)
    # Fail the SECOND target write; the transaction must roll the first back.
    real = cfgmod._atomic_write
    calls = {"n": 0}
    def flaky(paths, path, text, mode=0o644):
        calls["n"] += 1
        # journal write is first; then target writes — fail the 2nd target write.
        if calls["n"] == 3:
            raise OSError("simulated mid-transaction failure")
        return real(paths, path, text, mode)
    with monkeypatch.context() as fault:
        fault.setattr(cfgmod, "_atomic_write", flaky)
        r = svc.save_config_bundle("daemon", values={"radio": "433"},
                                   remotes={"loraham-daemon": "", "radiolib": ""})
        assert not r.ok
    assert _snapshot(tmp_path) == before          # both files restored
    assert not (tmp_path / "state" / "config-txn.json").exists()   # journal cleared


def test_pending_journal_is_recovered_before_next_save(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    _seed(svc, tmp_path)
    from stores_fixture import own_file
    stack_file = own_file(svc, "daemon")                  # K6: the daemon's instance's own file
    # Simulate a crash: tamper a file and leave a journal with its pre-image.
    pre = stack_file.read_text()
    stack_file.write_text("# CORRUPT partial write\n")
    journal = tmp_path / "state" / "config-txn.json"
    journal.parent.mkdir(parents=True, exist_ok=True)
    journal.write_text(json.dumps({"version": 1, "targets": [
        {"kind": "stack", "rel": f"config/stacks/{stack_file.name}", "pre": pre,
         "existed": True, "mode": 0o644}]}))
    # The next bundle must recover (restore pre-image) before applying.
    r = svc.save_config_bundle("daemon", values={"radio": "868"})
    assert r.ok
    assert not journal.exists()
    assert 'radio = "868"' in stack_file.read_text()   # new value applied after recovery


def _write_journal(tmp_path, obj):
    j = tmp_path / "state" / "config-txn.json"
    j.parent.mkdir(parents=True, exist_ok=True)
    j.write_text(obj if isinstance(obj, str) else json.dumps(obj))
    return j


@pytest.mark.parametrize("obj", [
    "{ this is not json",                                            # malformed
    {"targets": [{"path": "/etc/passwd"}]},                          # wrong schema (no version)
    {"version": 1, "targets": [{"kind": "evil", "rel": "config/x"}]},  # unknown kind
    {"version": 1, "targets": [{"kind": "local", "rel": "/etc/passwd"}]},  # absolute
    {"version": 1, "targets": [{"kind": "stack", "rel": "../../etc/x.toml"}]},  # traversal
    {"version": 1, "targets": [                                       # duplicate target
        {"kind": "stack", "rel": "config/stacks/daemon.toml", "existed": False},
        {"kind": "stack", "rel": "config/stacks/daemon.toml", "existed": False}]},
])
def test_malicious_or_malformed_journal_blocks(tmp_path, obj):
    svc = _svc_config_bundle(tmp_path)
    before = _seed(svc, tmp_path)
    _write_journal(tmp_path, obj)
    r = svc.save_config_bundle("daemon", values={"radio": "868"})
    assert not r.ok and any("recovery-required" in d for d in r.details)
    assert (tmp_path / "state" / "config-txn.json").exists()   # journal retained
    assert _snapshot(tmp_path) == before                       # nothing mutated


def test_journal_absolute_target_not_touched(tmp_path):
    # An arbitrary absolute path in the journal must never be written/deleted.
    svc = _svc_config_bundle(tmp_path)
    _seed(svc, tmp_path)
    victim = tmp_path / "victim.txt"
    victim.write_text("DO NOT TOUCH")
    _write_journal(tmp_path, {"version": 1, "targets": [
        {"kind": "local", "rel": str(victim), "existed": False}]})
    r = svc.save_config_bundle("daemon", values={"radio": "868"})
    assert not r.ok
    assert victim.read_text() == "DO NOT TOUCH"                # untouched


def test_rollback_failure_retains_journal_and_blocks_later(tmp_path, monkeypatch):
    svc = _svc_config_bundle(tmp_path)
    _seed(svc, tmp_path)
    real = cfgmod._atomic_write
    from stores_fixture import own_file
    stack_file = str(own_file(svc, "daemon"))             # K6: the daemon's instance's own file
    def fail_stack(paths, path, text, mode=0o644):
        if str(path) == stack_file:        # both the write AND its rollback fail
            raise OSError("simulated disk failure on stack file")
        return real(paths, path, text, mode)
    monkeypatch.setattr(cfgmod, "_atomic_write", fail_stack)
    r = svc.save_config_bundle("daemon", values={"radio": "433"})
    assert not r.ok and any("recovery-required" in d for d in r.details)
    assert (tmp_path / "state" / "config-txn.json").exists()       # journal retained
    # A later mutation must stay blocked until recovery can complete.
    r2 = svc.save_config_bundle("daemon", values={"radio": "868"})
    assert not r2.ok and any("recovery-required" in d for d in r2.details)


def test_symlinked_config_txn_journal_blocks_recovery(tmp_path):
    # A symlinked transaction journal must not be read/followed -> recovery BLOCKS.
    import os
    from lhpc.core import config as cfgmod
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "state").mkdir()
    outside = tmp_path / "evil.json"
    outside.write_text('{"version": 1, "targets": [{"kind": "local", "rel": "x", "pre": "P", "existed": true, "mode": 420}]}')
    os.symlink(outside, cfgmod._txn_journal(paths))     # symlinked journal
    assert cfgmod.recover_config_transaction(paths)[0] is cfgmod.ConfigRecovery.BLOCKED   # blocked, never followed


def test_dangling_internal_journal_symlink_blocks_not_absent(tmp_path):
    # A journal that is a DANGLING symlink (to a nonexistent path INSIDE the root) must
    # NOT read as absent: Path.exists() follows the link and would return None (absent),
    # so recovery uses a no-follow presence check and BLOCKS instead.
    import os
    from lhpc.core import config as cfgmod
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "state").mkdir()
    # target stays inside the root (so _txn_journal/under does not raise) but does NOT exist
    os.symlink(tmp_path / "state" / "ghost.json", cfgmod._txn_journal(paths))
    assert not (tmp_path / "state" / "ghost.json").exists()          # genuinely dangling
    assert cfgmod.recover_config_transaction(paths)[0] is cfgmod.ConfigRecovery.BLOCKED            # BLOCK, not None

    # save_config_bundle must refuse while that journal entry is present.
    svc = _svc_config_bundle(tmp_path)
    r = svc.save_config_bundle("daemon", values={"radio": "868"})
    assert not r.ok and any("recovery-required" in d for d in r.details)


@pytest.mark.parametrize("bad", [{"mode": "rw"}, {"pre": 5}, {"pre": 0}, {"mode": True},
                                 {"pre": None}])
def test_malformed_journal_pre_or_mode_blocks_not_raises(tmp_path, bad):
    # A journal whose pre-image or mode has the wrong type is malformed: it BLOCKS before
    # anything is restored, never escapes as ValueError/AttributeError half-way through.
    import json

    from lhpc.core import config as cfgmod
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "state").mkdir()
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    (tmp_path / "config" / "local.toml").write_text("CURRENT")
    good = {"kind": "local", "rel": "config/local.toml", "pre": "P", "existed": True, "mode": 0o644}
    second = {"kind": "stack", "rel": "config/stacks/x.toml", "pre": "S", "existed": True,
              "mode": 0o644, **bad}
    cfgmod._txn_journal(paths).write_text(json.dumps({"version": 1, "targets": [good, second]}))
    assert cfgmod.recover_config_transaction(paths)[0] is cfgmod.ConfigRecovery.BLOCKED            # BLOCK, no exception
    assert (tmp_path / "config" / "local.toml").read_text() == "CURRENT"   # nothing restored
    assert cfgmod._txn_journal(paths).exists()                       # journal retained


def test_external_journal_symlink_blocks_not_raises(tmp_path):
    # A journal symlink whose target ESCAPES the runtime root makes Paths.under() (via
    # realpath) raise PathContainmentError while locating the journal — recovery must
    # convert that into a clean BLOCK, never an uncaught exception or "absent".
    import os
    from lhpc.core import config as cfgmod
    from lhpc.core.paths import Paths
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "state").mkdir()
    outside = tmp_path.parent / "evil_external_journal.json"        # OUTSIDE the runtime root
    orig = '{"version": 1, "targets": [{"kind": "local", "rel": "config/local.toml", "pre": "P", "existed": true, "mode": 420}]}'
    outside.write_text(orig)
    os.symlink(outside, tmp_path / "state" / "config-txn.json")     # escaping journal symlink
    try:
        assert cfgmod.recover_config_transaction(paths)[0] is cfgmod.ConfigRecovery.BLOCKED       # BLOCK, no exception
        svc = _svc_config_bundle(tmp_path)
        r = svc.save_config_bundle("daemon", values={"radio": "868"})
        assert not r.ok and any("recovery-required" in d for d in r.details)
        assert outside.read_text() == orig                          # external file untouched
    finally:
        outside.unlink(missing_ok=True)


def test_save_config_bundle_refuses_symlinked_local(tmp_path):
    # The bundle's local.toml pre-read must go through the no-follow runtime reader: a
    # symlinked/escaping local.toml is refused (ConfigError -> bundle fails), never read
    # through. Operator change triggers the local.toml read path.
    import os
    svc = _svc_config_bundle(tmp_path)
    _seed(svc, tmp_path)
    local = tmp_path / "config" / "local.toml"
    outside = tmp_path.parent / "evil_local.toml"; outside.write_text("[operator]\ncallsign='X'\n")
    local.unlink()
    os.symlink(outside, local)                                     # symlinked leaf
    try:
        with pytest.raises(ConfigError):
            svc.set_operator_identity(callsign="XX0XXA")     # the authoritative writer
        assert outside.read_text() == "[operator]\ncallsign='X'\n"  # never written through
    finally:
        outside.unlink(missing_ok=True)


def _local(tmp_path):
    return tmp_path / "config" / "local.toml"


def test_local_root_scalars_and_types_survive_bundle_save(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('rootstr = "hi"\nenabled = true\nlimit = 5\nratio = 1.25\n'
                 '"quoted.key" = "q"\n[operator]\ncallsign = "OLD"\n[extra]\nflag = false\nn = 9\n')
    assert svc.set_operator_identity(callsign="XX0XXB").ok
    d = tomllib.loads(p.read_text())
    assert d["rootstr"] == "hi" and d["enabled"] is True and d["limit"] == 5 and d["ratio"] == 1.25
    assert d["quoted.key"] == "q"                              # quoted root key stays literal
    assert d["extra"]["flag"] is False and d["extra"]["n"] == 9   # unrelated table types exact
    assert d["operator"]["callsign"] == "XX0XXB"


def test_local_control_and_multiline_strings_round_trip(tmp_path):
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True); p.write_text("")
    cfgmod._write_local_tables(_svc_config_bundle(tmp_path)._paths, p, {"t": {"s": "a\tb\nc\r\\\"\x00é中"}})
    assert tomllib.loads(p.read_text())["t"]["s"] == "a\tb\nc\r\\\"\x00é中"


@pytest.mark.parametrize("save, table, key, value", [
    (lambda svc: cli_main(["autostart", "off"]) == 0, "boot", "restore", False),
    (lambda svc: svc.set_operator_identity(callsign="XX0XXB").ok, "operator", "callsign", "XX0XXB"),
    (lambda svc: svc.save_config_bundle("meshcom", values={}, remotes={"meshcom-bridge": "https://x/y.git"}).ok,
     "remotes", "meshcom-bridge", "https://x/y.git"),
], ids=["one table", "the callsign", "a repository's address"])
def test_a_save_keeps_the_trusted_signers(tmp_path, monkeypatch, save, table, key, value):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    svc = _svc_config_bundle(tmp_path)
    p = _local(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('notes = []\n[provenance]\ntrusted_signers = [\n  "' + "A" * 40 + '",   # mine\n'
                 """  'say "hi" \\ twice',\n]\n""")
    before = tomllib.loads(p.read_text())
    assert save(svc)
    after = tomllib.loads(p.read_text())
    assert after[table][key] == value and before.items() <= after.items() and len(before["provenance"]["trusted_signers"]) == 2
    assert load_trusted_signers(load_config(_paths(tmp_path)))[0] == ["A" * 40]


@pytest.mark.parametrize("text", [
    "[firewall]\nssh_ports = [22, 2222]\n", "[[firewall.extra_allow]]\nproto = 'tcp'\nport = 8080\n",
    "[firewall]\nopen_ports = [{name = 'SSH', port = '22', proto = 'tcp', from = 'home', on = true}]\n",
    "[[firewall.open_ports]]\nname = 'Web'\nport = '80'\nproto = 'tcp'\nfrom = 'home'\non = false\nnote = 'mine'\n"],
    ids=["numbers", "old rules", "rows on one line", "rows as tables"])
def test_a_save_keeps_a_firewall_list_written_by_hand(tmp_path, text):
    p = _local(tmp_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    before = load_config(_paths(tmp_path))
    assert before.diagnostics == [] and (before.firewall.ssh_ports or before.firewall.extra_allow or before.firewall.open_ports)
    save_operator_config(_paths(tmp_path), callsign="XX0XXB")
    after = load_config(_paths(tmp_path))
    assert after.operator.callsign == "XX0XXB" and after.firewall == before.firewall
    assert tomllib.loads(p.read_text())["firewall"] == tomllib.loads(text)["firewall"]


@pytest.mark.parametrize("bad, named", [
    ('arr = [inf]\n', "arr in config"), ('[t]\narr = ["x", [nan]]\n', "[t] arr in config"),
    ('[[t]]\nx = 2020-01-01\n', "t in config"),
    ('[a.b]\nx = 1\n', "[a.b]"), ('when = 2020-01-01T00:00:00\n', "when in config"),
    ('[t]\nx = inf\n', "[t] x in config")])
def test_local_unsupported_structures_block_and_preserve(tmp_path, bad, named):
    svc = _svc_config_bundle(tmp_path)
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(bad)
    before = p.read_text()
    r = svc.set_operator_identity(callsign="XX0XXB")
    assert not r.ok and p.read_text() == before                # refused, byte-for-byte preserved
    said = "\n".join([r.summary, *r.details])
    assert named in said and "stack" not in said               # it is not a stack's file


def test_operator_and_component_remote_use_safe_renderer(tmp_path):
    # save_operator_config / save_component_remote must preserve unrelated root scalars + types.
    paths = _svc_config_bundle(tmp_path)._paths
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('keepme = 42\nenabled = true\n')
    cfgmod.save_operator_config(paths, "XX0XXB")
    cfgmod.save_component_remote(paths, "loraham-daemon", "https://x/y.git")
    d = tomllib.loads(p.read_text())
    assert d["keepme"] == 42 and d["enabled"] is True          # unrelated root scalars/types kept
    assert d["operator"]["callsign"] == "XX0XXB"
    assert d["remotes"]["loraham-daemon"] == "https://x/y.git"


def test_operator_save_refuses_when_local_has_unsupported(tmp_path):
    paths = _svc_config_bundle(tmp_path)._paths
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('when = 2020-01-01\n'); before = p.read_text()
    with pytest.raises(cfgmod.ConfigError):
        cfgmod.save_operator_config(paths, "XX0XXB")
    assert p.read_text() == before                              # preserved, not mutated


def test_remote_patch_rejects_foreign_component(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[remotes]\n"meshcore-node" = "https://b/mc.git"\n'); before = p.read_text()
    # meshcore-node is NOT a component of meshcom -> reject, zero mutation
    r = svc.save_config_bundle("meshcom", values={}, remotes={"meshcore-node": "https://evil/x.git"})
    assert not r.ok and p.read_text() == before


def test_remote_patch_own_component_preserves_others(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[remotes]\n"meshcore-node" = "https://b/mc.git"\n')
    assert svc.save_config_bundle("meshcom", values={},
                                  remotes={"meshcom-bridge": "https://c/br.git"}).ok
    rem = tomllib.loads(p.read_text())["remotes"]
    assert rem["meshcom-bridge"] == "https://c/br.git" and rem["meshcore-node"] == "https://b/mc.git"


def test_remote_clear_own_preserves_other_components(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[remotes]\n"meshcom-bridge" = "https://c/br.git"\n"meshcore-node" = "https://b/mc.git"\n')
    assert svc.save_config_bundle("meshcom", values={}, remotes={"meshcom-bridge": ""}).ok
    rem = tomllib.loads(p.read_text())["remotes"]
    assert "meshcom-bridge" not in rem and rem["meshcore-node"] == "https://b/mc.git"


def test_save_operator_config_patches_and_preserves_extra_keys(tmp_path):
    from lhpc.core import config as cfg
    paths = _svc_config_bundle(tmp_path)._paths
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('rootn = 3\n[operator]\ncallsign = "OLD"\nlegacy = "AA00"\n'
                 'note = "portable profile"\nenabled = true\ncount = 5\n[extra]\nx = 1\n')
    cfg.save_operator_config(paths, "XX0XXA")
    d = tomllib.loads(p.read_text())
    assert d["operator"]["callsign"] == "XX0XXA"
    assert d["operator"]["legacy"] == "AA00"                   # an unrelated [operator] scalar is left untouched
    assert d["operator"]["note"] == "portable profile"        # extra string preserved
    assert d["operator"]["enabled"] is True and d["operator"]["count"] == 5   # bool/int types kept
    assert d["rootn"] == 3 and d["extra"]["x"] == 1            # unrelated root scalar + table kept


def test_bundle_operator_update_preserves_extra_operator_keys(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[operator]\ncallsign = "OLD"\nlegacy = "AA00"\nnote = "keep"\nflag = false\n')
    assert svc.set_operator_identity(callsign="XX0XXB").ok
    op = tomllib.loads(p.read_text())["operator"]
    assert op["callsign"] == "XX0XXB" and op["note"] == "keep" and op["flag"] is False
    assert op["legacy"] == "AA00"                               # an unrelated [operator] scalar is left untouched


def test_scalar_operator_shape_rejects_operator_save(tmp_path):
    from lhpc.core import config as cfg
    paths = _svc_config_bundle(tmp_path)._paths
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('operator = "manual text"\n'); before = p.read_text()
    with pytest.raises(cfg.ConfigError):
        cfg.save_operator_config(paths, "XX0XXA")
    assert p.read_text() == before                            # byte-for-byte preserved


def test_scalar_remotes_shape_rejects_bundle_remote_save(tmp_path):
    svc = _svc_config_bundle(tmp_path)
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('remotes = "not a table"\n'); before = p.read_text()
    with pytest.raises(ConfigError, match=r"\[remotes\] is not a table"):
        svc.save_config_bundle("meshcom", values={}, remotes={"meshcom-bridge": "https://c/br.git"})
    assert p.read_text() == before


def test_scalar_remotes_via_component_remote_is_controlled_failure(tmp_path):
    # No raw ValueError/TypeError from dict("string") — the refusal that names the file and the table, file intact.
    svc = _svc_config_bundle(tmp_path)
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('remotes = "x"\n'); before = p.read_text()
    with pytest.raises(ConfigError, match=r"\[remotes\] is not a table"):
        svc.save_component_remote("loraham-daemon", "https://x/y.git")
    assert p.read_text() == before


def test_component_remote_set_and_clear_preserve_others(tmp_path):
    from lhpc.core import config as cfg
    paths = _svc_config_bundle(tmp_path)._paths
    p = _local(tmp_path); p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('[remotes]\n"meshcore-node" = "https://b/mc.git"\n')
    cfg.save_component_remote(paths, "loraham-daemon", "https://x/y.git")
    rem = tomllib.loads(p.read_text())["remotes"]
    assert rem["loraham-daemon"] == "https://x/y.git" and rem["meshcore-node"] == "https://b/mc.git"
    cfg.save_component_remote(paths, "loraham-daemon", "")     # clear
    rem = tomllib.loads(p.read_text())["remotes"]
    assert "loraham-daemon" not in rem and rem["meshcore-node"] == "https://b/mc.git"


@pytest.mark.wallclock("no clock seam in lhpc.core.config: _config_flock imports time inside itself; a real 0.5 s "
                       "timeout, and the 3 s bound tells bounded from wedged")
def test_the_config_lock_wait_is_bounded(tmp_path):
    # A held exclusive config lock must make a second acquire fail fast with
    # ConfigLockBusy, not block forever (which would wedge the fixed web thread pool).
    import threading, time
    from lhpc.core import config as cfg
    from lhpc.core.paths import Paths
    (tmp_path / "config").mkdir()
    paths = Paths(runtime_root=tmp_path)
    held, release = threading.Event(), threading.Event()
    def holder():
        with cfg.config_lock(paths):
            held.set(); release.wait(10)
    threading.Thread(target=holder, daemon=True).start()
    assert held.wait(5)
    t0 = time.monotonic()
    try:
        with cfg.config_lock(paths, timeout=0.5):
            assert False, "should not have acquired"
    except cfg.ConfigLockBusy:
        pass
    assert time.monotonic() - t0 < 3.0                # bounded, not wedged
    assert isinstance(cfg.ConfigLockBusy("x"), cfg.ConfigError)   # caught by existing handlers
    release.set()


def _busy_error(tmp_path, lease_pid=None, ident=None):
    """The ConfigLockBusy a save meets while another thread holds the config lock, with an auto-install lease naming
    `lease_pid` (None: no lease) and `ident` (default: that pid's own identity now)."""
    from lhpc.core import auto_install, procident
    (tmp_path / "config").mkdir()
    (tmp_path / "state").mkdir()
    paths = Paths(runtime_root=tmp_path)
    if lease_pid is not None:
        ident = ident or procident.proc_identity(lease_pid) or {"starttime": 1, "pgid": 1, "sid": 1,
                                                                "exec": "/bin/false", "argv_fp": "x", "argv_len": 1}
        assert auto_install.write_lease(paths, "a" * 32, lease_pid, ident, ["daemon"], ["src/x"])
    held, release = threading.Event(), threading.Event()

    def holder():
        with config_lock(paths):
            held.set()
            release.wait(10)
    t = threading.Thread(target=holder, daemon=True)
    t.start()
    try:
        assert held.wait(5)
        with pytest.raises(ConfigLockBusy) as ei:
            with config_lock(paths, timeout=0):
                pass
        return ei.value
    finally:
        release.set()
        t.join(5)


def test_a_busy_config_lock_names_a_running_install(tmp_path):
    # The install's own lease with a live pid (this test's): the busy error says why, with no "try again" advice
    # (an install holds the lock for its whole run).
    exc = _busy_error(tmp_path, os.getpid())
    assert str(exc) == "an install is running — settings and hardware changes are refused until it ends"
    assert exc.reason == "install-running"


def _reaped_pid():
    import subprocess
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


@pytest.mark.parametrize("lease", ["none", "dead pid", "reused pid"])
def test_a_busy_config_lock_claims_no_install_without_a_live_lease(tmp_path, lease):
    # No lease, a crashed run's lease (its pid reaped), or a lease whose pid now belongs to another process (a live
    # pid with an earlier start time): another holder has the lock, so the generic text stays.
    from lhpc.core import procident
    if lease == "reused pid":
        exc = _busy_error(tmp_path, os.getpid(), ident={**procident.proc_identity(os.getpid()), "starttime": 1})
    else:
        exc = _busy_error(tmp_path, None if lease == "none" else _reaped_pid())
    assert str(exc) == "config is busy — a long-running operation holds it; try again shortly"
    assert exc.reason == ""


def test_deeply_nested_toml_is_reported_as_a_diagnostic_not_a_crash(tmp_path):
    # Pathologically deep inline-table nesting -> ConfigError, never RecursionError.
    from lhpc.core import config as cfg
    from lhpc.core.paths import Paths
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "local.toml").write_text("a = " + "{x = " * 3000 + "1" + "}" * 3000)
    paths = Paths(runtime_root=tmp_path)
    cfgobj = cfg.load_config(paths)                   # must not raise RecursionError
    assert cfgobj.diagnostics                         # surfaced as a diagnostic


def _svc_config_containment(tmp_path):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _comp():
    return Component(id="x", name="x", kind=ComponentKind.SERVICE,
                     source=SourceSpec(path="src/app"),
                     config_file=FileConfig(path="conf/app.toml", fmt="keyval", params=()))


def test_runtime_destination_policy(tmp_path):
    dest = _svc_config_containment(tmp_path)._resolve_config_dest(_comp(), "{runtime}/config/files/x.conf")
    assert dest.status == "ok" and dest.policy == "runtime"


def test_relative_source_destination_policy(tmp_path):
    dest = _svc_config_containment(tmp_path)._resolve_config_dest(_comp(), "conf/x.conf")
    assert dest.status == "ok" and dest.policy == "source"


def test_arbitrary_absolute_rejected(tmp_path):
    for raw in ("/etc/passwd", "{home}/x", "../../escape/x.conf"):
        dest = _svc_config_containment(tmp_path)._resolve_config_dest(_comp(), raw)
        assert dest.status == "failed" and dest.policy == "reject"


def test_source_config_through_symlinked_parent_rejected(tmp_path):
    svc = _svc_config_containment(tmp_path)
    src = tmp_path / "src" / "app"; src.mkdir(parents=True)
    outside = tmp_path / "outside"; outside.mkdir()
    os.symlink(outside, src / "conf")               # parent symlink escapes source root
    with pytest.raises(PathContainmentError):
        svc._write_source_config(_comp(), src / "conf" / "app.toml", "data")
    assert not (outside / "app.toml").exists()


def test_runtime_config_through_symlinked_parent_rejected(tmp_path):
    rt = tmp_path / "rt"; rt.mkdir()
    svc = _svc_config_containment(rt)
    (rt / "config").mkdir()
    outside = tmp_path / "outside"; outside.mkdir()       # OUTSIDE the runtime root (rt)
    os.symlink(outside, rt / "config" / "files")          # symlink escapes runtime root
    dest = svc._resolve_config_dest(_comp(), "{runtime}/config/files/x.conf")
    assert dest.status == "failed" and "escapes" in dest.detail


def test_base_file_escape_rejected_at_manifest_parse(tmp_path):
    from lhpc.core.manifest import _parse_file_config, ManifestError
    with pytest.raises(ManifestError):
        _parse_file_config({"path": "conf/x.toml", "fmt": "toml-update", "base": "/etc/hosts"})


def test_normal_runtime_config_writes(tmp_path):
    svc = _svc_config_containment(tmp_path)
    res = svc.write_config_files("voice")           # {runtime}/config/files/... (shipped)
    assert any(w.status == "written" and "/config/files/" in w.path for w in res)


def test_nested_symlink_escape_creates_nothing(tmp_path):
    # source/conf -> outside ; config output conf/newdir/app.toml must create NEITHER
    # outside/newdir NOR a config file (containment proven before any mkdir).
    svc = _svc_config_containment(tmp_path)
    src = tmp_path / "src" / "app"; src.mkdir(parents=True)
    outside = tmp_path / "outside"; outside.mkdir()
    os.symlink(outside, src / "conf")                 # source/conf -> outside
    with pytest.raises(PathContainmentError):
        svc._write_source_config(_comp(), "conf/newdir/app.toml", "data=1")
    assert not (outside / "newdir").exists()          # no dir created through the symlink
    assert not any(outside.rglob("*.toml"))           # no config file created


def test_intermediate_dirs_created_safely(tmp_path):
    # A legitimate nested relative path creates real intermediate dirs under the source.
    svc = _svc_config_containment(tmp_path)
    (tmp_path / "src" / "app").mkdir(parents=True)
    svc._write_source_config(_comp(), "a/b/app.toml", "data=1")
    leaf = tmp_path / "src" / "app" / "a" / "b" / "app.toml"
    assert leaf.read_text() == "data=1"
    assert (tmp_path / "src" / "app" / "a").is_dir() and not (tmp_path / "src" / "app" / "a").is_symlink()


def test_descriptor_walk_refuses_swapped_symlink_component(tmp_path):
    # A multi-level path where an intermediate dir is a symlink (as a swap-after-check
    # would produce) must be refused at the syscall — nothing created in the target.
    svc = _svc_config_containment(tmp_path)
    src = tmp_path / "src" / "app"; src.mkdir(parents=True)
    outside = tmp_path / "outside"; outside.mkdir()
    os.symlink(outside, src / "a")                  # intermediate component is a symlink
    with pytest.raises(PathContainmentError):
        svc._write_source_config(_comp(), "a/b/c.toml", "x")
    assert not (outside / "b").exists()             # never descended through the symlink


def test_descriptor_walk_refuses_symlink_leaf(tmp_path):
    svc = _svc_config_containment(tmp_path)
    src = tmp_path / "src" / "app"; src.mkdir(parents=True)
    outside = tmp_path / "secret.toml"; outside.write_text("orig")
    os.symlink(outside, src / "app.toml")           # leaf is a symlink
    # The write now routes through runtime_fs.atomic_write, which refuses a symlink leaf
    # with the typed PathContainmentError (was a bare OSError from the hand-rolled writer).
    from lhpc.core.paths import PathContainmentError
    with pytest.raises((OSError, PathContainmentError)):
        svc._write_source_config(_comp(), "app.toml", "x")
    assert outside.read_text() == "orig"            # not clobbered through the link


def test_source_base_read_refuses_symlink_leaf(tmp_path):
    svc = _svc_config_containment(tmp_path)
    src = tmp_path / "src" / "app"; src.mkdir(parents=True)
    outside = tmp_path / "secret"; outside.write_text("SECRET")
    os.symlink(outside, src / "base.toml")          # base file swapped to a symlink
    with pytest.raises(OSError):
        svc._read_source_base(_comp(), "base.toml")


def test_source_base_read_refuses_symlinked_parent(tmp_path):
    svc = _svc_config_containment(tmp_path)
    src = tmp_path / "src" / "app"; src.mkdir(parents=True)
    outside = tmp_path / "outside"; outside.mkdir(); (outside / "base.toml").write_text("X")
    os.symlink(outside, src / "sub")                # parent swapped to a symlink
    with pytest.raises(PathContainmentError):
        svc._read_source_base(_comp(), "sub/base.toml")


def test_source_base_read_reads_real_file(tmp_path):
    svc = _svc_config_containment(tmp_path)
    src = tmp_path / "src" / "app"; src.mkdir(parents=True)
    (src / "base.toml").write_text("k = 1\n")
    assert svc._read_source_base(_comp(), "base.toml") == "k = 1\n"


def test_stack_config_path_escaping_stacks_dir_raises_validationerror(tmp_path):
    # F-9: config/stacks/ swapped to a symlink pointing OUTSIDE the runtime root is refused by the
    # house no-follow containment (paths.under) and surfaced as the ValidationError the service layer
    # already catches — a bare PathContainmentError would escape callers as a 500.
    from lhpc.core import config
    from lhpc.core.validators import ValidationError
    rt = tmp_path / "rt"; (rt / "config").mkdir(parents=True)
    outside = tmp_path / "outside"; outside.mkdir()
    os.symlink(outside, rt / "config" / "stacks")           # stacks/ escapes the runtime root
    paths = Paths(runtime_root=rt)
    with pytest.raises(ValidationError):
        config._stack_config_path(paths, "voice")
    with pytest.raises(ValidationError):                    # public entry routes through the same helper
        config.load_stack_config(paths, "voice")


def _write_malformed(paths, stack_id, band=""):
    # K6: the file the service reads for this stack and band: its band's instance's own <sid>@<rid>.toml
    from lhpc.core import instances
    svc = ControllerService(system=FakeSystem().system, paths=paths)
    p = _stack_config_path(paths, stack_id, instances.store_inst(svc, stack_id, band))
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("this is not = valid toml [[[\n")
    return p


def _svc_config_failclosed(tmp_path):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=Path(tmp_path)))


def test_absent_stack_config_is_defaults(tmp_path):
    assert load_stack_config(Paths(runtime_root=tmp_path), "daemon") == {}


def test_malformed_stack_config_raises_and_is_preserved(tmp_path):
    paths = Paths(runtime_root=tmp_path)
    from stores_fixture import inst_of
    bad = _write_malformed(paths, "daemon")
    with pytest.raises(ConfigError):
        load_stack_config(paths, "daemon", inst=inst_of(ControllerService(system=FakeSystem().system, paths=paths),
                                                         "daemon"))
    assert bad.read_text() == "this is not = valid toml [[[\n"     # left untouched for diagnosis


def test_stack_config_funnel_fails_closed(tmp_path):
    svc = _svc_config_failclosed(tmp_path)
    _write_malformed(svc._paths, "daemon")
    with pytest.raises(ConfigError):
        svc.stack_config("daemon")


def test_config_view_fails_closed(tmp_path):
    svc = _svc_config_failclosed(tmp_path)
    _write_malformed(svc._paths, "kiss")
    with pytest.raises(ConfigError):
        svc.config_view("kiss")


def test_cli_config_reports_typed_failure_without_side_effects(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LHPC_RUNTIME_ROOT", str(tmp_path))
    from lhpc.adapters.cli import main as cli
    cli.main(["bootstrap", "--yes"]); capsys.readouterr()
    paths = Paths(runtime_root=tmp_path)
    bad = [_write_malformed(paths, "kiss", b) for b in ("", "868", "433")]
    rc = cli.main(["config", "kiss@r1", "list"])         # reads stored values through the funnel (G4-web: an instance)
    err = capsys.readouterr().err
    assert rc == 1
    assert "malformed" in err.lower() or "unreadable" in err.lower()
    assert all(p.exists() for p in bad)                  # no side effects; files preserved


def test_web_returns_409_on_malformed_config(tmp_path):
    from lhpc.adapters.web.app import create_app
    svc = _svc_config_failclosed(tmp_path)
    _write_malformed(svc._paths, "daemon")
    app = create_app(service_factory=lambda: svc)
    app.config["SESSION_COOKIE_SECURE"] = False
    c = app.test_client()
    # A page that reads the daemon's stored config must 409, not 200-with-defaults and not 500.
    r = c.get("/stacks/daemon/body")
    assert r.status_code == 409
    assert b"Traceback" not in r.data and b"this is not" not in r.data   # no traceback, no echo


def test_stack_config_write_is_atomic_and_no_temp_left(tmp_path):
    p = save_stack_config(Paths(runtime_root=tmp_path), "kiss", {"a": "1"}, "868")
    assert p.exists() and p.read_text().strip().endswith('a = "1"')
    # no leftover temp file in the directory (the writer's temp is `.<name>.tmp-<pid>-<hex>`)
    assert [f.name for f in p.parent.iterdir()] == [p.name]


def test_local_config_is_mode_0600(tmp_path):
    p = save_operator_config(Paths(runtime_root=tmp_path), "N0CALL")
    assert oct(p.stat().st_mode & 0o777) == "0o600"


def test_stack_config_is_mode_0644(tmp_path):
    p = save_stack_config(Paths(runtime_root=tmp_path), "kiss", {"a": "1"}, "868")
    assert oct(p.stat().st_mode & 0o777) == "0o644"


def test_malformed_local_config_is_a_diagnostic_not_a_crash(tmp_path):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "local.toml").write_text("this = is = not valid toml [[[")
    cfg = load_config(Paths(runtime_root=tmp_path))     # must NOT raise
    assert cfg.diagnostics and "malformed" in cfg.diagnostics[0]
    assert cfg.operator.callsign == ""                  # fell back to defaults


def test_atomic_write_replaces_without_partial(tmp_path):
    paths = Paths(runtime_root=tmp_path)
    target = tmp_path / "x.txt"
    _atomic_write(paths, target, "first")
    _atomic_write(paths, target, "second")
    assert target.read_text() == "second"


def test_config_lock_serializes_without_deadlock(tmp_path):
    paths = Paths(runtime_root=tmp_path)
    with config_lock(paths):
        pass
    with config_lock(paths):     # a second acquisition after release must not block
        pass


def test_runtime_config_write_goes_through_runtime_fs(tmp_path, monkeypatch):
    # config._atomic_write must delegate to runtime_fs.atomic_write (containment + fsync).
    from lhpc.core import config as cfgmod, runtime_fs
    seen = {}
    real = runtime_fs.atomic_write
    def spy(paths, path, text, mode=0o644):
        seen["called"] = str(path)
        return real(paths, path, text, mode)
    monkeypatch.setattr(runtime_fs, "atomic_write", spy)
    paths = Paths(runtime_root=tmp_path)
    cfgmod.save_operator_config(paths, "N0CALL")
    assert seen.get("called", "").endswith("config/local.toml")


def test_save_operator_config_refuses_symlinked_local(tmp_path):
    import os
    from lhpc.core import config as cfgmod
    from lhpc.core.paths import PathContainmentError
    (tmp_path / "config").mkdir(parents=True)
    outside = tmp_path / "evil.toml"; outside.write_text("")
    os.symlink(outside, tmp_path / "config" / "local.toml")     # symlinked leaf
    paths = Paths(runtime_root=tmp_path)
    # A symlinked runtime config is refused at the no-follow READ (ConfigError) before any
    # write, OR at the no-follow write — either way it is never followed/written through.
    with pytest.raises((OSError, PathContainmentError, cfgmod.ConfigError)):
        cfgmod.save_operator_config(paths, "N0CALL")
    assert outside.read_text() == ""                            # never written through


def test_reset_config_gates_use_gps_on_running_consumers(tmp_path, monkeypatch):
    # Clearing use_gps is a GPS change and takes the same liveness gate as a Settings save.
    from lhpc.core.services import ControllerService
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core import config as cfgmod
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    p = stores_fixture.own_file(svc, "reticulum")      # K6: the instance's own switch
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('use_gps = "off"\n')                   # differs from the default (on)
    monkeypatch.setattr(ControllerService, "gps_liveness_blockers",
                        lambda self, ids, snap=None, require_enabled=False: ["reticulum-node"])
    r = svc.reset_config("reticulum")
    assert not r.ok and "use_gps" in r.summary and "reticulum-node" in r.summary
    assert cfgmod.load_stack_config(svc._paths, "reticulum", inst=stores_fixture.inst_of(svc, "reticulum"))["use_gps"] == "off"   # untouched
    monkeypatch.setattr(ControllerService, "gps_liveness_blockers",
                        lambda self, ids, snap=None, require_enabled=False: [])
    assert svc.reset_config("reticulum").ok
    assert "use_gps" not in cfgmod.load_stack_config(svc._paths, "reticulum", inst=stores_fixture.inst_of(svc, "reticulum"))


def test_reset_config_rechecks_use_gps_under_the_config_lock(tmp_path, monkeypatch):
    # The use_gps value a reset acts on is the one read UNDER the config lock: a save that
    # commits `use_gps = "off"` while the reset waits for the lock is seen, and with GPS in use
    # the reset is refused instead of turning GPS back on under the running consumer.
    from contextlib import contextmanager
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    p = stores_fixture.own_file(svc, "reticulum")      # K6: the instance's own switch
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('use_gps = "on"\n')                    # the default: no GPS change yet
    events: list = []
    real_lock, real_load = cfgmod.config_lock, cfgmod._load_runtime_toml

    @contextmanager
    def racing_lock(paths, *a, **kw):
        if "lock" not in events:
            p.write_text('use_gps = "off"\n')            # the concurrent save, committed first
        with real_lock(paths, *a, **kw):
            events.append("lock")
            try:
                yield
            finally:
                events.append("unlock")

    def recording_load(paths, path, *a, **kw):
        data = real_load(paths, path, *a, **kw)
        if path == p:
            events.append(("read", data.get("use_gps")))
        return data

    def blockers(self, ids, snap=None, require_enabled=False):
        events.append("gate")
        return ["reticulum-node"]
    monkeypatch.setattr(cfgmod, "config_lock", racing_lock)
    monkeypatch.setattr(cfgmod, "_load_runtime_toml", recording_load)
    monkeypatch.setattr(ControllerService, "gps_liveness_blockers", blockers)
    r = svc.reset_config("reticulum")
    assert not r.ok and "use_gps" in r.summary and "reticulum-node" in r.summary
    assert cfgmod.load_stack_config(svc._paths, "reticulum", inst=stores_fixture.inst_of(svc, "reticulum"))["use_gps"] == "off"   # untouched
    gate = events.index("gate")
    lock = max(i for i, e in enumerate(events[:gate]) if e == "lock")
    assert "unlock" not in events[lock:gate]                       # the gate ran in the lock
    assert ("read", "off") in events[lock:gate]                    # on the value read in it


def test_reset_config_preserves_daemon_profile_and_unrelated(tmp_path):
    # reset_config owns ONLY normal Config-page keys (run/file/autostart). Daemon-profile dp_*
    # overrides and unrelated manual scalars are PRESERVED (removed via the locked safe merge).
    from lhpc.core.services import ControllerService
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core import config as cfgmod
    from stores_fixture import inst_of, own_file
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    p = own_file(svc, "daemon")                                   # K6: the reset's instance's own file
    p.write_text('radio = "868"\ndp_433_CADIDLE = "40"\nmanual = 7\n')   # normal + dp_ + unrelated
    assert svc.reset_config("daemon").ok
    stored = cfgmod.load_stack_config(svc._paths, "daemon", inst=inst_of(svc, "daemon"))
    assert "radio" not in stored                    # normal run-param reset to default
    assert stored["dp_433_CADIDLE"] == "40"          # daemon-profile override preserved
    assert stored["manual"] == 7                     # unrelated manual scalar preserved


def _svc_config_stable(tmp_path):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    svc.bootstrap(apply=True)
    return svc


def test_exclusive_guard_holds_and_save_reuses_it(tmp_path):
    svc = _svc_config_stable(tmp_path)
    assert not svc._holds_config_exclusive()
    with svc._config_stable(exclusive=True):
        assert svc._holds_config_exclusive()
        # A config write INSIDE the exclusive boundary uses the module-private locked path — it must
        # succeed, NOT fail "config busy" by contending on a second descriptor. (`port`, a plain
        # run-param — NOT the HMAC-managed `password_file`, which generic config rejects.)
        r = svc.save_config_bundle("meshcom", values={"port": "7100"})
        assert r.ok, r.details
    assert not svc._holds_config_exclusive()                 # cleared on exit


def test_nested_modes_never_convert_the_outer(tmp_path):
    svc = _svc_config_stable(tmp_path)
    with svc._config_stable(exclusive=True):
        with svc._config_stable():                           # SHARED under EXCLUSIVE — depth-only, allowed
            assert svc._holds_config_exclusive()             # outer mode UNCHANGED
        with svc._config_stable(exclusive=True):             # EXCLUSIVE under EXCLUSIVE — allowed
            assert svc._holds_config_exclusive()
        assert svc._holds_config_exclusive()
    # EXCLUSIVE beneath a SHARED guard is REJECTED (never a SH→EX conversion)
    with svc._config_stable():
        assert not svc._holds_config_exclusive()
        with pytest.raises(RuntimeError):
            with svc._config_stable(exclusive=True):
                pass


def test_state_cleared_on_exceptional_exit(tmp_path):
    svc = _svc_config_stable(tmp_path)
    with pytest.raises(ValueError):
        with svc._config_stable(exclusive=True):
            raise ValueError("boom")
    assert not svc._holds_config_exclusive()
    st = svc._cfg_stable_state
    assert getattr(st, "depth", 0) == 0 and getattr(st, "fh", None) is None


def test_another_writer_blocked_throughout_the_exclusive_boundary(tmp_path):
    # While the exclusive guard is held, an independent config writer (a fresh descriptor requesting
    # LOCK_EX) is blocked for the WHOLE boundary — proving there is no temporary unlock/conversion window.
    svc = _svc_config_stable(tmp_path)
    outcome = []

    def other_writer():
        try:
            with config_lock(svc._paths, timeout=0.3):       # bounded → busy while EX is held
                outcome.append("acquired")
        except ConfigLockBusy:
            outcome.append("busy")

    with svc._config_stable(exclusive=True):
        t = threading.Thread(target=other_writer)
        t.start()
        t.join()
    assert outcome == ["busy"]                               # blocked throughout, never acquired
    # released after the boundary: a writer now succeeds
    with config_lock(svc._paths, timeout=1.0):
        pass


def test_save_under_shared_guard_takes_the_normal_path(tmp_path):
    # Under a SHARED guard `_holds_config_exclusive()` is False, so save acquires the lock normally (it must
    # NOT take the locked-bypass path, which is asserted-guarded to the exclusive mode).
    svc = _svc_config_stable(tmp_path)
    with svc._config_stable():
        assert not svc._holds_config_exclusive()


# --- the stability guard: saved config stays STABLE across an applied start/restart ---------

def _guard_svc(tmp_path):
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def _exclusive_available(paths) -> bool:
    """True iff the EXCLUSIVE config lock is free (a config SAVE could proceed right now). False
    means a start/restart holds the SHARED stability guard and a save would BLOCK."""
    import fcntl
    from lhpc.core import runtime_fs
    fh = runtime_fs.open_lock(paths, paths.under("config", ".lock"))
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fh, fcntl.LOCK_UN)
        return True
    except OSError:
        return False
    finally:
        fh.close()


def test_config_guard_held_across_applied_start(tmp_path, monkeypatch, set_call):
    svc = _guard_svc(tmp_path)
    set_call(svc)                                                  # valid persisted call
    assert _exclusive_available(svc._paths) is True               # free before the start
    seen = {}
    def spy(*a, **k):
        seen["exclusive"] = _exclusive_available(svc._paths)       # inside the start (after identity)
        seen["call"] = svc.stack_config("graywolf").get("call")
        raise LifecycleSeam()
    monkeypatch.setattr(svc, "_ensure_daemon", spy)
    with pytest.raises(LifecycleSeam):
        svc.start("graywolf", apply=True)
    assert seen["exclusive"] is False                             # a save would BLOCK mid-start
    assert seen["call"] == "XX0XXA"                               # config read is the stable snapshot
    assert _exclusive_available(svc._paths) is True               # released afterwards


@pytest.mark.slow
def test_direct_start_impl_and_restart_impl_hold_config_guard(tmp_path, monkeypatch, set_call):
    from lhpc.core.services import ActionResult
    svc = _guard_svc(tmp_path)
    set_call(svc)
    held = {}
    def spy(*a, **k):
        held["v"] = _exclusive_available(svc._paths)
        raise LifecycleSeam()
    monkeypatch.setattr(svc, "_ensure_daemon", spy)
    with pytest.raises(LifecycleSeam):
        svc._start_impl("graywolf", apply=True)                     # DIRECT internal call
    assert held["v"] is False                                    # guard held — cannot be bypassed
    monkeypatch.setattr(svc, "stop", lambda *a, **k: ActionResult(True, "stopped"))
    held.clear()
    with pytest.raises(LifecycleSeam):
        svc._restart_impl("graywolf", apply=True)                   # DIRECT internal restart
    assert held["v"] is False


def test_competing_save_blocks_until_start_completes_then_succeeds(tmp_path, monkeypatch, set_call):
    svc = _guard_svc(tmp_path)
    set_call(svc)
    refused = observe_refused_writes(monkeypatch)
    done = threading.Event()
    def spy(*a, **k):
        threading.Thread(target=lambda: (svc.save_config_bundle("graywolf", values={"call": "DJ0XYZ"}),
                                         done.set())).start()
        assert refused.wait(5), "the competing save never met the guard"
        assert not done.is_set()                                 # competing save BLOCKED during start
        assert svc.stack_config("graywolf").get("call") == "XX0XXA" # generation would read the stable value
        raise LifecycleSeam()
    monkeypatch.setattr(svc, "_ensure_daemon", spy)
    with pytest.raises(LifecycleSeam):
        svc.start("graywolf", apply=True)
    done.wait(3)                                                  # after the guard released, save runs
    assert done.is_set() and svc.stack_config("graywolf").get("call") == "DJ0XYZ"
    assert not refused.unserved                                   # it went on with the lock, not without it


@pytest.mark.slow
def test_restart_reads_the_stable_call_while_a_competing_save_waits(tmp_path, monkeypatch):
    from lhpc.core.services import ActionResult
    svc = _guard_svc(tmp_path)
    assert svc.save_config_bundle("graywolf", values={"call": "XX0XXA-5"}).ok  # valid persisted call
    refused = observe_refused_writes(monkeypatch)
    stops = []
    monkeypatch.setattr(svc, "stop",
                        lambda *a, **k: (stops.append(1), ActionResult(True, "stopped"))[1])
    saved, results = threading.Event(), []
    def spy(*a, **k):
        # a competing save of another call must be BLOCKED for the whole restart, so the restart's start
        # still sees the call its stop saw.
        threading.Thread(target=lambda: (results.append(svc.save_config_bundle("graywolf", values={"call": "XX0XXB-5"})),
                                         saved.set())).start()
        assert refused.wait(5), "the competing save never met the guard"
        assert not saved.is_set()
        assert svc.stack_config("graywolf").get("call") == "XX0XXA-5"
        raise LifecycleSeam()
    monkeypatch.setattr(svc, "_ensure_daemon", spy)
    with pytest.raises(LifecycleSeam):
        svc.restart("graywolf", apply=True)
    assert stops == [1]                                           # stopped ONCE (reached the start)
    saved.wait(3)
    assert saved.is_set() and results[0].ok, results              # the save applied only AFTER the restart
    assert svc.stack_config("graywolf").get("call") == "XX0XXB-5"
    assert not refused.unserved                                  # it went on with the lock, not without it


def _svc_config_typed(tmp_path):
    return ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))


def test_saved_operator_is_visible_immediately(tmp_path):
    svc = _svc_config_typed(tmp_path)
    assert svc.config().operator.callsign == ""            # primes the cache
    r = svc.set_operator_identity(callsign="XX0XXA")
    assert r.ok
    assert svc.config().operator.callsign == "XX0XXA"      # NOT the stale cache


def test_saved_remote_is_visible_immediately(tmp_path):
    svc = _svc_config_typed(tmp_path)
    _ = svc.config()                                       # prime cache
    r = svc.save_component_remote("loraham-daemon", "https://github.com/x/y.git")
    assert r.ok
    assert svc.config().remotes.get("loraham-daemon") == "https://github.com/x/y.git"


def test_reset_config_reloads_fresh(tmp_path):
    svc = _svc_config_typed(tmp_path)
    assert svc.save_config_bundle("daemon", values={"radio": "433"}).ok
    _ = svc.config()
    assert svc.reset_config("daemon").ok
    assert svc.config() is not None                        # fresh read, no crash


def test_operator_wrong_type_is_diagnostic_not_crash(tmp_path):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "local.toml").write_text('operator = "x"\n')
    cfg = load_config(Paths(runtime_root=tmp_path))        # must NOT raise
    assert cfg.operator.callsign == ""
    assert any("operator" in d for d in cfg.diagnostics)


def test_remotes_wrong_type_is_diagnostic_not_crash(tmp_path):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "local.toml").write_text('remotes = "x"\n')
    cfg = load_config(Paths(runtime_root=tmp_path))
    assert cfg.remotes == {} and any("remotes" in d for d in cfg.diagnostics)


@pytest.mark.parametrize("text, why", [
    ("[operator\n", "(at line 1, "), ("[gps]\n\n[operator", "(at line 3, "), ('firewall = "x"\n', "[firewall] is not a table"),
    ("[[firewall]]\nenabled = true\n", "[firewall] is not a table"), ("webserver = 1\n", "[webserver] is not a table"),
    ("stackweb = []\n", "[stackweb] is not a table"), ('remotes = "x"\n', "[remotes] is not a table"),
    ('pins = "x"\n', "[pins] is not a table")])
def test_settings_that_do_not_read_are_shown_as_defaults_and_refused_to_what_applies_them(tmp_path, text, why):
    (tmp_path / "config").mkdir(parents=True)
    local = tmp_path / "config" / "local.toml"
    local.write_text(text)
    cfg = load_config(Paths(runtime_root=tmp_path))
    assert cfg.firewall == cfgmod.FirewallConfig() and cfg.remotes == {}
    with pytest.raises(ConfigError) as refused:
        cfg.strict()
    assert str(local) in str(refused.value) and why in str(refused.value)
    for fine in ("", '[firewall]\nenabled = false\n', 'operator = "x"\n'):           # no file of its own, or no table asked for
        local.write_text(fine)
        assert (cfg := load_config(Paths(runtime_root=tmp_path))).strict() is cfg


def test_settings_that_do_not_read_are_loaded_without_a_look_for_a_gpsd(tmp_path, monkeypatch):
    """A console loads them again at each look until they read."""
    asked = []
    monkeypatch.setattr("lhpc.core.gps.local_gpsd_listening", lambda: asked.append(1) or True)
    (tmp_path / "config").mkdir(parents=True)
    for text, looks in (("[operator\n", 0), ('[gps]\nsource = "auto"\n', 1)):
        (tmp_path / "config" / "local.toml").write_text(text)
        load_config(Paths(runtime_root=tmp_path))
        assert len(asked) == looks


def test_non_string_remote_value_dropped(tmp_path):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "local.toml").write_text(
        '[remotes]\ngood = "https://github.com/x/y.git"\nbad = 123\n')
    cfg = load_config(Paths(runtime_root=tmp_path))
    assert cfg.remotes == {"good": "https://github.com/x/y.git"}
    assert any("bad" in d for d in cfg.diagnostics)


def test_pins_drop_what_is_no_string_and_a_table_of_the_wrong_type(tmp_path):
    (tmp_path / "config").mkdir(parents=True)
    local = tmp_path / "config" / "local.toml"
    local.write_text('[pins]\ngood = "abc"\nbad = 123\n')
    cfg = load_config(Paths(runtime_root=tmp_path))
    assert cfg.pins == {"good": "abc"} and any("pin 'bad'" in d for d in cfg.diagnostics)
    local.write_text('pins = "x"\n')
    cfg = load_config(Paths(runtime_root=tmp_path))
    assert cfg.pins == {} and any("[pins]" in d for d in cfg.diagnostics)


def test_operator_non_string_field_is_unset(tmp_path):
    (tmp_path / "config").mkdir(parents=True)
    (tmp_path / "config" / "local.toml").write_text('[operator]\ncallsign = 12345\n')
    cfg = load_config(Paths(runtime_root=tmp_path))
    assert cfg.operator.callsign == "" and any("callsign" in d for d in cfg.diagnostics)


def test_config_get_non_table_section_returns_default():
    from lhpc.core.config import Config
    cfg = Config(values={"install": "oops-a-string", "ok": {"k": "v"}})
    assert cfg.get("install", "adopt_search_root", "~/src") == "~/src"   # no AttributeError
    assert cfg.get("ok", "k") == "v"
    assert cfg.get("missing", "k", 42) == 42


def test_changed_param_produces_apply_hint(tmp_path):
    svc = _svc_config_typed(tmp_path)
    assert svc.save_config_bundle("daemon", values={"radio": "433"}).ok           # baseline
    r = svc.save_config_bundle("daemon", values={"radio": "868"})       # CHANGE (restart)
    assert r.ok and any("Start-time change" in d or "Restart" in d for d in r.details)


def test_unchanged_param_produces_no_apply_hint(tmp_path):
    svc = _svc_config_typed(tmp_path)
    assert svc.save_config_bundle("daemon", values={"radio": "433"}).ok
    r = svc.save_config_bundle("daemon", values={"radio": "433"})       # no change
    assert r.ok and not any("Start-time change" in d or "Restart" in d for d in r.details)


def test_reset_config_refuses_symlinked_leaf(tmp_path):
    import os
    svc = _svc_config_typed(tmp_path)
    p = stores_fixture.own_file(svc, "daemon")      # the file a reset writes: the radio's own (A29 B)
    outside = tmp_path / "evil.toml"; outside.write_text("x=1")
    os.symlink(outside, p)                        # symlinked config leaf
    r = svc.reset_config("daemon")
    assert not r.ok and "unsafe" in r.summary     # typed block, no crash / no 500
    assert outside.read_text() == "x=1"           # never unlinked through the symlink


def test_reset_config_normal_then_idempotent(tmp_path):
    svc = _svc_config_typed(tmp_path)
    assert svc.save_config_bundle("daemon", values={"radio": "868"}).ok   # non-default (default is 433)
    r = svc.reset_config("daemon")
    assert r.ok and "reset to defaults" in r.summary
    r2 = svc.reset_config("daemon")
    assert r2.ok and "already at defaults" in r2.summary


def test_non_string_radio_hardware_is_a_diagnostic_not_a_crash(tmp_path):
    from lhpc.core.config import HW_DEFAULT, load_config
    from lhpc.core.paths import Paths
    (tmp_path / "config").mkdir()
    for bad in ('["a", "b"]', "{ x = 1 }", "7"):
        (tmp_path / "config" / "local.toml").write_text(f"[radio]\nhardware = {bad}\n")
        cfg = load_config(Paths(runtime_root=tmp_path))
        assert cfg.radio.hardware == HW_DEFAULT
        assert any("ignored invalid radio.hardware" in d for d in cfg.diagnostics), bad


def test_config_reloads_on_mtime_change(tmp_path):
    # A long-lived process must observe an out-of-band local.toml edit.
    (tmp_path / "config").mkdir()
    lp = tmp_path / "config" / "local.toml"
    lp.write_text('[operator]\ncallsign = "OE1AAA"\n')
    os.utime(lp, (1000, 1000))
    svc = _svc(tmp_path)
    assert svc.config().operator.callsign == "OE1AAA"
    lp.write_text('[operator]\ncallsign = "OE1BBB"\n')
    os.utime(lp, (2000, 2000))                         # newer mtime
    assert svc.config().operator.callsign == "OE1BBB"  # reloaded, not stale


# ===== generated config files: typed write results, and a start that cannot generate its config =====

def _startable(tmp_path, monkeypatch, real_spawn, *, txmode="DIRECT", fake_paths=()):
    """A service whose daemon already reports READY in `txmode` on both bands (voice needs DIRECT,
    chat MANAGED), with
    the daemon, RadioLib and both Voice binaries seeded as built. The requirement scan is stubbed
    because this host has no codec2/ALSA/GTK dev headers, and the lifecycle is rebuilt with the
    real-but-harmless spawn because ownership recording needs a live /proc identity."""
    from lhpc.core.lifecycle import Lifecycle
    STATUS = f"STATUS RADIO=READY TXMODE={txmode}\n".encode()
    sys = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": STATUS,
                                   "/fake/state/loraham/loraconf-r2.sock": STATUS}, paths=set(fake_paths)).system
    seed_built(tmp_path, "loraham-daemon/loraham_daemon/loraham_daemon", "RadioLib/build/libRadioLib.a",
                "LoRaHAM_Voice/loraham_voice", "LoRaHAM_Voice/loraham_voice_cli",
                "LoRaHAM_Daemon/loraham_chat")
    svc = ControllerService(system=sys, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(Lifecycle, "missing_requirements", lambda self, c: [])
    monkeypatch.setattr(type(svc), "_lifecycle", lambda self: Lifecycle(
        self._paths, self.stacks(), self.config(), self._system, spawn=real_spawn))
    return svc


def test_write_config_files_returns_structured_results(tmp_path):
    from lhpc.core.services import ConfigWrite
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    res = svc.write_config_files("voice")        # env fmt -> runtime config dir
    assert res and all(isinstance(w, ConfigWrite) for w in res)
    assert any(w.component == "loraham-voice" and w.status == "written" for w in res)


def test_write_config_failure_is_structured_not_swallowed(tmp_path, monkeypatch):
    from lhpc.core import runtime_fs
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    # voice writes to {runtime}/config/files/... -> runtime policy via runtime_fs.
    def boom(paths, path, text, mode=0o644):
        raise OSError("disk full")
    monkeypatch.setattr(runtime_fs, "atomic_write", boom)
    res = svc.write_config_files("voice")
    assert any(w.component == "loraham-voice" and w.status == "failed"
               and "disk full" in w.detail for w in res)


def test_start_blocks_when_generated_config_write_fails(tmp_path, monkeypatch, set_call, real_spawn):
    """The daemon serves both bands so voice's dependency gate passes and it reaches the
    config-generation step; that write fails -> the launch is BLOCKED. Desktop-shaped fake (the
    GTK header present), so the GUI preflight keeps the GTK component whose write this is."""
    from lhpc.core.services import ConfigWrite
    from lhpc.core.outcomes import Outcome
    svc = _startable(tmp_path, monkeypatch, real_spawn, fake_paths={"/usr/include/gtk-3.0/gtk/gtk.h"})
    # the config write IS the seam under test: injected as the failure the filesystem would report
    monkeypatch.setattr(type(svc), "write_config_files", lambda self, t, b="", overrides=None, **kw: [
        ConfigWrite("loraham-voice", "/x/voice.conf", "failed", "disk full")])
    set_call(svc)
    res = svc.start("voice", apply=True)
    assert any(r.component == "loraham-voice" and r.outcome == Outcome.BLOCKED
               and "config generation failed" in (r.summary or "") for r in res.results), \
        outcomes(res)


def test_interactive_start_blocks_when_config_generation_fails(tmp_path, monkeypatch, set_call, real_spawn):
    """An interactive component whose required config CANNOT be generated is BLOCKED — no
    interactive marker written, no manual command presented as ready."""
    from lhpc.core.services import ConfigWrite
    from lhpc.core.outcomes import Outcome
    svc = _startable(tmp_path, monkeypatch, real_spawn, txmode="MANAGED")
    monkeypatch.setattr(type(svc), "write_config_files", lambda self, t, b="", overrides=None, **kw: [
        ConfigWrite("loraham-chat", "/x/lorachat.conf", "failed", "disk full")])
    set_call(svc)
    res = svc.start("chat", apply=True)
    assert not res.ok
    assert any(r.component == "loraham-chat" and r.outcome == Outcome.BLOCKED
               and "config could not be generated" in (r.summary or "") for r in res.results), \
        outcomes(res)
    assert svc.interactive_shown("chat") == {}                  # interactive marker NOT written


def test_config_param_groups_mark_the_fixture_relay_group_optional_with_a_rule(tmp_path):
    # The fixture-relay settings group is separated by a rule and marked optional.
    # Named '(fixture)': production GPS comes from the global source, and
    # this component replays a synthetic file — the name has to say so.
    svc = _svc(tmp_path)
    # The typed group is what LHPC decides; the separator is the template's rendering of it.
    groups = {g["name"]: g for g in svc.config_param_groups("meshcom", "")}
    assert groups["MeshCom GPS relay (fixture)"]["rule_before"] is True
    assert groups["MeshCom GPS relay (fixture)"]["optional"] is True


@pytest.mark.safety("config-transaction")
def test_a_non_transactional_save_finishes_a_pending_journal_before_it_writes(tmp_path):
    """The invariant lives in `config_lock`, which every writer passes — not in a startup hook a
    busy lock, an OSError or a long-running console skips. A crashed transaction's journal is
    finished BEFORE the hardware save writes, so a later transaction never replays the journal's
    pre-image over it."""
    paths = _paths(tmp_path)
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("# before the crash\n")
    journal = _write_journal(tmp_path, {"version": 1, "targets": [
        {"kind": "local", "rel": "config/local.toml", "pre": local.read_text(),
         "existed": True, "mode": 0o600}]})

    cfgmod.save_hardware_setup(paths, "loraham")
    assert not journal.exists()                               # finished before the write

    stack = tmp_path / "config" / "stacks" / "daemon.toml"
    cfgmod.apply_config_transaction(paths, [("stack", stack, 'radio = "868"\n', 0o644)])
    assert load_config(paths).radio.hardware == "loraham"     # the save survived


@pytest.mark.safety("config-transaction")
def test_a_non_transactional_save_refuses_a_journal_it_cannot_finish(tmp_path):
    paths = _paths(tmp_path)
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("# untouched\n")
    journal = _write_journal(tmp_path, "{ this is not json")
    with pytest.raises(cfgmod.ConfigRecoveryRequired) as exc:
        cfgmod.save_hardware_setup(paths, "loraham")
    assert exc.value.reason == "recovery-required"
    assert isinstance(exc.value, ConfigLockBusy)              # every busy handler refuses it
    assert journal.exists() and local.read_text() == "# untouched\n"


@pytest.mark.safety("config-transaction")
@pytest.mark.parametrize("raised", [OSError("disk gone"), PathContainmentError("escapes")])
def test_a_recovery_that_raises_refuses_the_writer_with_the_typed_refusal(tmp_path, monkeypatch, raised):
    """A recovery that RAISES (an OSError, a containment error) is a journal that could not be
    finished: the writer gets the typed `ConfigRecoveryRequired`, never the raw exception, and
    the journal is kept."""
    paths = _paths(tmp_path)
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("# untouched\n")
    journal = _write_journal(tmp_path, {"version": 1, "targets": [
        {"kind": "local", "rel": "config/local.toml", "pre": "# pre\n",
         "existed": True, "mode": 0o600}]})

    def boom(_paths):
        raise raised
    monkeypatch.setattr(cfgmod, "recover_config_transaction", boom)
    with pytest.raises(cfgmod.ConfigRecoveryRequired) as exc:
        cfgmod.save_hardware_setup(paths, "loraham")
    assert exc.value.reason == "recovery-required"
    assert exc.value.__cause__ is raised
    assert journal.exists() and local.read_text() == "# untouched\n"


@pytest.mark.safety("config-transaction")
@pytest.mark.parametrize("note", ["", "reworded"])
def test_a_recovered_journal_admits_the_writer_whatever_its_note_says(tmp_path, monkeypatch, note):
    """The writer is admitted on the typed RECOVERED verdict, not on the note: the same recovery
    with an empty or reworded note still restores the pre-image and lets the save proceed."""
    paths = _paths(tmp_path)
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("[remotes\n")                                   # half-written
    journal = _write_journal(tmp_path, {"version": 1, "targets": [
        {"kind": "local", "rel": "config/local.toml", "pre": '[remotes]\nx = "y"\n',
         "existed": True, "mode": 0o600}]})
    real = cfgmod.recover_config_transaction
    monkeypatch.setattr(cfgmod, "recover_config_transaction", lambda p: (real(p)[0], note))
    cfgmod.save_hardware_setup(paths, "loraham")
    saved = tomllib.loads(local.read_text())
    assert not journal.exists()
    assert saved["remotes"] == {"x": "y"} and saved["radio"]["hardware"] == "loraham"


@pytest.mark.safety("config-transaction")
@pytest.mark.parametrize("err", [errno.EIO, errno.EACCES], ids=["EIO", "EACCES"])
def test_a_journal_path_that_cannot_be_examined_refuses_the_writer(tmp_path, monkeypatch, err):
    """Only ENOENT/ENOTDIR mean "no journal". An lstat of the journal path that fails otherwise
    cannot tell whether a crashed transaction left one, so the writer is refused with the typed
    `ConfigRecoveryRequired` and nothing is written — never treated as absent."""
    paths = _paths(tmp_path)
    local = tmp_path / "config" / "local.toml"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text("# untouched\n")
    jp = str(cfgmod._txn_journal(paths))
    real_lstat = os.lstat

    def lstat(path, *a, **kw):
        if os.fspath(path) == jp:
            raise OSError(err, os.strerror(err), jp)
        return real_lstat(path, *a, **kw)
    monkeypatch.setattr(os, "lstat", lstat)
    with pytest.raises(cfgmod.ConfigRecoveryRequired) as exc:
        cfgmod.save_hardware_setup(paths, "loraham")
    assert exc.value.reason == "recovery-required"
    assert "cannot check state/config-txn.json" in str(exc.value)
    assert local.read_text() == "# untouched\n"


@pytest.mark.safety("config-transaction")
@pytest.mark.parametrize("journal", [None, "recoverable", "{ this is not json"],
                         ids=["no-journal", "recovered", "blocked"])
def test_the_locked_transaction_body_stops_on_a_journal_it_cannot_finish(tmp_path, journal):
    """The locked body runs under a lock its caller already holds (the auto-install boundary), so
    it finishes a pending journal itself. A journal it cannot finish stops it with
    recovery-required and is kept; no journal, or a recovered one, lets the write proceed."""
    paths = _paths(tmp_path)
    stack = tmp_path / "config" / "stacks" / "daemon.toml"
    stack.parent.mkdir(parents=True, exist_ok=True)
    stack.write_text("# old\n")
    if journal == "recoverable":
        stack.write_text("# CORRUPT partial write\n")
        journal = {"version": 1, "targets": [{"kind": "stack", "rel": "config/stacks/daemon.toml",
                                              "pre": "# old\n", "existed": True, "mode": 0o644}]}
    jp = _write_journal(tmp_path, journal) if journal else cfgmod._txn_journal(paths)
    targets = [("stack", stack, 'radio = "868"\n', 0o644)]
    if isinstance(journal, str):
        with pytest.raises(ConfigError, match="recovery-required"):
            cfgmod._apply_config_transaction_locked(paths, targets)
        assert jp.read_text() == journal and stack.read_text() == "# old\n"
    else:
        cfgmod._apply_config_transaction_locked(paths, targets)
        assert not jp.exists() and stack.read_text() == 'radio = "868"\n'
