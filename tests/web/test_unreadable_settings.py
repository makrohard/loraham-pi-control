"""While config/local.toml cannot be read, nginx and the certificates stay as they are: the defaults would close every page
to the network and issue a certificate without the box's names. Asserted on what the fake nginx loaded (nginx_fixture)."""
from __future__ import annotations

import pytest

import nginx_fixture
import radios_fixture
import settings_fixture
from lhpc.adapters.cli import main as cli
from lhpc.core import config, webserver
from lhpc.core.assets import asset_text
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import Listener
from lhpc.core.services import ControllerService

PAGE = "graywolf@r1"
EXAMPLE = "config/local.toml.default"               # what a valid file looks like


@pytest.fixture
def box(tmp_path):
    """A console and one page that the network reaches."""
    radios_fixture.write(tmp_path)
    b = nginx_fixture.Box(tmp_path)
    (tmp_path / EXAMPLE).parent.mkdir(exist_ok=True)
    (tmp_path / EXAMPLE).write_text(asset_text("defaults.toml"))                 # as every start of `lhpc` leaves it
    config.save_webserver_config(b.paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=list(nginx_fixture.LAN))
    b.save(PAGE, 8451)
    b.apply()
    b.start()
    b.nginx.calls.clear()
    return b


def _in_force(box):
    """What nginx serves, the config on the disk, and the record of the last Apply."""
    return box.nginx.loaded, box.nginx.live.read_text(), box.record()


@settings_fixture.HOW
@pytest.mark.parametrize("command", ["apply", "start-service", "verify"])
def test_a_webserver_command_changes_nothing_and_names_the_file(box, monkeypatch, capsys, command, how):
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: box.svc())
    before = _in_force(box)
    assert "listen 0.0.0.0:8443" in before[0] and "listen 0.0.0.0:8451" in before[0]
    repair = settings_fixture.spoil(box.root, how)
    assert cli.main(["webserver", command]) == 1
    said = capsys.readouterr().err
    assert settings_fixture.LINE in said and ("(at line " in said) is (how == "syntax")
    assert str(box.root / EXAMPLE) in said and "The broken file was left untouched" in said
    assert _in_force(box) == before and set(box.nginx.nginx_calls()) <= {"nginx -v"}      # is it installed
    repair()
    assert cli.main(["webserver", command]) == 0 and len(box.nginx.nginx_calls()) > 1


def test_the_console_answers_with_the_file_and_the_line(box, web, csrf):
    client = web(service_factory=box.svc)
    token, before = csrf(client), _in_force(box)
    settings_fixture.spoil(box.root)
    line = len((box.root / "config" / "local.toml").read_text().splitlines())
    r = client.post("/webserver/apply", data={"_csrf": token})
    said = r.get_data(as_text=True)
    assert r.status_code == 409 and f"(config/local.toml, line {line})" in said and EXAMPLE in said
    assert "operator" not in said and str(box.root) not in said                    # nothing of the file, nor of the box
    assert _in_force(box) == before


@pytest.mark.parametrize("url, shown", [
    ("/webserver/configure", {"shown_cidrs": ",".join(nginx_fixture.LAN)}), ("/webserver/stacks", {"shown_cidrs": "10.0.0.0/8"}),
    ("/stacks/graywolf/webserver", {"page_id": PAGE, "shown_cidrs": ",".join(nginx_fixture.LAN)}),
    ("/firewall/configure", {"shown_settings": "as it was"})], ids=["console", "all pages", "a page", "firewall"])
def test_a_form_opened_before_is_answered_with_the_file_and_not_with_a_change(box, web, csrf, url, shown):
    # What it showed differs from the defaults, so it said that somebody had changed the settings meanwhile.
    client = web(service_factory=box.svc)
    token = csrf(client)
    settings_fixture.spoil(box.root)
    r = client.post(url, data={"_csrf": token, **shown})
    assert r.status_code == 409 and "(config/local.toml, line " in r.get_data(as_text=True)


