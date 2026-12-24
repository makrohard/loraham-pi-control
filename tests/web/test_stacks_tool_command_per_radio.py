"""A running stack's tools list on the Stacks page (W250: its tools' launch lines) shows the command for the page
radio's own instance, as the stack's own command does: meshcore-cli on r2 connects to r2's Companion port and takes
r2's lock, never the template's port 5000. A radio's page lists the tools only while the stack runs on that radio,
never while it runs only on another one. Through the rendered page, the command box's exact text."""
import json
import pathlib

import pytest
import radios_fixture
from htmlq import parse

import lhpc
from lhpc.core import instances, meshcore_mode
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, Listener
from lhpc.core.services import ControllerService

SCRIPT = pathlib.Path(lhpc.__file__).parent / "data" / "scripts" / "meshcli-run.sh"


def _launched(tmp_path, rid, mode):
    """The generated config that `rid`'s MeshCore node was launched with, in `mode`; None: it is missing."""
    gen = tmp_path / f"config/files/{rid}/meshcore.toml"
    gen.parent.mkdir(parents=True, exist_ok=True)
    if mode is not None:
        gen.write_text(f'[repeater]\nrole = "{mode}"\n')


def _page(tmp_path, web, query, running=("r2",)):
    """meshcore runs as chat on each radio of `running` (its node process); the Stacks page `query` rendered and parsed."""
    radios_fixture.write(tmp_path, (radios_fixture.R3, radios_fixture.R2_868))
    for rid in running:
        _launched(tmp_path, rid, "chat")
    nodes = {500 + n: ["python", "-m", "meshcore_host", f"{tmp_path}/config/files/{rid}/meshcore.toml"]
             for n, rid in enumerate(running)}
    fake = FakeSystem(cmdlines_data=nodes, listeners=[Listener("ipv4", "127.0.0.1", 5133, 1)])
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    r = web(service_factory=lambda: svc).get(query)
    assert r.status_code == 200
    return parse(r.get_data(as_text=True))


def _command(tmp_path, web, query, running=("r2",)):
    """meshcore-cli's command box text on the Stacks page `query` (see `_page`)."""
    box = _page(tmp_path, web, query, running).by_id("runc-meshcore-cli")
    assert box is not None, query
    return box.text


def _expected(tmp_path, lock, port):
    return (f"cd {tmp_path}/src/meshcore-cli && {SCRIPT} {tmp_path}/state/{lock}meshcore-cli.lock .venv/bin/meshcli "
            f"-t 127.0.0.1 -p {port}; stty sane 2>/dev/null")


def test_the_tool_command_is_the_page_radios_instance(tmp_path, web):
    # red-before (f2ae0e36): r2's page showed the template's "-p 5000" and the lock without r2's directory
    assert _command(tmp_path, web, "/stacks?radio=r2&open=meshcore") == _expected(tmp_path, "r2/", 5133)


def test_each_radios_page_shows_its_own_port(tmp_path, web):
    # meshcore on r2 and r3: each page its own instance's port and lock
    for rid, port in (("r2", 5133), ("r3", 5266)):
        got = _command(tmp_path / rid, web, f"/stacks?radio={rid}&open=meshcore", running=("r2", "r3"))
        assert got == _expected(tmp_path / rid, f"{rid}/", port), rid


def test_without_a_page_radio_the_tool_command_is_the_stacks_own(tmp_path, web):
    # unchanged: no page radio, no instance (as the stack's own command) -> the template's values
    assert _command(tmp_path, web, "/stacks?open=meshcore") == _expected(tmp_path, "", 5000)


def test_a_radios_page_lists_no_tools_of_a_stack_running_only_on_another_radio(tmp_path, web):
    # red-before (747d4a63): r3's page listed meshcore-cli while meshcore ran only on r2 (the stack-wide running state)
    doc = _page(tmp_path, web, "/stacks?radio=r3&open=meshcore", running=("r2",))
    assert doc.by_id("stack-settings-meshcore") is not None          # anchor: meshcore's own row body is on the page
    assert doc.by_id("runc-meshcore-cli") is None


def test_a_stopped_stack_lists_no_tools(tmp_path, web):
    # unchanged: meshcore runs nowhere -> no tools, on a radio's page and without one
    for n, query in enumerate(("/stacks?radio=r2&open=meshcore", "/stacks?open=meshcore")):
        doc = _page(tmp_path / str(n), web, query, running=())
        assert doc.by_id("stack-settings-meshcore") is not None, query  # anchor: meshcore's own row body is on the page
        assert doc.by_id("runc-meshcore-cli") is None, query


def test_a_command_of_lhpc_itself_is_shown_bare_on_every_page_and_in_the_shell(tmp_path, web):
    # `lhpc` finds its runtime from any folder and is no full-screen program: no `cd`, no `stty`, on both radios' pages,
    # on both Home cards and in the start plan (red before: "cd <runtime> && ...; stty sane 2>/dev/null" in each)
    radios_fixture.write(tmp_path, (radios_fixture.R3, radios_fixture.R2_868))
    paths, table = Paths(runtime_root=tmp_path), {}
    plain = ControllerService(system=FakeSystem().system, paths=paths)
    node = plain.stack("meshtastic").component("meshtastic")
    for n, rid in enumerate(("r2", "r3")):
        inst = instances.copy_of(plain, "meshtastic", rid)[0]
        table[500 + n] = [node.process.exec_name, *instances._token(plain, node, inst, "868")]
    svc = ControllerService(system=FakeSystem(cmdlines_data=table).system, paths=paths)
    client = web(service_factory=lambda: svc)
    home = parse(client.get("/").get_data(as_text=True))
    for rid in ("r2", "r3"):
        page = parse(client.get(f"/stacks?radio={rid}&open=meshtastic").get_data(as_text=True))
        assert page.by_id("runc-meshtastic-cli").text == "lhpc meshtastic --help", rid
        assert home.by_id(f"runi-meshtastic-cli-{rid}").text == "lhpc meshtastic --help", rid
    plan = plain.start("meshtastic-cli", inst=instances.copy_of(plain, "meshtastic", "r2")[0])      # nothing runs yet
    assert plan.ok and plan.details[-1].strip() == "lhpc meshtastic --help", (plan.summary, plan.details)


def _repeater_on_r2(tmp_path, live, saved="repeater", launched="repeater"):
    """r2's MeshCore saved in mode `saved`, its generated config from a launch in mode `launched`, running if `live`; r3
    runs as chat. The service."""
    radios_fixture.write(tmp_path, (radios_fixture.R3, radios_fixture.R2_868))
    table = {500 + n: ["python", "-m", "meshcore_host", f"{tmp_path}/config/files/{rid}/meshcore.toml"]
             for n, rid in enumerate(("r2", "r3") if live else ("r3",))}
    svc = ControllerService(system=FakeSystem(cmdlines_data=table).system, paths=Paths(runtime_root=tmp_path))
    assert svc.save_config("meshcore", {"file_mode": saved, "file_repeater_name": "Relay 1"},
                           inst=instances.copy_of(svc, "meshcore", "r2")[0]).ok
    _launched(tmp_path, "r2", launched)
    _launched(tmp_path, "r3", "chat")
    return svc


def _cli_command(svc, rid="r2"):
    """The command LHPC gives for `rid`'s MeshCore CLI, None when it gives a reason instead."""
    cli, inst = svc.stack("meshcore").component("meshcore-cli"), instances.copy_of(svc, "meshcore", rid)[0]
    got = svc.manual_start_command(cli, inst)
    assert ("meshcli" in got) is not bool(meshcore_mode.no_client_command(svc, cli.id, inst)), got
    return got if "meshcli" in got else None


def test_a_repeater_only_node_shows_why_there_is_no_cli_command(tmp_path, web):
    # r2 runs as repeater only (no Companion port), r3 as chat; red before: r2's Apps page and Home card showed a command
    # that ends in "Connect call failed"
    svc = _repeater_on_r2(tmp_path, live=True)
    client = web(service_factory=lambda: svc)
    home = parse(client.get("/").get_data(as_text=True))
    for rid, want in (("r2", None), ("r3", _expected(tmp_path, "r3/", 5266))):
        page = parse(client.get(f"/stacks?radio={rid}&open=meshcore").get_data(as_text=True))
        for doc, box in ((page, "runc-meshcore-cli"), (home, f"runi-meshcore-cli-{rid}")):
            shown, copy = doc.by_id(box), doc.find("button", **{"data-copy": box})
            assert (shown.tag, len(copy)) == (("p", 0) if want is None else ("pre", 1)), box      # a reason is plain text
            assert shown.text == want if want else shown.text.strip(), box
            above = shown.index - (1 if want is None else 3)         # right above the reason, or above the box's button
            assert bool([d for d in doc.find("div", class_="muted") if d.index == above]) is (want is not None), box     # its label