def test_a_running_console_reads_the_settings_again_once_it_may(box, monkeypatch):
    # rights given back leave the file's time as it was
    svc, read, allowed = box.svc(), config._load_runtime_toml, []

    def guarded(paths, path):
        if path.name == "local.toml" and not allowed:
            raise config.ConfigError(f"{path}: [Errno 13] Permission denied")
        return read(paths, path)
    monkeypatch.setattr(config, "_load_runtime_toml", guarded)
    with pytest.raises(config.ConfigError, match="Permission denied"):
        svc.webserver_apply()
    allowed.append(True)
    assert svc.webserver_apply().ok


def test_a_deferred_apply_still_waits_after_the_settings_read_again(box, monkeypatch):
    box.save(PAGE, 8452)
    with monkeypatch.context() as patch:
        patch.setattr(ControllerService, "firewall_gate_activation", lambda self, ports, **kw: (False, "pending", []))
        assert not box.svc().webserver_apply().ok and box.svc().webserver_apply_pending()
    monkeypatch.setattr(ControllerService, "_fw_nginx_decision", lambda self, st=None: "")     # verified by now
    repair = settings_fixture.spoil(box.root)
    with pytest.raises(config.ConfigError, match="local.toml"):
        box.svc().webserver_apply_complete_pending()
    assert box.svc().webserver_apply_pending()
    repair()
    assert box.svc().webserver_apply_complete_pending().ok
    assert "listen 0.0.0.0:8452" in box.nginx.loaded and not box.svc().webserver_apply_pending()


@pytest.mark.parametrize("issue", [
    lambda svc: svc.webserver_tls_renew(accept_unverified=True),
    lambda svc: svc.webserver_cert_issue("tablet", "passphrase-1", accept_unverified=True),
    lambda svc: svc.webserver_cert_reissue("phone", "passphrase-1", accept_unverified=True),
], ids=["server", "new", "again"])
def test_no_certificate_is_made_from_the_defaults(box, issue):
    config.save_webserver_config(box.paths, dns_sans=["pi.local", "field.local"])
    assert box.svc().webserver_cert_issue("phone", "passphrase-1", accept_unverified=True).ok
    before = {p: p.read_bytes() for p in (box.root / "config" / "tls").rglob("*") if p.is_file()}
    assert before
    repair = settings_fixture.spoil(box.root)
    with pytest.raises(config.ConfigError, match="local.toml"):
        issue(box.svc())
    assert {p: p.read_bytes() for p in (box.root / "config" / "tls").rglob("*") if p.is_file()} == before
    repair()
    assert issue(box.svc()).ok


@pytest.mark.parametrize("text, beyond", [
    ("server {\n    listen 127.0.0.1:8443 ssl;\n}\n", False),
    ("server {\n    listen 127.0.0.1:8443;\n\tlisten\t0.0.0.0:8451;\n}\n", True),
    ("server {\n    listen 127.0.0.1:8443;\n    listen 0.0.0.0:8451;\n}\n", True),
    ("server {\n    root /srv;\n}\n", True),                    # nginx then listens on every address itself
], ids=["box", "tabs", "one of two", "none"])
def test_which_config_on_the_disk_others_can_reach(box, text, beyond):
    box.nginx.live.write_text(text)
    assert webserver.serves_beyond_box(box.paths) is beyond


def _status(box, monkeypatch, capsys):
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: box.svc())
    assert cli.main(["webserver", "status"]) == 0
    return capsys.readouterr().out.splitlines()


@pytest.mark.parametrize("broken", ["[operator\n", 'webserver = "x"\n', 'pins = "x"\n'], ids=["file", "its table", "another table"])
@pytest.mark.parametrize("saved", ["opened", "as shipped"])
def test_the_status_judges_only_by_settings_that_were_read(box, monkeypatch, capsys, broken, saved):
    """What the open listener itself shows stays, whatever is broken; `pending` and what is said of the saved settings
    stay as long as the console's own table reads, also when it holds the defaults."""
    config.save_webserver_config(box.paths, scheme="http", access_mode="no-auth")
    box.apply()
    if saved == "as shipped":
        config.save_webserver_config(box.paths, bind="127.0.0.1", remote_exposed=False, scheme="https", allowed_cidrs=[], dns_sans=[],
                                     access_mode="local-open-remote-auth")
        assert box.svc().config().webserver == config.WebserverConfig()
    before, pending = _status(box, monkeypatch, capsys), box.svc().webserver_monitor().data["pending"]
    local = box.root / "config" / "local.toml"
    kept = local.read_text()
    local.write_text(broken + (kept.replace("[webserver]", "[elsewhere]") if "webserver" in broken else kept))
    after = _status(box, monkeypatch, capsys)
    live = [line for line in before if "[danger]" in line]
    assert pending is (saved == "as shipped") and live and [line for line in after if "[danger]" in line] == live
    assert any(settings_fixture.LINE in line for line in after)
    if "pins" in broken:
        assert not set(before) - set(after) and box.svc().webserver_monitor().data["pending"] is pending
    else:
        assert not any("Remote exposure" in line for line in after) and any("are the defaults" in line for line in after)
        assert box.svc().webserver_monitor().data["pending"] is None