@pytest.mark.parametrize("live, saved, launched, none", [
    (True, "chat", "repeater", True), (True, "repeater", "chat+repeater", False),       # it runs: as launched
    (True, "chat", None, True), (True, "repeater", None, True), (True, "chat", "bogus", True),   # ... in no known mode
    (False, "chat", "repeater", False), (False, "repeater", "chat", True)])             # stopped: as saved
def test_the_cli_command_follows_the_running_mode_else_the_saved_one(tmp_path, live, saved, launched, none):
    svc = _repeater_on_r2(tmp_path, live, saved, launched)
    assert _cli_command(svc) == (None if none else _expected(tmp_path, "r2/", 5133))
    other = svc.stack("meshtastic").component("meshtastic-cli")        # another stack's command on that radio stays
    assert svc.manual_start_command(other, instances.copy_of(svc, "meshtastic", "r2")[0]) == "lhpc meshtastic --help"


@pytest.mark.parametrize("host, own", [("192.0.2.7", False), ("localhost", True), ("::1", True)])
def test_a_cli_set_to_another_host_keeps_its_command(tmp_path, host, own):
    # the CLI can connect to another box's Companion: this radio's repeater-only node says nothing about that one
    svc = _repeater_on_r2(tmp_path, live=True)
    assert svc.save_config("meshcore", {"host": host}, inst=instances.copy_of(svc, "meshcore", "r2")[0]).ok
    assert _cli_command(svc) == (None if own else _expected(tmp_path, "r2/", 5133).replace("127.0.0.1", host))


@pytest.mark.parametrize("port, shown", [("5133", 5266), ("5000", None)])
def test_a_cli_set_to_another_nodes_port_keeps_its_command(tmp_path, web, port, shown):
    # r2 is repeater only and its CLI is set to r3's Companion (the saved base 5133 is 5266 on r2), where r3 runs as
    # chat; red before: r2's page hid that working command. 5000 is the CLI's own default: r2's node.
    svc = _repeater_on_r2(tmp_path, live=True)
    assert svc.save_config("meshcore", {"port": port}, inst=instances.copy_of(svc, "meshcore", "r2")[0]).ok
    page = web(service_factory=lambda: svc).get("/stacks?radio=r2&open=meshcore")
    box = parse(page.get_data(as_text=True)).by_id("runc-meshcore-cli")
    assert (page.status_code, box.tag) == (200, "pre" if shown else "p"), box.text
    assert not shown or box.text == _expected(tmp_path, "r3/", shown)      # r3's Web UI waits on r3's lock


CHAT, REPEATER, UNREADABLE = "chat", "repeater", None
AT_DEFAULT = (CHAT, None, {})                       # runs on its default port, as its launch recorded
R2_RECORDED, R3_RECORDED = (CHAT, None, {"5000": 5233}), (CHAT, "5100", {"5000": 5100})     # launched on 5366, both
WEB_UI_LEFT = "stopped, its Web UI still runs"      # ... with the port recorded at their launch
CLI_ON_R3 = ("r2", "5133", "127.0.0.1", 5266)       # r2's CLI, the port saved for it, its host, the port it connects to
CLI_ON_5366 = ("r2", "5233", "127.0.0.1", 5366)     # ... where r3's node listens with its port moved to 5100


def _fits(port):
    return "5999" if int(port) > 65000 else port


def _by_hand(tmp_path, rid, port):
    """A port out of range on `rid`, put into its file for the 5999 saved there: a save of it is refused."""
    file = tmp_path / "config" / "stacks" / f"meshcore@{rid}.toml"
    assert file.read_text().count("5999") == 1
    file.write_text(file.read_text().replace("5999", port))


def _node(tmp_path, svc, rid, mode, saved, launch):
    """`rid`'s MeshCore node in `mode`, its port saved as `saved` (None: the default). `launch`: "stopped"; "running", with
    no port recorded; the ports its launch recorded, running too; or WEB_UI_LEFT. While it runs, its saved mode is
    another one."""
    runs = launch not in ("stopped", WEB_UI_LEFT)
    other = CHAT if mode == REPEATER else REPEATER
    values = {"file_mode": other if runs else mode or CHAT, "file_repeater_name": "Relay 1", **({"port": _fits(saved)} if saved else {})}
    assert svc.save_config("meshcore", values, inst=instances.copy_of(svc, "meshcore", rid)[0]).ok
    if runs:
        _launched(tmp_path, rid, mode)
    if launch == WEB_UI_LEFT or isinstance(launch, dict):
        cid, bases = ("meshcore-node", launch) if runs else ("meshcore-webui", {"5000": int(saved)})
        radios_fixture.launch_record(tmp_path, "meshcore", cid, rid, "868", 600 + int(rid[1:]))
        (file,) = (tmp_path / "state" / "owned").glob(f"*__{rid}.json")
        file.write_text(json.dumps({**json.loads(file.read_text()), "bases": bases}))


@pytest.mark.parametrize("cli, r2, r3, lock", [
    # r3's node on its default port
    (CLI_ON_R3, AT_DEFAULT, (CHAT, None, "running"), "r3"),
    (CLI_ON_R3, AT_DEFAULT, (REPEATER, None, "running"), "r2"),
    (CLI_ON_R3, AT_DEFAULT, (UNREADABLE, None, "running"), "r3"),
    (CLI_ON_R3, AT_DEFAULT, (CHAT, None, "stopped"), "r3"),
    (CLI_ON_R3, AT_DEFAULT, (REPEATER, None, "stopped"), "r2"),
    # ... on its saved port
    (CLI_ON_5366, AT_DEFAULT, (CHAT, "5100", "running"), "r3"),
    (CLI_ON_5366, AT_DEFAULT, (REPEATER, "5100", "running"), "r2"),
    (CLI_ON_5366, AT_DEFAULT, (UNREADABLE, "5100", "running"), "r3"),
    (CLI_ON_5366, AT_DEFAULT, (CHAT, "5100", "stopped"), "r3"),
    (CLI_ON_5366, AT_DEFAULT, (REPEATER, "5100", "stopped"), "r2"),
    # ... on the port it was launched on, another one saved since
    (CLI_ON_5366, AT_DEFAULT, (CHAT, "5150", {"5000": 5100}), "r3"),
    (CLI_ON_5366, AT_DEFAULT, (REPEATER, "5150", {"5000": 5100}), "r2"),
    (CLI_ON_5366, AT_DEFAULT, (UNREADABLE, "5150", {"5000": 5100}), "r3"),
    (CLI_ON_5366, AT_DEFAULT, (CHAT, "5100", {}), "r2"),                             # not there yet: it still runs on 5266
    # r2's own node counts as on the CLI's port too (the CLI's saved port is its node's). Both run: prefer the node known
    # to be in chat mode; with both known or neither known, prefer r3
    (CLI_ON_R3, (CHAT, None, "running"), (CHAT, None, "running"), "r3"),
    (CLI_ON_R3, (CHAT, None, "running"), (UNREADABLE, None, "running"), "r2"),
    (CLI_ON_R3, (UNREADABLE, None, "running"), (CHAT, None, "running"), "r3"),
    (CLI_ON_R3, (UNREADABLE, None, "running"), (UNREADABLE, None, "running"), "r3"),
    (CLI_ON_R3, (REPEATER, None, "running"), (CHAT, None, "running"), "r3"),
    (CLI_ON_R3, (REPEATER, None, "running"), (UNREADABLE, None, "running"), "r3"),
    (CLI_ON_R3, (UNREADABLE, None, "running"), (REPEATER, None, "running"), "r2"),
    # ... the same with a port recorded at the launch of both
    (CLI_ON_5366, R2_RECORDED, R3_RECORDED, "r3"),
    (CLI_ON_5366, R2_RECORDED, (UNREADABLE, "5100", {"5000": 5100}), "r2"),
    (CLI_ON_5366, (UNREADABLE, None, {"5000": 5233}), R3_RECORDED, "r3"),
    (CLI_ON_5366, (UNREADABLE, None, {"5000": 5233}), (UNREADABLE, "5100", {"5000": 5100}), "r3"),
    (CLI_ON_5366, (REPEATER, None, {"5000": 5233}), (UNREADABLE, "5100", {"5000": 5100}), "r3"),
    (CLI_ON_5366, (UNREADABLE, None, {"5000": 5233}), (REPEATER, "5100", {"5000": 5100}), "r2"),
    # ... and of one only: that one, unless only the other's mode is known
    (CLI_ON_5366, R2_RECORDED, (CHAT, "5100", "running"), "r2"),
    (CLI_ON_5366, (UNREADABLE, None, {"5000": 5233}), (UNREADABLE, "5100", "running"), "r2"),
    (CLI_ON_5366, (UNREADABLE, None, "running"), (UNREADABLE, "5100", {"5000": 5100}), "r3"),
    (CLI_ON_5366, R2_RECORDED, (UNREADABLE, "5100", "running"), "r2"),
    (CLI_ON_5366, (UNREADABLE, None, {"5000": 5233}), (CHAT, "5100", "running"), "r3"),
    (CLI_ON_5366, (CHAT, None, "running"), R3_RECORDED, "r3"),
    (CLI_ON_5366, (CHAT, None, "running"), (UNREADABLE, "5100", {"5000": 5100}), "r2"),
    (CLI_ON_5366, (UNREADABLE, None, "running"), R3_RECORDED, "r3"),
    # one runs: that one, its mode readable or not
    (CLI_ON_5366, R2_RECORDED, (CHAT, "5100", "stopped"), "r2"),
    (CLI_ON_5366, (UNREADABLE, None, {"5000": 5233}), (CHAT, "5100", "stopped"), "r2"),
    (CLI_ON_R3, (CHAT, None, "running"), (CHAT, None, "stopped"), "r2"),
    (CLI_ON_R3, (UNREADABLE, None, "running"), (CHAT, None, "stopped"), "r2"),
    (CLI_ON_5366, (CHAT, None, "running"), (CHAT, "5100", WEB_UI_LEFT), "r2"),
    (CLI_ON_5366, (CHAT, None, "stopped"), R3_RECORDED, "r3"),
    (CLI_ON_5366, (CHAT, None, "stopped"), (UNREADABLE, "5100", {"5000": 5100}), "r3"),
    (CLI_ON_R3, (CHAT, None, "stopped"), (CHAT, None, "running"), "r3"),
    (CLI_ON_R3, (CHAT, None, "stopped"), (UNREADABLE, None, "running"), "r3"),
    (("r3", "5100", "127.0.0.1", 5366), (CHAT, "5233", "stopped"), R3_RECORDED, "r3"),
    # r3's own CLI on its node, r2's set there too
    (("r3", "5100", "127.0.0.1", 5366), (REPEATER, "5233", "running"), (CHAT, "5100", "running"), "r3"),
    (("r3", "5100", "127.0.0.1", 5366), (UNREADABLE, "5233", "running"), (CHAT, "5100", "running"), "r3"),
    # none runs: r3's; settings that cannot be read count as the defaults, chat on 5266
    (CLI_ON_5366, (CHAT, None, "stopped"), (CHAT, "5100", "stopped"), "r3"),
    (CLI_ON_R3, AT_DEFAULT, (UNREADABLE, None, "stopped"), "r3"),
    # the CLI on its own node, on r2's from r3 (a port below the default), on no node's port, on r4's without an r4
    (("r2", None, "127.0.0.1", 5133), AT_DEFAULT, AT_DEFAULT, "r2"),
    (("r3", "5000", "127.0.0.1", 5266), AT_DEFAULT, AT_DEFAULT, "r3"),
    (("r3", "5100", "127.0.0.1", 5366), AT_DEFAULT, (CHAT, "5100", {"5000": 5100}), "r3"),
    (("r3", "4867", "127.0.0.1", 5133), AT_DEFAULT, AT_DEFAULT, "r2"),
    (("r3", "4867", "127.0.0.1", 5133), (UNREADABLE, None, {}), AT_DEFAULT, "r2"),
    (("r2", "5100", "127.0.0.1", 5233), AT_DEFAULT, AT_DEFAULT, "r2"),
    (("r2", "5266", "127.0.0.1", 5399), AT_DEFAULT, AT_DEFAULT, "r2"),
    # the CLI on another box, whatever listens on that port here
    (("r2", "5133", "192.0.2.7", 5266), AT_DEFAULT, AT_DEFAULT, "r2"),
    (("r2", "5133", "192.0.2.7", 5266), AT_DEFAULT, (UNREADABLE, None, {}), "r2"),
    # a port out of range on its radio: recorded at the launch, it is no port of the node; saved, it counts as not saved:
    # r3's node has its default one, and there is no command to show for the CLI
    (CLI_ON_5366, AT_DEFAULT, (CHAT, "5100", {"5000": 65400}), "r2"),
    (("r2", "65500", "127.0.0.1", None), AT_DEFAULT, (CHAT, "65400", "running"), "r2"),
    (CLI_ON_R3, AT_DEFAULT, (CHAT, "65400", "running"), "r3")])