def _also_listens(box, monkeypatch, ip, port):
    """Another program on the box."""
    own = box.nginx.tcp_listeners
    monkeypatch.setattr(box.nginx, "tcp_listeners", lambda: [*own(), Listener("ipv4", ip, port, 99)])


@pytest.mark.parametrize("broken", ["", "[operator\n", 'webserver = "x"\n'], ids=["nothing", "file", "its table"])
def test_another_program_on_the_default_port_is_not_taken_for_the_console(box, monkeypatch, broken):
    """The console was moved away from 8443. Without its settings only the port of the last Apply is known to be its own."""
    config.save_webserver_config(box.paths, bind="127.0.0.1", remote_exposed=False, port=9000)
    box.apply()
    _also_listens(box, monkeypatch, "0.0.0.0", 8443)
    local = box.root / "config" / "local.toml"
    kept = local.read_text()
    local.write_text(broken + (kept.replace("[webserver]", "[elsewhere]") if "webserver" in broken else kept))
    view = box.svc().webserver_monitor().data
    assert (view["live_port"], view["live_scope"], view["effective"]["remote_listener"]) == (9000, "loopback", False)
    assert view["posture"]["iface"] == "Local"
    box.nginx.loaded = ""                                                # nginx is stopped
    view = box.svc().webserver_monitor().data
    assert (view["live_port"], view["live_scope"], view["effective"]["remote_listener"]) == (9000, "absent", False)


def test_the_saved_port_is_looked_at_too_while_the_settings_read(box, monkeypatch):
    """Saved, and no record of its Apply yet: what listens there is named."""
    config.save_webserver_config(box.paths, bind="127.0.0.1", remote_exposed=False, port=9000)
    box.apply()
    config.save_webserver_config(box.paths, port=9100)
    _also_listens(box, monkeypatch, "0.0.0.0", 9100)
    view = box.svc().webserver_monitor().data
    assert (view["live_port"], view["live_scope"]) == (9100, "exposed")


@pytest.mark.parametrize("broken", ["", 'pins = "x"\n'], ids=["nothing", "another table"])
def test_the_status_of_a_stopped_nginx_does_not_say_that_it_listens(box, monkeypatch, capsys, broken):
    config.save_webserver_config(box.paths, bind="127.0.0.1", remote_exposed=False)
    box.apply()
    _also_listens(box, monkeypatch, "127.0.0.1", 22)                     # the listeners were read
    local = box.root / "config" / "local.toml"
    local.write_text(broken + local.read_text())
    assert any("[info]" in line and "loopback only" in line for line in _status(box, monkeypatch, capsys))
    box.nginx.loaded = ""
    said = _status(box, monkeypatch, capsys)
    assert any("[info]" in line and "nothing listens" in line and "8443" in line for line in said) and "loopback only" not in "".join(said)


@pytest.mark.parametrize("broken", ["[operator\n", 'stackweb = "x"\n', 'pins = "x"\n'], ids=["file", "its table", "another table"])
def test_a_served_page_is_judged_only_by_settings_that_were_read(box, web, broken):
    """nginx serves it, so its panel stays; whether it was saved as disabled is known only while its own table reads."""
    client = web(service_factory=box.svc)
    box.save(PAGE, 0)

    def seen():
        view = box.svc().stack_web_view(PAGE)
        body = client.get("/stacks/graywolf/menu/stack-webservers-graywolf?radio=r1").get_data(as_text=True)
        assert view["listen_scope"] == "exposed" and 'class="wsopen"' in body and "Currently listening on port 8451" in body
        assert ">not proxied<" not in body
        return view["pending"], body.count("disable pending"), body.count("still served until Apply"), len(view["warnings"])
    assert seen() == (True, 1, 1, 1)
    local = box.root / "config" / "local.toml"
    kept = local.read_text()
    local.write_text(broken + (kept.replace("[stackweb", "[elsewhere") if "stackweb" in broken else kept))
    assert seen() == ((True, 1, 1, 1) if "pins" in broken else (False, 0, 0, 0))