def test_the_cli_takes_the_lock_of_the_radio_whose_companion_it_connects_to(tmp_path, monkeypatch, cli, r2, r3, lock):
    # one client at a time: each radio's Web UI waits on its own radio's lock, so a CLI under another lock is put out by
    # that Web UI. Red before: a node without a recorded port counted like a stopped one.
    rid, port, host, shown = cli
    radios_fixture.write(tmp_path, (radios_fixture.R3, radios_fixture.R2_868))
    nodes = {"r2": r2, "r3": r3}
    table = {500 + n: ["python", "-m", "meshcore_host", f"{tmp_path}/config/files/{r}/meshcore.toml"]
             for n, r in enumerate(nodes) if nodes[r][2] not in ("stopped", WEB_UI_LEFT)}
    system = FakeSystem(cmdlines_data=table).system
    svc = ControllerService(system=system, paths=Paths(runtime_root=tmp_path))
    for r, node in nodes.items():
        _node(tmp_path, svc, r, *node)
    radios_fixture.live_records(monkeypatch, (602, 603))
    inst = instances.copy_of(svc, "meshcore", rid)[0]
    assert svc.save_config("meshcore", {"host": host, **({"port": _fits(port)} if port else {})}, inst=inst).ok
    for r, saved in ((rid, port), ("r2", r2[1]), ("r3", r3[1])):
        if saved and _fits(saved) != saved:
            _by_hand(tmp_path, r, saved)
    for r, (mode, _, launch) in nodes.items():
        if mode is UNREADABLE and launch == "stopped":
            (tmp_path / "config" / "stacks" / f"meshcore@{r}.toml").write_text("not a settings file")
    svc = ControllerService(system=system, paths=Paths(runtime_root=tmp_path))      # reads the files anew
    comp = svc.stack("meshcore").component("meshcore-cli")
    argv = meshcore_mode.with_companion_lock(svc, comp, inst).run_argv
    argv = [a.replace("{instance_dir}", f"{rid}/") for a in argv]        # left in for the CLI's own radio
    assert [a for a in argv if a.endswith("meshcore-cli.lock")] == [f"{{runtime}}/state/{lock}/meshcore-cli.lock"]
    want = "(no run command)" if shown is None else _expected(tmp_path, f"{lock}/", shown).replace("127.0.0.1", host)
    assert svc.manual_start_command(comp, inst) == want


def test_a_stored_cli_port_that_no_radio_can_have_does_not_break_the_page(tmp_path, web):
    # saved by an earlier version or by hand: 65500 is 65633 on r2 (red before: the page answered 500)
    svc = _repeater_on_r2(tmp_path, live=True, saved="chat", launched="chat")
    r2 = instances.copy_of(svc, "meshcore", "r2")[0]
    assert svc.save_config("meshcore", {"port": "5100"}, inst=r2).ok
    file = tmp_path / "config" / "stacks" / "meshcore@r2.toml"
    assert "5100" in file.read_text()
    file.write_text(file.read_text().replace("5100", "65500"))
    svc = ControllerService(system=svc._system, paths=Paths(runtime_root=tmp_path))
    client = web(service_factory=lambda: svc)
    assert [client.get(u).status_code for u in ("/", "/stacks?radio=r2&open=meshcore")] == [200, 200]
    assert svc.manual_start_command(svc.stack("meshcore").component("meshcore-cli"), r2) == "(no run command)"