def test_every_page_names_the_file_and_home_offers_no_change(box, web):
    client = web(service_factory=box.svc)
    home = client.get("/").get_data(as_text=True)
    assert 'id="settings-notice"' not in home and "disable pending" not in home
    settings_fixture.spoil(box.root)
    line = len((box.root / "config" / "local.toml").read_text().splitlines())
    for url in ("/", "/stacks", "/hardware", "/no-such-page"):
        body = client.get(url).get_data(as_text=True)
        assert 'id="settings-notice"' in body and f"config/local.toml, line {line}:" in body and "disable pending" not in body
        assert EXAMPLE in body
    assert str(box.root) not in body                                     # a page without a login: nothing of the box


@pytest.mark.parametrize("root", ["config", "config/box", "config/stacks"])
def test_the_short_page_names_no_folder_above_the_runtime_root(web, csrf, tmp_path, root):
    local = tmp_path / root / "config" / "local.toml"
    local.parent.mkdir(parents=True)
    local.write_text("[operator\n")                                              # its error has the whole path
    client = web(paths=Paths(runtime_root=tmp_path / root))
    r = client.post("/webserver/apply", data={"_csrf": csrf(client)})
    said = r.get_data(as_text=True)
    assert r.status_code == 409 and "(config/local.toml, line 1)" in said and "compare with LHPC's own lhpc/data/defaults.toml" in said


@pytest.mark.parametrize("name, broken, url, named", [
    ("local.toml", 'network = "x"\n', "/", True), ("local.toml", '[network]\nap_cidr = "x"\n', "/", True),
    ("stacks/kiss@r1.toml", "slip\n", "/stacks/kiss/menu/stack-settings-kiss?radio=r1", False)], ids=["a table", "the subnet", "a stack's file"])
def test_the_short_page_names_the_valid_example_for_the_settings_only(box, web, name, broken, url, named):
    file = box.root / "config" / name
    file.parent.mkdir(exist_ok=True)
    file.write_text(broken)
    r = web(service_factory=box.svc).get(url)
    said = r.get_data(as_text=True)
    assert r.status_code == 409 and f"(config/{name}" in said and (EXAMPLE in said) is named
    assert str(box.root) not in said and ("--ap-cidr default" in said.partition(EXAMPLE)[0]) is ("ap_cidr" in broken)


def test_a_refused_save_names_both_files_and_nothing_of_the_box(box, web, csrf):
    client = web(service_factory=box.svc)
    token, file = csrf(client), box.root / "config" / "local.toml"
    file.write_text('boot = "x"\n' + file.read_text())
    before = file.read_text()
    r = client.post("/boot-restore", data={"_csrf": token, "restore": "on"}, follow_redirects=True)
    said = r.get_data(as_text=True)
    assert r.status_code == 200 and "config/local.toml: [boot] is a str" in said and f"compare with {EXAMPLE}" in said
    assert str(box.root) not in said and file.read_text() == before


def test_an_invalid_subnet_leaves_the_page_not_found_as_it_is(box, web):
    client = web(service_factory=box.svc)
    (box.root / "config" / "local.toml").write_text('[network]\nap_cidr = "x"\n')
    assert client.get("/no-such-page").status_code == 404 and client.get("/stacks").status_code == 409


def test_the_doctor_names_the_file_and_not_a_missing_callsign(box, monkeypatch, capsys):
    config.save_operator_config(box.paths, "DL1ABC")
    settings_fixture.spoil(box.root)
    monkeypatch.setattr(cli, "ControllerService", lambda *a, **k: box.svc())
    assert cli.main(["doctor"]) == 0
    said = capsys.readouterr().out
    assert settings_fixture.LINE in said and "operator: not configured" not in said
    assert str(box.root / EXAMPLE) in said and "until config/local.toml is repaired" in said
