"""Web surface of the auto-install feature: form modes/defaults, CSRF, second-stage RF
confirmation binding source+tests+TX, POST refusal matrix, ack path, run view, cursor log
API, welcome-banner tri-state, Apps-page button labels."""
import pytest

import json
import os
from pathlib import Path

from lhpc.core import auto_install as ai_mod
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService
from htmlq import parse


def _client(web, tmp_path, cmdlines=None):
    svc = ControllerService(system=FakeSystem(cmdlines_data=cmdlines or {}).system,
                            paths=Paths(runtime_root=tmp_path))
    return web(service_factory=lambda: svc), svc


def _all_form(svc, tok, source="pinned", tests=True, tx=False, **extra):
    """POST payload selecting EVERY stack (the pre-per-stack global behaviour): install every stack at
    `source`, host tests on every testable stack, TX only on the tx-capable stack (daemon)."""
    data = {"_csrf": tok}
    for r in svc.auto_install_rows():
        sid = r["id"]
        data[f"install:{sid}"] = "yes"
        data[f"version:{sid}"] = source
        if tests and r["testable"]:
            data[f"tests:{sid}"] = "yes"
        if tx and r["tx_capable"]:
            data[f"tx:{sid}"] = "yes"
    data.update(extra)
    return data


def _sel(svc, source="pinned", tests=True, tx=False):
    """A uniform per-stack selection dict (for direct spawn_auto_install_job calls in tests)."""
    return {st.id: {"install": True, "version": source, "tests": tests,
                    "tx": bool(tx) and st.id == "daemon"}
            for st in svc.stacks() if any(c.source for c in st.components)}


@pytest.mark.contract
def test_form_defaults_and_install_mode(tmp_path, web):
    c, _ = _client(web, tmp_path)
    body = c.get("/auto-install").data.decode()
    doc = parse(body)
    assert "Install and Build Stacks" in body
    install = doc.find("input", name="install:daemon")[0]
    assert install["value"] == "yes" and not install.has_attr("checked")   # per-stack install default OFF
    assert doc.present("ai-all-install") and doc.present("ai-all-version")  # the "All" master row
    # Tests + TX default OFF (opt-in): neither the master nor a per-stack tests/tx box is pre-checked.
    master = doc.by_id("ai-all-tests")
    assert master["type"] == "checkbox" and not master.has_attr("checked")   # master Tests unchecked
    tests = doc.find("input", name="tests:daemon")[0]
    assert tests.has_class("ai-tests") and tests["value"] == "yes"        # the script's hook
    assert not tests.has_attr("checked")                                  # per-stack Tests unchecked
    tx = doc.find("input", name="tx:meshcom")[0]
    assert tx.has_class("ai-tx") and tx["value"] == "yes" and tx.has_attr("disabled")   # TX disabled off daemon
    assert "several minutes" in body
    assert "Known working" in body and "Development" in body and "Latest stable" in body


def test_a_saved_selection_ticks_its_rows_and_all_only_when_every_row_is_ticked(tmp_path, web):
    """With nothing ticked by default, a saved selection ticks exactly its rows; All is ticked only when every row
    is."""
    c, svc = _client(web, tmp_path)
    rows = svc.auto_install_rows()
    assert len(rows) > 1

    def boxes(saved):
        with c.session_transaction() as s:
            s["_ai_selection"] = {r["id"]: {"install": True, "version": r["channels"][0], "tests": False,
                                            "tx": False} for r in saved}
        doc = parse(c.get("/auto-install").data.decode())
        return ({r["id"]: doc.find("input", name=f"install:{r['id']}")[0].has_attr("checked") for r in rows},
                doc.by_id("ai-all-install").has_attr("checked"))
    assert boxes(rows[:1]) == ({r["id"]: r is rows[0] for r in rows}, False)
    assert boxes(rows) == (dict.fromkeys((r["id"] for r in rows), True), True)


def test_post_with_no_stack_ticked_is_refused_and_starts_nothing(tmp_path, monkeypatch, web, csrf):
    """The default form (nothing ticked) posted as is: the run refuses with "no stacks selected", no detached
    driver starts, no reservation is taken, and the page comes back."""
    from lhpc.core.lifecycle import Lifecycle
    spawned = []
    monkeypatch.setattr(Lifecycle, "_real_spawn", lambda self, argv, *a, **k: spawned.append(argv))
    c, svc = _client(web, tmp_path)
    data = {k: v for k, v in _all_form(svc, csrf(c, "/auto-install"), tests=False).items()
            if not k.startswith("install:")}
    r = c.post("/auto-install/start", data=data)
    assert r.status_code == 302 and r.headers["Location"].endswith("/auto-install"), r.headers.get("Location")
    with c.session_transaction() as s:
        assert [m for _cat, m in s.get("_flashes", [])] == ["no stacks selected"]
    assert spawned == []
    assert ai_mod.read_reservation(Paths(runtime_root=tmp_path))[0] == "absent"
    back = c.get(r.headers["Location"])                                   # the page comes back, with its form
    assert back.status_code == 200
    assert parse(back.get_data(as_text=True)).find("form", action="/auto-install/start")


def test_post_requires_csrf(tmp_path, web):
    c, _ = _client(web, tmp_path)
    assert c.post("/auto-install/start", data={"source": "pinned"}).status_code == 400
    assert c.post("/auto-install/ack").status_code == 400


@pytest.mark.contract
def test_post_refused_while_component_running(tmp_path, monkeypatch, web, csrf):
    c, svc = _client(web, tmp_path, cmdlines={555: ["loraham-kiss-tnc"]})
    called = []
    monkeypatch.setattr(type(svc), "spawn_auto_install_job",
                        lambda self, *a, **k: (called.append(1), (None, "x"))[1])
    tok = csrf(c, "/auto-install")
    c.post("/auto-install/start", data={"_csrf": tok, "source": "pinned",
                                        "tests": "yes"}, follow_redirects=True)
    # spawn IS called and refuses via the driver gate? No: running-stack refusal comes
    # from the driver post-lock; the web spawn is gated only on auto-install state. The spawned
    # driver refuses; here spawn was monkeypatched, so assert the flow reached it.
    assert called


@pytest.mark.contract
def test_post_blocked_by_unacked_interrupted_marker(tmp_path, monkeypatch, web, csrf):
    from lhpc.core.lifecycle import Lifecycle
    paths = Paths(runtime_root=tmp_path)
    m = ai_mod.new_marker("a" * 32, "install", "pinned", True, False,
                            [{"id": "daemon", "name": "d"}])
    m["state"] = "running"                                       # dead job -> interrupted
    assert ai_mod.write_marker(paths, m)
    c, svc = _client(web, tmp_path)
    spawned = []
    monkeypatch.setattr(Lifecycle, "_real_spawn", lambda self, argv, *a, **k: spawned.append(argv))
    body = c.get("/auto-install").data.decode()
    assert "ended unexpectedly" in body or "Acknowledge" in body
    r = c.post("/auto-install/start", data=_all_form(svc, csrf(c, "/auto-install"), tests=False))
    assert r.status_code == 302
    with c.session_transaction() as s:
        (why,) = [m for _cat, m in s.get("_flashes", [])]
    assert "lhpc auto-install --recover" in why, why
    assert spawned == [] and ai_mod.read_reservation(paths)[0] == "absent"


@pytest.mark.contract
def test_ack_flow_unblocks(tmp_path, web, csrf):
    paths = Paths(runtime_root=tmp_path)
    m = ai_mod.new_marker("b" * 32, "install", "pinned", True, False,
                            [{"id": "daemon", "name": "d"}])
    m["state"] = "running"
    assert ai_mod.write_marker(paths, m)
    c, svc = _client(web, tmp_path)
    tok = csrf(c, "/auto-install")
    r = c.post("/auto-install/ack", data={"_csrf": tok}, follow_redirects=True)
    assert b"acknowledged" in r.data
    assert svc.auto_install_status() is None
    assert list((tmp_path / "state").glob("auto-install.json.*.acked"))


@pytest.mark.contract
@pytest.mark.safety("RF-TX-opt-in")
def test_tx_post_renders_second_stage_confirmation(tmp_path, monkeypatch, web, csrf):
    c, svc = _client(web, tmp_path)
    spawned = []
    monkeypatch.setattr(type(svc), "spawn_auto_install_job",
                        lambda self, *a, **k: (spawned.append((a, k)), ("l", None))[1])
    tok = csrf(c, "/auto-install")
    r = c.post("/auto-install/start", data=_all_form(svc, tok, source="stable", tx=True))
    body = r.data.decode()
    doc = parse(body)
    assert not spawned                                           # NOT spawned yet
    assert "will TRANSMIT" in body                                # explicit RF confirm
    assert doc.field_default("version:daemon") == "stable"       # selection carried through
    assert doc.field_default("tx:daemon") == "yes"
    ctok = doc.field_default("confirm_token")
    assert ctok                                                  # server-staged token
    # the confirmed second submission consumes the token and spawns the bound selection
    tok2 = doc.field_default("_csrf")
    c.post("/auto-install/start", data=_all_form(svc, tok2, source="stable", tx=True,
                                                 confirm_token=ctok))
    assert spawned and spawned[0][0][0]["daemon"] == {"install": True, "version": "stable",
                                                      "tests": True, "tx": True}
    # REPLAY of the consumed token: refused, zero further spawns
    c.post("/auto-install/start", data=_all_form(svc, tok2, source="stable", tx=True,
                                                 confirm_token=ctok))
    assert len(spawned) == 1


@pytest.mark.contract
@pytest.mark.safety("RF-TX-opt-in")
def test_tx_without_tests_refused(tmp_path, monkeypatch, web, csrf):
    c, svc = _client(web, tmp_path)
    spawned = []
    monkeypatch.setattr(type(svc), "spawn_auto_install_job",
                        lambda self, *a, **k: (spawned.append(1), ("l", None))[1])
    tok = csrf(c, "/auto-install")
    r = c.post("/auto-install/start", data=_all_form(svc, tok, tests=False, tx=True),
               follow_redirects=True)
    assert b"host tests" in r.data and not spawned


@pytest.mark.needs_session
def test_run_view_rows_and_api(tmp_path, monkeypatch, web):
    monkeypatch.setattr(ControllerService, "_frozen_ref",
                        lambda self, comp, source: (("f" * 40, "frozen: stub"), ""))
    c, svc = _client(web, tmp_path)
    assert not svc.auto_install(apply=True, tests=True, emit=lambda s: None).ok  # no git here: the daemon clone fails
    body = c.get("/auto-install").data.decode()
    # data-stack= now appears in BOTH the selection table (8 rows) and the results table (8 rows)
    assert 'id="ai-run"' in body and 'id="ai-tasks"' in body and body.count("data-stack=") >= 8
    api = json.loads(c.get("/api/auto-install?offset=0").data)
    assert api["state"]["state"] == "completed-with-failures"
    assert api["run_id"] == api["state"]["run_id"]
    assert set(api["log"]) >= {"offset", "data"}
    # offset validation: garbage -> treated as invalid, typed
    api2 = json.loads(c.get("/api/auto-install?offset=zzz").data)
    assert api2["log"].get("error") == "invalid offset"


def test_task_detail_rendered_as_text(tmp_path, web):
    paths = Paths(runtime_root=tmp_path)
    m = ai_mod.new_marker("c" * 32, "install", "pinned", True, False,
                            [{"id": "daemon", "name": "d"}])
    m["state"] = "completed"
    m["stacks"][0]["status"] = "fail"
    m["stacks"][0]["detail"] = "<script>alert(1)</script>"
    assert ai_mod.write_marker(paths, m)
    body = _client(web, tmp_path)[0].get("/auto-install").data.decode()
    assert "<script>alert(1)</script>" not in body               # escaped, text only
    assert "&lt;script&gt;" in body


def test_unsafe_marker_blocks_posts_and_shows_recovery(tmp_path, monkeypatch, web):
    d = tmp_path / "state"
    d.mkdir(parents=True)
    (d / "auto-install.json").write_text("{broken")
    c, svc = _client(web, tmp_path)
    body = c.get("/auto-install").data.decode()
    assert "unreadable or malformed" in body and "Acknowledge" in body
    ln, err = svc.spawn_auto_install_job(_sel(svc))                      # POST path uses this
    assert ln is None and "acknowledge" in err


@pytest.mark.parametrize("mode,heading", [("install", "Install and Build Stacks"), ("update", "Update Stacks"),
                                          ("mixed", "Install and update stacks")])
def test_the_install_stacks_page_heading_names_the_mode(tmp_path, monkeypatch, web, mode, heading):
    monkeypatch.setattr(ControllerService, "auto_install_mode", lambda self: mode)
    c, _ = _client(web, tmp_path)
    doc = parse(c.get("/auto-install").data.decode())
    assert [" ".join(h.text.split()) for h in doc.find("h2")][:1] == [heading]


def test_welcome_banner_tristate(tmp_path, web):
    c, _ = _client(web, tmp_path)
    dash = parse(c.get("/").data.decode())                        # fresh
    assert "Welcome!" in dash.text
    welcome = [(" ".join(a.text.split()), a["href"]) for a in dash.find("a") if "Install and Build" in a.text]
    assert welcome == [("Install and Build Stacks", "/auto-install")]           # the button inside the link
    (tmp_path / "src" / "loraham-kiss-tnc").mkdir(parents=True)  # unmanaged tree
    c2, _ = _client(web, tmp_path)
    dash = c2.get("/").data.decode()
    assert "Welcome!" not in dash and "needs attention" in dash  # recovery, not welcome


# --- M2 round-2: server-enforced RF confirmation + recovery UI -------------------------------

def _no_spawn(monkeypatch, svc):
    spawned = []
    monkeypatch.setattr(type(svc), "spawn_auto_install_job",
                        lambda self, *a, **k: (spawned.append(a), ("l", None))[1])
    return spawned


def test_direct_confirm_post_without_staged_state_refused(tmp_path, monkeypatch, web, csrf):
    # Posting arbitrary hidden values (incl. the legacy confirm_rf) with NO staged
    # server-side confirmation: refusal with zero mutation.
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    tok = csrf(c, "/auto-install")
    r = c.post("/auto-install/start", data=_all_form(svc, tok, tx=True,
                                                     confirm_rf="yes", confirm_token="f" * 32),
               follow_redirects=True)
    assert b"RF confirmation refused" in r.data
    assert not spawned
    assert ai_mod.read_reservation(Paths(runtime_root=tmp_path))[0] == "absent"


def _staged(csrf, c, svc, source="stable"):
    tok = csrf(c, "/auto-install")
    doc = parse(c.post("/auto-install/start", data=_all_form(svc, tok, source=source, tx=True)).data)
    return doc.field_default("confirm_token"), doc.field_default("_csrf")


def test_confirmation_choice_changes_refused(tmp_path, monkeypatch, web, csrf):
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    # selector changed after confirmation: canonical mismatch -> token consumption refuses
    ctok, tok2 = _staged(csrf, c, svc, source="stable")
    r = c.post("/auto-install/start", data=_all_form(svc, tok2, source="dev", tx=True,
                                                     confirm_token=ctok), follow_redirects=True)
    assert b"RF confirmation refused" in r.data and not spawned
    # tests dropped while TX kept: the coupling rule refuses even earlier (before confirmation)
    ctok, tok2 = _staged(csrf, c, svc, source="stable")
    r = c.post("/auto-install/start", data=_all_form(svc, tok2, source="stable", tests=False,
                                                     tx=True, confirm_token=ctok),
               follow_redirects=True)
    assert b"host tests" in r.data and not spawned
    # TX dropped: a plain non-TX start is legitimate on its own (it does not use the RF confirmation)
    ctok, tok2 = _staged(csrf, c, svc, source="stable")
    c.post("/auto-install/start", data=_all_form(svc, tok2, source="stable", tx=False,
                                                 confirm_token=ctok), follow_redirects=True)


def test_expired_and_malformed_confirmation_refused(tmp_path, monkeypatch, web, csrf):
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    ctok, tok2 = _staged(csrf, c, svc)
    with c.session_transaction() as sess:                        # force expiry
        sess["_auto_install_tx_confirm"] = dict(sess["_auto_install_tx_confirm"], exp=1.0)
    r = c.post("/auto-install/start", data=_all_form(svc, tok2, source="stable", tx=True,
                                                     confirm_token=ctok), follow_redirects=True)
    assert b"expired" in r.data and not spawned
    ctok, tok2 = _staged(csrf, c, svc)
    with c.session_transaction() as sess:                        # malformed staged state
        sess["_auto_install_tx_confirm"] = "garbage"
    r2 = c.post("/auto-install/start", data=_all_form(svc, tok2, source="stable", tx=True,
                                                      confirm_token=ctok), follow_redirects=True)
    assert b"RF confirmation refused" in r2.data and not spawned


def test_wrong_token_refused_and_consumes_staged_state(tmp_path, monkeypatch, web, csrf):
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    ctok, tok2 = _staged(csrf, c, svc)
    r = c.post("/auto-install/start", data=_all_form(svc, tok2, source="stable", tx=True,
                                                     confirm_token="0" * 32), follow_redirects=True)
    assert b"RF confirmation refused" in r.data and not spawned
    # single-use: the staged state was consumed by the failed attempt — the REAL token
    # no longer works either (start again from the form)
    r2 = c.post("/auto-install/start", data=_all_form(svc, tok2, source="stable", tx=True,
                                                      confirm_token=ctok), follow_redirects=True)
    assert b"RF confirmation refused" in r2.data and not spawned


@pytest.mark.contract
def test_dead_reservation_shows_ack_button_and_recovers(tmp_path, web, csrf):
    # Dead reservation evidence with an ABSENT run marker: the page still shows the
    # acknowledgement control and the POST recovery works.
    paths = Paths(runtime_root=tmp_path)
    dead = {"starttime": 1, "pgid": 1, "sid": 1, "exec": "/bin/false",
            "argv_fp": "x", "argv_len": 1}
    ok, _ = ai_mod.write_reservation(paths, "9" * 32, 999999, dead, phase="spawned")
    assert ok
    c, svc = _client(web, tmp_path)
    body = c.get("/auto-install").data.decode()
    assert "Acknowledge" in body and "reservation" in body
    tok = csrf(c, "/auto-install")
    r = c.post("/auto-install/ack", data={"_csrf": tok}, follow_redirects=True)
    assert b"acknowledged" in r.data
    assert ai_mod.read_reservation(paths)[0] == "absent"
    assert "Acknowledge &amp; recover" not in c.get("/auto-install").data.decode()


@pytest.mark.contract
@pytest.mark.safety("RF-TX-opt-in")
def test_confirmed_tx_post_refused_without_callsign(tmp_path, web, csrf):
    # The RF disclosure page may render, but the CONFIRMED POST refuses before any child
    # is spawned when no callsign is configured (spawn_auto_install_job gate) — zero mutation.
    c, svc = _client(web, tmp_path)                                   # no callsign configured
    ctok, tok2 = _staged(csrf, c, svc, source="pinned")                # disclosure still renders
    r = c.post("/auto-install/start", data=_all_form(svc, tok2, source="pinned", tx=True,
                                                     confirm_token=ctok), follow_redirects=True)
    assert b"callsign" in r.data                                 # typed refusal shown
    assert ai_mod.read_reservation(Paths(runtime_root=tmp_path))[0] == "absent"
    assert svc.auto_install_status() is None                             # no marker either


def test_unbootstrapped_root_web_post_refuses_zero_mutation(tmp_path, web, csrf):
    absent = tmp_path / "absent-root"
    svc = ControllerService(system=FakeSystem(cmdlines_data={}).system,
                            paths=Paths(runtime_root=absent))
    c = web(service_factory=lambda: svc)
    tok = csrf(c, "/auto-install")
    r = c.post("/auto-install/start", data={"_csrf": tok, "source": "pinned",
                                           "tests": "yes"}, follow_redirects=True)
    assert b"not bootstrapped" in r.data
    assert not absent.exists()                                   # ZERO runtime mutation


def test_orphan_risk_page_requires_confirmation_checkbox(tmp_path, web, csrf):
    paths = Paths(runtime_root=tmp_path)
    assert ai_mod.write_orphan_risk(paths, "8" * 32, 4242,
                                      "cessation unproven", None)
    c, svc = _client(web, tmp_path)
    body = c.get("/auto-install").data.decode()
    assert "ORPHAN RISK" in body and "4242" in body              # pid + reason surfaced
    assert 'name="confirm_orphan"' in body                       # explicit confirmation
    tok = csrf(c, "/auto-install")
    r = c.post("/auto-install/ack", data={"_csrf": tok}, follow_redirects=True)
    assert b"confirmation" in r.data                             # refused without it
    assert ai_mod.read_reservation(paths)[0] == "valid"
    r2 = c.post("/auto-install/ack", data={"_csrf": tok, "confirm_orphan": "yes"},
                follow_redirects=True)
    assert b"acknowledged" in r2.data
    assert ai_mod.read_reservation(paths)[0] == "absent"


@pytest.mark.needs_session
def test_starting_card_shown_after_spawn_before_marker(tmp_path, web):
    # LIVE FINDING: after the POST nothing appeared until the driver wrote its marker
    # (double-clicks -> 'already reserved'). A live reservation with no marker now
    # renders an immediate 'Run starting…' card with polling armed.
    from lhpc.core import procident
    ident = procident.proc_identity(os.getpid())
    ok, _ = ai_mod.write_reservation(Paths(runtime_root=tmp_path), "7" * 32,
                                       os.getpid(), ident, phase="spawned")
    assert ok
    c, svc = _client(web, tmp_path)
    body = c.get("/auto-install").data.decode()
    assert "Run starting" in body and 'id="ai-run"' in body
    assert "auto_install.js" in body                                     # polling armed


def test_auto_install_page_preselects_no_dev(tmp_path, web):
    # Once the page's default; since the binary channel no stack defaults to the branch tip
    # (test_default_channel_is_never_the_branch_tip), so neither a row nor the "All" select
    # may show "Development" as chosen (C2, 2026-09-27).
    c, _ = _client(web, tmp_path)
    doc = parse(c.get("/auto-install").data.decode())
    assert doc.find("option", value="dev")                              # the choice is offered…
    assert not any(o.has_attr("selected") for o in doc.find("option", value="dev"))   # …never chosen


@pytest.mark.needs_session
def test_starting_card_shown_in_spawning_phase(tmp_path, web):
    # The POST redirect lands within milliseconds — while the reservation is still in
    # phase 'spawning'. The card must show then too (LIVE FINDING: fast browsers got a
    # static page and had to reload manually).
    from lhpc.core import procident
    ident = procident.proc_identity(os.getpid())
    ok, _ = ai_mod.write_reservation(Paths(runtime_root=tmp_path), "8" * 32,
                                       os.getpid(), ident, phase="spawning")
    assert ok
    c, svc = _client(web, tmp_path)
    body = c.get("/auto-install").data.decode()
    assert "Run starting" in body and 'data-run-expect="' + "8" * 32 + '"' in body
    assert "auto_install.js" in body


@pytest.mark.needs_session
def test_starting_card_shown_over_old_terminal_marker(tmp_path, web):
    # LIVE FINDING (user): after a PREVIOUS completed run its terminal marker is still
    # on disk — the page showed only the old collapsed card, no poller, and the new
    # run's table needed a manual reload. A live reservation for a DIFFERENT run over a
    # terminal marker now renders the starting card and suppresses the old card.
    from lhpc.core import procident
    paths = Paths(runtime_root=tmp_path)
    m = ai_mod.new_marker("a" * 32, "install", "dev", True, False,
                            [{"id": "daemon", "name": "d"}])
    m["state"] = "completed"
    m["finished_at"] = "2026-07-05T00:00:00Z"
    assert ai_mod.write_marker(paths, m)
    ident = procident.proc_identity(os.getpid())
    ok, _ = ai_mod.write_reservation(paths, "b" * 32, os.getpid(), ident,
                                       phase="spawning")
    assert ok
    c, svc = _client(web, tmp_path)
    body = c.get("/auto-install").data.decode()
    assert "Run starting" in body
    assert 'data-run-expect="' + "b" * 32 + '"' in body
    assert "Last run " + "a" * 8 not in body                     # old card suppressed
    assert body.count('id="ai-run"') == 1                      # single poller anchor
    assert "auto_install.js" in body


def _seed_running_marker(paths, run_id="c" * 32):
    m = ai_mod.new_marker(run_id, "install", "dev", True, False,
                            [{"id": "daemon", "name": "LoRaHAM Daemon"},
                             {"id": "kiss", "name": "LoRaHAM KISS"}])
    m["state"] = "running"
    assert ai_mod.write_marker(paths, m)
    return m


def _register_log(paths, m, run_id, base, title, content=None):
    """Register a run-owned component log the way the driver does: append the durable
    descriptor to the marker AND (optionally) write the run-specific file."""
    log = ai_mod.component_log_name(run_id, base)
    m["component_logs"].append({"title": title, "log": log})
    assert ai_mod.write_marker(paths, m)
    if content is not None:
        (paths.runtime_root / "logs").mkdir(exist_ok=True)
        (paths.runtime_root / "logs" / log).write_text(content)
    return log


def test_component_log_stream_frames_and_advances(tmp_path, web):
    # Ordered, run-owned descriptors: ASCII-framed titles, drained log advances to the
    # successor, live tail keeps the cursor — all from the marker, not mtime/glob.
    paths = Paths(runtime_root=tmp_path)
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    _register_log(paths, m, rid, "build-loraham-daemon", "LoRaHAM Daemon — Build log",
                  "daemon build output\n")
    _register_log(paths, m, rid, "build-loraham-kiss-tnc", "LoRaHAM KISS — Build log",
                  "kiss build ok\n")
    c, svc = _client(web, tmp_path)
    out = svc.auto_install_component_log_chunk(rid, 0, 0)
    assert "+====" in out["data"]                                # ASCII frame
    assert "LoRaHAM Daemon" in out["data"] and "Build log" in out["data"]
    assert "daemon build output" in out["data"]
    assert "kiss build ok" in out["data"]                        # advanced to successor
    assert out["index"] >= 1
    log2 = ai_mod.component_log_name(rid, "build-loraham-kiss-tnc")
    with (tmp_path / "logs" / log2).open("a") as f:
        f.write("more output\n")
    out2 = svc.auto_install_component_log_chunk(rid, out["index"], out["offset"])
    assert "more output" in out2["data"]
    assert "daemon build output" not in out2["data"]             # no re-send


def test_prior_run_generic_log_never_appears(tmp_path, web):
    # a prior run left generic build-<comp>.log files; the new run's descriptors point
    # at RUN-SPECIFIC names, so the prior content can never appear in the new run's stream.
    paths = Paths(runtime_root=tmp_path)
    logs = tmp_path / "logs"; logs.mkdir()
    (logs / "build-loraham-daemon.log").write_text("PRIOR RUN CONTENT\n")   # old generic
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    c, svc = _client(web, tmp_path)
    # new run started, NO component log registered yet -> stream contains no prior text
    out = svc.auto_install_component_log_chunk(rid, 0, 0)
    assert "PRIOR RUN CONTENT" not in out["data"]
    assert out["data"] == ""
    # once the run registers+creates its own run-specific log, ONLY that appears
    _register_log(paths, m, rid, "build-loraham-daemon", "LoRaHAM Daemon — Build log",
                  "THIS RUN\n")
    out = svc.auto_install_component_log_chunk(rid, 0, 0)
    assert "THIS RUN" in out["data"]
    assert "PRIOR RUN CONTENT" not in out["data"]


def test_immediately_consecutive_run_no_prior_evidence(tmp_path, web):
    # a completed prior run HAS component logs; a new run begins within the same
    # second (former 2s mtime window). Before the new run creates its own log, its API
    # response contains none of the prior run's text or frame.
    paths = Paths(runtime_root=tmp_path)
    prev = "a" * 32
    mp = ai_mod.new_marker(prev, "install", "dev", True, False,
                             [{"id": "daemon", "name": "LoRaHAM Daemon"}])
    mp["state"] = "completed"
    _register_log(paths, mp, prev, "build-loraham-daemon", "LoRaHAM Daemon — Build log",
                  "PRIOR OUTPUT\n")
    # new run, same wall-clock second, brand-new run_id, empty component_logs
    rid = "c" * 32
    _seed_running_marker(paths, rid)
    c, svc = _client(web, tmp_path)
    out = svc.auto_install_component_log_chunk(rid, 0, 0)
    assert out["data"] == "" and "PRIOR OUTPUT" not in out["data"]
    assert "+====" not in out["data"]                            # no frame from prior run
    # prior run's log cannot alter the new run's list
    assert svc._auto_install_component_log_list(svc.auto_install_status()) == []


def test_component_log_cursor_stable_with_identical_timestamps(tmp_path, web):
    # ordering comes from the durable list, not timestamps — two logs sharing an
    # mtime keep a stable order and never reorder an already-emitted index.
    import os
    paths = Paths(runtime_root=tmp_path)
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    a = _register_log(paths, m, rid, "build-radiolib", "RadioLib — Build log", "radiolib\n")
    b = _register_log(paths, m, rid, "build-loraham-daemon", "LoRaHAM Daemon — Build log",
                      "daemon\n")
    same = 1700000000.0
    os.utime(paths.runtime_root / "logs" / a, (same, same))
    os.utime(paths.runtime_root / "logs" / b, (same, same))       # identical mtime
    c, svc = _client(web, tmp_path)
    lst = svc._auto_install_component_log_list(svc.auto_install_status())
    assert [x[1] for x in lst] == [a, b]                          # registration order kept
    # streaming index 0 then advancing never reorders
    out = svc.auto_install_component_log_chunk(rid, 0, 0)
    assert out["data"].index("radiolib") < out["data"].index("daemon")


def test_component_log_stream_rejects_wrong_run(tmp_path, web):
    paths = Paths(runtime_root=tmp_path)
    _seed_running_marker(paths)
    c, svc = _client(web, tmp_path)
    out = svc.auto_install_component_log_chunk("f" * 32, 0, 0)
    assert out == {"index": 0, "offset": 0, "data": ""}


def test_api_and_template_carry_component_log_window(tmp_path, monkeypatch, web):
    paths = Paths(runtime_root=tmp_path)
    _seed_running_marker(paths)
    (tmp_path / "logs").mkdir()
    (tmp_path / "logs" / ("auto-install-" + "c" * 8 + ".log")).write_text("x")
    c, svc = _client(web, tmp_path)
    monkeypatch.setattr(type(svc), "auto_install_running", lambda self: True)
    r = c.get("/api/auto-install?offset=0&ci=0&co=0").get_json()
    assert "complog" in r and set(r["complog"]) == {"index", "offset", "data"}
    body = c.get("/auto-install").data.decode()
    assert 'id="ai-complog"' in body                           # second window
    assert "logbox-half" in body                                 # main window halved


def _seed_completed_marker(paths, run_id="a" * 32):
    m = ai_mod.new_marker(run_id, "install", "dev", True, False,
                            [{"id": "daemon", "name": "LoRaHAM Daemon"}])
    m["state"] = "completed"
    m["finished_at"] = "2026-07-05T00:00:00Z"
    assert ai_mod.write_marker(paths, m)
    return m


def test_historical_run_seeds_component_log_window(tmp_path, web):
    # The collapsed "Last run" card now carries the SAME detailed per-component window as a live
    # run — seeded server-side (no JS), HTML-escaped, exactly one #ai-complog.
    paths = Paths(runtime_root=tmp_path)
    rid = "a" * 32
    m = _seed_completed_marker(paths, rid)
    _register_log(paths, m, rid, "build-loraham-daemon", "LoRaHAM Daemon — Build log",
                  "daemon build output\n")
    _register_log(paths, m, rid, "test-loraham-daemon", "LoRaHAM Daemon — Test log",
                  "test says <b>hi</b>\n")                        # untrusted HTML-ish content
    c, svc = _client(web, tmp_path)
    body = c.get("/auto-install").data.decode()
    assert "Last run " + "a" * 8 in body                          # collapsed historical card
    assert body.count('id="ai-complog"') == 1                   # exactly one window
    assert "LoRaHAM Daemon — Build log" in body                   # framed titles seeded
    assert "daemon build output" in body                          # component content seeded
    assert "test says &lt;b&gt;hi&lt;/b&gt;" in body              # HTML-ESCAPED, not raw
    assert "test says <b>hi</b>" not in body


def test_component_log_seed_is_byte_capped(tmp_path, web):
    # A huge build log must not bloat the page: the seed is front-trimmed to the cap with a notice.
    from lhpc.core.services import ControllerService
    paths = Paths(runtime_root=tmp_path)
    rid = "a" * 32
    m = _seed_completed_marker(paths, rid)
    cap = ControllerService._COMPLOG_SEED_MAX_BYTES
    _register_log(paths, m, rid, "build-loraham-daemon", "big build",
                  ("line\n" * ((cap // 5) + 60000)))             # comfortably over the cap
    c, svc = _client(web, tmp_path)
    seed = svc.auto_install_component_log_seed(rid)
    assert len(seed) <= cap                                       # bounded
    assert "[… older output trimmed …]" in seed                  # visible truncation notice


def test_running_run_complog_empty_and_keeps_js(tmp_path, monkeypatch, web):
    # A live run: the window is present but NOT pre-seeded (auto_install.js fills it); JS still loaded.
    paths = Paths(runtime_root=tmp_path)
    _seed_running_marker(paths)
    c, svc = _client(web, tmp_path)
    monkeypatch.setattr(type(svc), "auto_install_running", lambda self: True)
    body = c.get("/auto-install").data.decode()
    assert 'id="ai-complog"></pre>' in body                     # present but empty (no seed)
    assert "auto_install.js" in body                                      # live poller still loaded


def test_spawn_refusal_output_is_shown(tmp_path, web):
    # LIVE FINDING: a spawned driver that REFUSES pre-claim (components running) exited
    # with its reason only in its own log — the page silently kept the starting card.
    # /auto-install?spawn=<run_id> now shows that run's output as a refusal card.
    rid = "d" * 32
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / f"auto-install-{rid[:8]}.log").write_text(
        "ERR   Refusing to start the auto-install run: component(s) are running\n")
    c, svc = _client(web, tmp_path)
    body = c.get(f"/auto-install?spawn={rid}").data.decode()
    assert "Run could not start" in body
    assert "Refusing to start the auto-install run" in body


def test_spawn_param_ignored_when_marker_matches(tmp_path, web):
    # Once the marker for that run exists, the ?spawn param must NOT show a refusal.
    rid = "c" * 32
    paths = Paths(runtime_root=tmp_path)
    _seed_running_marker(paths, run_id=rid)
    logs = tmp_path / "logs"
    logs.mkdir(parents=True)
    (logs / f"auto-install-{rid[:8]}.log").write_text("normal run output\n")
    c, svc = _client(web, tmp_path)
    body = c.get(f"/auto-install?spawn={rid}").data.decode()
    assert 'id="ai-complog"' in body and "Run could not start" not in body      # the run's own card stands there


@pytest.mark.needs_session
def test_api_reports_spawn_liveness(tmp_path, web):
    from lhpc.core import procident
    c, svc = _client(web, tmp_path)
    r = c.get("/api/auto-install?offset=0").get_json()
    assert r["spawn_live"] is False                              # nothing reserved
    ident = procident.proc_identity(os.getpid())
    ok, _ = ai_mod.write_reservation(Paths(runtime_root=tmp_path), "e" * 32,
                                       os.getpid(), ident, phase="spawning")
    assert ok
    r = c.get("/api/auto-install?offset=0").get_json()
    assert r["spawn_live"] is True                               # live spawn visible


def test_component_log_headers_emitted_exactly_once(tmp_path, web):
    # An EMPTY registered log (descriptor exists, file not yet written) must not re-frame
    # its header on every poll; the frame rides with the file's first bytes.
    paths = Paths(runtime_root=tmp_path)
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    log = _register_log(paths, m, rid, "build-loraham-daemon",
                        "LoRaHAM Daemon — Build log", content=None)   # registered, no file
    (tmp_path / "logs").mkdir(exist_ok=True)
    f = tmp_path / "logs" / log
    f.write_text("")                                             # live tail, no bytes yet
    c, svc = _client(web, tmp_path)
    ci = co = 0
    for _ in range(3):
        out = svc.auto_install_component_log_chunk(rid, ci, co)
        assert out["data"] == ""                                 # NO header spam
        ci, co = out["index"], out["offset"]
    f.write_text("first output\n")
    out = svc.auto_install_component_log_chunk(rid, ci, co)
    assert out["data"].count("LoRaHAM Daemon") == 1              # header once
    assert "first output" in out["data"]
    ci, co = out["index"], out["offset"]
    out = svc.auto_install_component_log_chunk(rid, ci, co)
    assert out["data"] == ""                                     # no re-header, no re-send


def test_component_log_list_is_append_only_from_marker(tmp_path, web):
    # The list is derived ONLY from the marker's durable descriptors, in registration
    # order — a newly registered log only ever appends at the END; earlier indices are
    # identical across polls regardless of build-vs-manifest ordering or timestamps.
    paths = Paths(runtime_root=tmp_path)
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    _register_log(paths, m, rid, "build-loraham-kiss-tnc", "LoRaHAM KISS — Build log",
                  "kiss\n")                                      # registered FIRST
    c, svc = _client(web, tmp_path)
    first = svc._auto_install_component_log_list(svc.auto_install_status())
    _register_log(paths, m, rid, "build-loraham-daemon", "LoRaHAM Daemon — Build log",
                  "daemon\n")                                    # registered SECOND
    second = svc._auto_install_component_log_list(svc.auto_install_status())
    assert second[:len(first)] == first                          # append-only: prefix stable
    assert [x[1] for x in second] == [
        ai_mod.component_log_name(rid, "build-loraham-kiss-tnc"),
        ai_mod.component_log_name(rid, "build-loraham-daemon")]


# --- component-log GET/API must fail closed, never HTTP 500, never follow unsafe -----------

def test_api_auto_install_200_with_symlinked_logs_dir(tmp_path, web):
    # a symlinked logs/ parent must never raise through the GET route.
    import os
    paths = Paths(runtime_root=tmp_path)
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    _register_log(paths, m, rid, "build-loraham-daemon", "LoRaHAM Daemon — Build log",
                  content=None)
    import tempfile
    outside = Path(tempfile.mkdtemp(dir=tmp_path.parent))                            # genuinely OUTSIDE runtime root
    (outside / ai_mod.component_log_name(rid, "build-loraham-daemon")).write_text("SECRET\n")
    os.symlink(outside, tmp_path / "logs")                        # logs/ -> outside
    c, svc = _client(web, tmp_path)
    r = c.get(f"/api/auto-install?run_id={rid}&ci=0&co=0")
    assert r.status_code == 200                                   # no 500
    d = r.get_json()
    assert isinstance(d, dict) and "complog" in d                # valid JSON
    assert "SECRET" not in json.dumps(d)                         # symlinked dir NOT followed


def test_api_auto_install_200_with_unsafe_component_log_leaf(tmp_path, web):
    # a component-log LEAF swapped to a symlink pointing outside must not be read;
    # the section returns a bounded, valid safe state (never a 500, never the target).
    import os
    paths = Paths(runtime_root=tmp_path)
    import tempfile
    logs = tmp_path / "logs"; logs.mkdir()
    secret = Path(tempfile.mkdtemp(dir=tmp_path.parent)) / "secret.txt"             # genuinely OUTSIDE runtime root
    secret.write_text("TOP SECRET\n")
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    log = _register_log(paths, m, rid, "build-loraham-daemon", "LoRaHAM Daemon — Build log",
                        content=None)
    os.symlink(secret, logs / log)                               # leaf is a symlink -> outside
    c, svc = _client(web, tmp_path)
    r = c.get(f"/api/auto-install?run_id={rid}&ci=0&co=0")
    assert r.status_code == 200
    d = r.get_json()
    assert "TOP SECRET" not in json.dumps(d)                     # never followed/read
    cl = d["complog"]
    assert isinstance(cl, dict) and isinstance(cl.get("data"), str)
    # single unsafe leaf with no successor -> explicit safe error state, bounded
    assert cl.get("error")                                       # actionable safe error
    # direct call: unsafe leaf yields the unreadable sentinel, never raises
    assert svc._read_named_log_chunk(log, 0, 1024)[0] == -1


def test_auto_install_page_200_and_no_500_paths(tmp_path, web):
    # /auto-install remains GET-safe (HTTP 200) even with a live marker present.
    paths = Paths(runtime_root=tmp_path)
    _seed_running_marker(paths, "c" * 32)
    c, _ = _client(web, tmp_path)
    assert c.get("/auto-install").status_code == 200


def test_read_named_log_chunk_rejects_traversal_names(tmp_path, web):
    # path CONSTRUCTION failures (separators/..) fail closed, never raise.
    c, svc = _client(web, tmp_path)
    for bad in ("../../etc/passwd", "a/b.log", "..", "x\x00y.log"):
        assert svc._read_named_log_chunk(bad, 0, 1024) == (-1, "", 0)


# --- component logs bound to the FULL 32-hex run id (no 8-hex-prefix aliasing) -------------

def test_full_run_id_binding_no_eight_hex_alias(tmp_path, web):
    # two DISTINCT run ids sharing their first eight hex chars must not alias the same
    # component-log names, and run B's stream must never show run A's retained log.
    run_a = "aaaaaaaa" + "1" * 24                                # first 8 = aaaaaaaa
    run_b = "aaaaaaaa" + "2" * 24                                # same first 8, diff suffix
    assert run_a[:8] == run_b[:8] and run_a != run_b
    paths = Paths(runtime_root=tmp_path)
    # run A: completed, with a retained component log
    ma = ai_mod.new_marker(run_a, "install", "dev", True, False,
                             [{"id": "daemon", "name": "LoRaHAM Daemon"}])
    ma["state"] = "completed"
    log_a = _register_log(paths, ma, run_a, "build-loraham-daemon",
                          "LoRaHAM Daemon — Build log", "RUN-A OUTPUT\n")
    # the two derived filenames differ
    log_b = ai_mod.component_log_name(run_b, "build-loraham-daemon")
    assert log_a != log_b
    assert not ai_mod.is_component_log_for(run_a, log_b)       # A does not own B's name
    assert not ai_mod.is_component_log_for(run_b, log_a)       # B does not own A's name
    # run B begins (same first 8), NO component log yet
    _seed_running_marker(paths, run_b)
    c, svc = _client(web, tmp_path)
    out = svc.auto_install_component_log_chunk(run_b, 0, 0)
    assert out["data"] == ""                                     # neither A's text ...
    assert "RUN-A OUTPUT" not in out["data"] and "+====" not in out["data"]  # ... nor A's frame
    assert svc._auto_install_component_log_list(svc.auto_install_status()) == []  # A cannot alter B's list


# --- PRIMARY run-log GET path is fail-closed too (page + API), external target ------------

def _external_logs_symlink(tmp_path, run_id, text):
    """Point tmp_path/logs at a directory genuinely OUTSIDE the runtime root that holds a
    primary run log with recognisable secret text. Returns the outside dir."""
    import os, tempfile
    outside = Path(tempfile.mkdtemp(dir=tmp_path.parent))
    (outside / (ai_mod.log_name_for(run_id) + ".log")).write_text(text + "\n")
    os.symlink(outside, tmp_path / "logs")
    return outside


def test_primary_auto_install_log_fail_closed_direct(tmp_path, web):
    # auto_install_log_chunk must not raise and must not read an escaping-symlink target.
    rid = "c" * 32
    _seed_running_marker(Paths(runtime_root=tmp_path), rid)
    _external_logs_symlink(tmp_path, rid, "PRIMARY-SECRET-XYZ")
    c, svc = _client(web, tmp_path)
    res = svc.auto_install_log_chunk(rid, 0)
    assert isinstance(res, dict) and res.get("error")           # explicit safe error
    assert "PRIMARY-SECRET-XYZ" not in json.dumps(res)          # target never read


def test_api_auto_install_200_with_escaping_primary_log(tmp_path, web):
    # /api/auto-install stays 200 + valid JSON; neither log nor complog leaks the secret.
    rid = "c" * 32
    m = _seed_running_marker(Paths(runtime_root=tmp_path), rid)
    _register_log(Paths(runtime_root=tmp_path), m, rid, "build-loraham-daemon",
                  "LoRaHAM Daemon — Build log", content=None)
    _external_logs_symlink(tmp_path, rid, "PRIMARY-SECRET-XYZ")
    c, svc = _client(web, tmp_path)
    r = c.get("/api/auto-install?ci=0&co=0")
    assert r.status_code == 200                                  # no 500
    d = r.get_json()
    assert isinstance(d, dict) and "log" in d and "complog" in d
    assert "PRIMARY-SECRET-XYZ" not in json.dumps(d)            # not in log OR complog
    assert d["log"].get("error")                                # primary log: safe error


def test_auto_install_page_200_with_escaping_primary_log(tmp_path, web):
    # /auto-install page stays 200 with an escaping logs/ symlink (interrupted marker).
    rid = "d" * 32
    paths = Paths(runtime_root=tmp_path)
    m = ai_mod.new_marker(rid, "install", "dev", True, False,
                            [{"id": "daemon", "name": "LoRaHAM Daemon"}])
    m["state"] = "running"                                       # dead -> read-derived interrupted
    assert ai_mod.write_marker(paths, m)
    _external_logs_symlink(tmp_path, rid, "PRIMARY-SECRET-XYZ")
    c, _ = _client(web, tmp_path)
    resp = c.get("/auto-install")
    assert resp.status_code == 200
    assert b"PRIMARY-SECRET-XYZ" not in resp.data


# --- prune_logs() must be fail-closed for an escaping/unsafe logs/ parent -----------------

def test_prune_logs_fail_closed_escaping_symlink(tmp_path, web):
    # a logs/ symlink escaping the runtime root must not raise from prune_logs()
    # (the logs-root resolution was outside the guard and could 500 via build()/
    # spawn_web_job()); the external target is never read or deleted.
    import tempfile
    outside = Path(tempfile.mkdtemp(dir=tmp_path.parent))
    victim = outside / "old-external.log"; victim.write_text("EXTERNAL-SECRET\n")
    os.symlink(outside, tmp_path / "logs")                       # logs/ -> outside
    c, svc = _client(web, tmp_path)
    n = svc.prune_logs()                                         # must NOT raise
    assert isinstance(n, int) and n == 0                         # safe result, deleted nothing
    assert victim.exists() and victim.read_text() == "EXTERNAL-SECRET\n"   # untouched


def test_prune_logs_missing_dir_is_safe(tmp_path, web):
    # an absent logs/ directory is an ordinary OSError, handled safely.
    c, svc = _client(web, tmp_path)                                   # no logs/ created
    assert svc.prune_logs() == 0


def test_build_reaching_prune_returns_typed_not_500(tmp_path, web):
    # a normal build path that reaches prune_logs() with an escaping
    # logs/ symlink returns a typed ActionResult, never raising (which would surface as
    # HTTP 500 on the web mutation path).
    import tempfile
    from lhpc.core.services import ActionResult
    (tmp_path / "src" / "loraham-voice").mkdir(parents=True)
    outside = Path(tempfile.mkdtemp(dir=tmp_path.parent)); (outside / "x.log").write_text("EXTERNAL-SECRET\n")
    os.symlink(outside, tmp_path / "logs")
    c, svc = _client(web, tmp_path)
    res = svc.build("voice", apply=True)                         # reaches prune_logs()
    assert isinstance(res, ActionResult)                        # typed, not a raise/500
    assert (outside / "x.log").read_text() == "EXTERNAL-SECRET\n"   # nothing external touched


def test_get_routes_200_with_escaping_logs_during_run(tmp_path, web):
    # /auto-install and /api/auto-install stay 200 and never leak the
    # external content, even with an escaping logs/ symlink alongside a live marker.
    import tempfile
    rid = "c" * 32
    _seed_running_marker(Paths(runtime_root=tmp_path), rid)
    outside = Path(tempfile.mkdtemp(dir=tmp_path.parent))
    (outside / (ai_mod.log_name_for(rid) + ".log")).write_text("EXTERNAL-SECRET\n")
    os.symlink(outside, tmp_path / "logs")
    c, _ = _client(web, tmp_path)
    page = c.get("/auto-install")
    api = c.get("/api/auto-install?ci=0&co=0")
    assert page.status_code == 200 and api.status_code == 200
    assert b"EXTERNAL-SECRET" not in page.data
    assert "EXTERNAL-SECRET" not in json.dumps(api.get_json())


def test_prune_logs_normal_retention_preserves_live_auto_install_logs(tmp_path, web, fake_clock):
    # a SAFE runtime-owned logs/ still prunes eligible old logs by the
    # count budget while preserving the LIVE auto-install run's component logs (full-run prefix).
    paths = Paths(runtime_root=tmp_path)
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    live = _register_log(paths, m, rid, "build-loraham-daemon",
                         "LoRaHAM Daemon — Build log", "live\n")   # live auto-install component log
    c, svc = _client(web, tmp_path)
    logs = tmp_path / "logs"
    now = fake_clock.time()
    # create many old unrelated runtime logs (exceed the retention count budget)
    for i in range(svc.LOG_RETENTION + 10):
        f = logs / f"old-{i}.log"; f.write_text("x" * 10)
        os.utime(f, (now - 10000 - i, now - 10000 - i))            # older than the live log
    os.utime(logs / live, (now, now))                             # live log is newest
    removed = svc.prune_logs()
    assert removed > 0                                            # eligible old logs pruned
    assert (logs / live).exists()                                # live auto-install log PRESERVED


# --- prune retention must skip non-regular entries & fail-closed ephemeral dirs -----

def test_prune_retains_directory_named_log(tmp_path, web, fake_clock):
    # P2-A: a runtime-owned DIRECTORY named `bad.log` must not raise (os.unlink would raise
    # IsADirectoryError) and must not be deleted; eligible old REGULAR logs still prune.
    c, svc = _client(web, tmp_path)
    logs = tmp_path / "logs"; logs.mkdir()
    (logs / "bad.log").mkdir()                                   # directory, not a file
    now = fake_clock.time()
    for i in range(svc.LOG_RETENTION + 5):
        f = logs / f"old-{i}.log"; f.write_text("x" * 20)
        os.utime(f, (now - 1000 - i, now - 1000 - i))
    removed = svc.prune_logs()                                   # must NOT raise
    assert removed > 0                                           # eligible regular logs pruned
    assert (logs / "bad.log").is_dir()                          # directory retained, untouched


def test_prune_non_regular_entries_retained(tmp_path, web, fake_clock):
    # P2-A: a FIFO named `*.log` is non-regular -> never a deletion candidate, no raise.
    c, svc = _client(web, tmp_path)
    logs = tmp_path / "logs"; logs.mkdir()
    fifo = logs / "pipe.log"
    try:
        os.mkfifo(fifo)
    except (OSError, AttributeError):
        return                                                  # platform without mkfifo
    now = fake_clock.time()
    for i in range(svc.LOG_RETENTION + 3):
        f = logs / f"old-{i}.log"; f.write_text("y" * 15)
        os.utime(f, (now - 1000 - i, now - 1000 - i))
    removed = svc.prune_logs()
    assert removed > 0 and fifo.exists()                        # fifo retained, no raise


def test_prune_deletion_refusal_not_counted(tmp_path, monkeypatch, web, fake_clock):
    # P2-A: a deletion that raises (OSError/PathContainmentError — e.g. a leaf swapped to a
    # symlink between stat and unlink) is retained, does not raise, and is NOT counted.
    from lhpc.core import runtime_fs
    from lhpc.core.paths import PathContainmentError
    c, svc = _client(web, tmp_path)
    logs = tmp_path / "logs"; logs.mkdir()
    now = fake_clock.time()
    for i in range(svc.LOG_RETENTION + 6):
        f = logs / f"old-{i}.log"; f.write_text("z" * 12)
        os.utime(f, (now - 1000 - i, now - 1000 - i))
    real_unlink = runtime_fs.unlink
    calls = {"n": 0}
    def flaky_unlink(paths, p):
        calls["n"] += 1
        if calls["n"] == 1:
            raise PathContainmentError("simulated swapped leaf")   # first delete refused
        return real_unlink(paths, p)
    monkeypatch.setattr(runtime_fs, "unlink", flaky_unlink)
    removed = svc.prune_logs()                                   # must NOT raise
    assert removed == calls["n"] - 1                            # the refused delete not counted


def test_prune_ephemeral_escaping_dirs_fail_closed(tmp_path, web):
    # P2-B: state/jobs and state/post each symlinked to a genuinely external dir must not
    # make prune_logs() raise; external sentinel files remain untouched.
    import tempfile
    c, svc = _client(web, tmp_path)
    (tmp_path / "logs").mkdir()
    (tmp_path / "state").mkdir()
    out_jobs = Path(tempfile.mkdtemp(dir=tmp_path.parent)); (out_jobs / "s.py").write_text("SENT-JOBS\n")
    out_post = Path(tempfile.mkdtemp(dir=tmp_path.parent)); (out_post / "s.py").write_text("SENT-POST\n")
    os.symlink(out_jobs, tmp_path / "state" / "jobs")
    os.symlink(out_post, tmp_path / "state" / "post")
    assert svc.prune_logs() == 0                                 # no raise, nothing removed
    assert (out_jobs / "s.py").read_text() == "SENT-JOBS\n"     # external untouched
    assert (out_post / "s.py").read_text() == "SENT-POST\n"


def test_prune_ephemeral_normal_pruning_still_works(tmp_path, web, fake_clock):
    # P2-B: a SAFE state/jobs still prunes eligible old regular launcher files.
    c, svc = _client(web, tmp_path)
    (tmp_path / "logs").mkdir()
    jdir = tmp_path / "state" / "jobs"; jdir.mkdir(parents=True)
    now = fake_clock.time()
    for i in range(svc.LOG_RETENTION + 8):
        f = jdir / f"u{i}.py"; f.write_text("x")
        os.utime(f, (now - 1000 - i, now - 1000 - i))
    (jdir / "not-a-launcher.dir.py").mkdir()                     # non-regular -> retained
    svc.prune_logs()
    assert len(list(jdir.glob("*.py"))) <= svc.LOG_RETENTION + 1  # pruned to budget (+dir)
    assert (jdir / "not-a-launcher.dir.py").is_dir()            # non-regular retained


def test_build_reaching_prune_typed_under_bad_log_dir(tmp_path, web):
    # an applied build reaching prune_logs() with a `bad.log` directory
    # (and escaping ephemeral dirs) returns a typed ActionResult, never raising.
    import tempfile
    from lhpc.core.services import ActionResult
    (tmp_path / "src" / "loraham-voice").mkdir(parents=True)
    logs = tmp_path / "logs"; logs.mkdir()
    (logs / "bad.log").mkdir()
    (tmp_path / "state").mkdir()
    out = Path(tempfile.mkdtemp(dir=tmp_path.parent)); (out / "s.py").write_text("EXT\n")
    os.symlink(out, tmp_path / "state" / "jobs")
    c, svc = _client(web, tmp_path)
    res = svc.build("voice", apply=True)                        # reaches prune_logs()
    assert isinstance(res, ActionResult)                       # typed, not a raise/500
    assert (logs / "bad.log").is_dir() and (out / "s.py").exists()


def test_component_log_not_created_step_waits_no_repeat_frame(tmp_path, web):
    # BUG: a multi-step component registers ALL its step logs up front, but they are
    # created one at a time. A not-yet-created (ABSENT) step must be a WAIT frontier —
    # never framed, never advanced past. Previously absent was treated as "unavailable",
    # so the last registered step's header was re-emitted every poll and earlier steps'
    # content was skipped before it existed.
    paths = Paths(runtime_root=tmp_path)
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    logs = tmp_path / "logs"; logs.mkdir()
    bases = [ai_mod.component_log_name(rid, f"build-meshcom-qemu-{i}") for i in range(4)]
    for i, b in enumerate(bases):
        m["component_logs"].append({"title": f"MeshCom QEMU — Build log (step {i+1}/4)",
                                    "log": b})
    assert ai_mod.write_marker(paths, m)
    c, svc = _client(web, tmp_path)
    # only step 0 exists (running); steps 1-3 absent (not created yet)
    (logs / bases[0]).write_text("setup running\n")
    ci = co = 0
    acc = ""
    for _ in range(5):                                       # poll repeatedly while absent
        d = svc.auto_install_component_log_chunk(rid, ci, co)
        acc += d["data"]; ci, co = d["index"], d["offset"]
    assert acc.count("step 4/4") == 0                        # future step NEVER framed early
    assert acc.count("step 1/4") == 1                        # step 0 framed once
    assert "unavailable" not in acc                          # absent != unavailable
    assert "setup running" in acc
    # now steps create sequentially -> each framed exactly once, content preserved
    (logs / bases[1]).write_text("overlay\n")
    (logs / bases[2]).write_text("openeth\n")
    (logs / bases[3]).write_text("cmake\ncompiling\n")
    for _ in range(6):
        d = svc.auto_install_component_log_chunk(rid, ci, co)
        acc += d["data"]; ci, co = d["index"], d["offset"]
    for step in ("step 1/4", "step 2/4", "step 3/4", "step 4/4"):
        assert acc.count(step) == 1, f"{step} framed {acc.count(step)} times"
    assert "overlay" in acc and "openeth" in acc and "compiling" in acc   # no skipped blocks


def test_component_log_absent_vs_unsafe_distinguished(tmp_path, web):
    # An ABSENT leaf waits (-2); a genuinely UNSAFE leaf (symlink) is framed-unavailable.
    import tempfile
    paths = Paths(runtime_root=tmp_path)
    rid = "c" * 32
    m = _seed_running_marker(paths, rid)
    logs = tmp_path / "logs"; logs.mkdir()
    absent = ai_mod.component_log_name(rid, "build-x")
    m["component_logs"].append({"title": "X", "log": absent})
    assert ai_mod.write_marker(paths, m)
    c, svc = _client(web, tmp_path)
    assert svc._read_named_log_chunk(absent, 0, 10)[0] == -2       # absent sentinel
    outside = Path(tempfile.mkdtemp(dir=tmp_path.parent)) / "secret"; outside.write_text("S\n")
    os.symlink(outside, logs / absent)                            # now a symlink -> unsafe
    assert svc._read_named_log_chunk(absent, 0, 10)[0] == -1       # unsafe sentinel


def test_pages_use_auto_install_label(tmp_path, web):
    c, _ = _client(web, tmp_path)
    doc = parse(c.get("/auto-install").data.decode())
    assert "Auto-install" in doc.find("title")[0].text           # page title renamed
    assert "Auto-install" in [b.text for b in doc.find("button")]        # submit button renamed
    stacks = c.get("/stacks").data.decode()
    assert "This can take several minutes" not in stacks         # deleted on the stacks page


# --- the "All" master row vs per-stack channels --------------------------------------------------

def test_row_selects_only_offer_allowed_channels(tmp_path, monkeypatch, web):
    """Server side of the same rule: a row renders ONLY its stack's channels, so a stack with
    no published artifact has no 'binary' option at all."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    body = web(service_factory=lambda: svc).get("/auto-install").get_data(as_text=True)
    import re
    for sid, expect_binary in (("daemon", True), ("kiss", False)):
        m = re.search(rf'name="version:{sid}"(.*?)</select>', body, re.S)
        assert m, sid
        assert ('value="binary"' in m.group(1)) is expect_binary, sid


def test_rows_expose_their_capabilities_for_the_script(tmp_path, monkeypatch, web):
    """The script needs the stack's OWN testability to tell "no host test" from "binary chosen"
    — otherwise switching back to source could never re-enable the box."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    monkeypatch.setattr(ControllerService, "binary_target", lambda self: "aarch64-trixie")
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    body = web(service_factory=lambda: svc).get("/auto-install").get_data(as_text=True)
    import re
    rows = re.findall(r'<tr[^>]*data-stack="[^"]+"[^>]*>', body)
    assert len(rows) == len(svc.stacks()), "a row per stack, or the loop below proves nothing"
    for row in rows:
        assert "data-testable=" in row and "data-txcapable=" in row


def test_all_version_select_claims_no_channel_by_default(tmp_path, web):
    # The "All" row's version select showed "Development" as selected while every stack's own
    # row preselected binary or pinned (image test 2026-09-27, C2). It is an ACTION now (audit 4,
    # round 1): it rests on the placeholder "Set all versions…" (value "", never submitted), offers
    # "Each stack's default" as its own option, and preselects no channel.
    c, _ = _client(web, tmp_path)
    doc = parse(c.get("/auto-install").data.decode())
    opts = doc.within(doc.by_id("ai-all-version")).find("option")
    chosen = [o for o in opts if o.has_attr("selected")]
    assert [(o["value"], o.text) for o in chosen] == [("", "Set all versions…")]
    assert [(o["value"], o.text) for o in opts[:2]] == [("", "Set all versions…"), ("default", "Each stack's default")]
    assert {"binary", "pinned", "dev", "stable"} <= {o["value"] for o in opts}


# ---- C06: an RF confirmation starts ONE run, within THE LIMIT in app.py (the session is a signed cookie) --
def _confirmed(csrf, c, svc):
    """Stage a confirmation; return (the confirmed form, the session cookie that carries it)."""
    ctok, tok2 = _staged(csrf, c, svc)
    return (_all_form(svc, tok2, source="stable", tx=True, confirm_token=ctok),
            c.get_cookie("session").value)


def test_a_replayed_confirmation_cookie_starts_no_second_run(tmp_path, monkeypatch, web, csrf):
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    form, staged_cookie = _confirmed(csrf, c, svc)
    c.post("/auto-install/start", data=form)
    assert len(spawned) == 1
    c.set_cookie("session", staged_cookie)             # the SAME staged cookie, sent again
    r = c.post("/auto-install/start", data=form, follow_redirects=True)
    assert len(spawned) == 1
    assert b"already used" in r.data


def test_two_simultaneous_uses_of_one_confirmation_start_once(tmp_path, monkeypatch, web, csrf):
    import threading
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    form, staged_cookie = _confirmed(csrf, c, svc)
    clients = [c.application.test_client() for _ in range(2)]   # the SAME app: one process
    for k in clients:
        k.set_cookie("session", staged_cookie)
    gate = threading.Barrier(2)

    def post(k):
        gate.wait()
        k.post("/auto-install/start", data=form)
    threads = [threading.Thread(target=post, args=(k,)) for k in clients]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(spawned) == 1


def test_a_confirmation_staged_before_a_restart_is_refused(tmp_path, monkeypatch, web, csrf):
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    form, cookie = _confirmed(csrf, c, svc)
    restarted = web(service_factory=lambda: svc)       # a new web process: same box, same secret key
    restarted.set_cookie("session", cookie)
    r = restarted.post("/auto-install/start", data=form, follow_redirects=True)
    assert not spawned and b"before the console restarted" in r.data


@pytest.mark.parametrize("refusal", ["already-used", "before-restart"])
def test_a_refused_confirmation_leaves_the_used_set_unchanged(tmp_path, monkeypatch, web, csrf,
                                                              refusal):
    c, svc = _client(web, tmp_path)
    _no_spawn(monkeypatch, svc)
    form, staged_cookie = _confirmed(csrf, c, svc)
    if refusal == "already-used":
        c.post("/auto-install/start", data=form)                   # the first, valid use
    else:
        c = web(service_factory=lambda: svc)                       # staged before a restart
    c.set_cookie("session", staged_cookie)                         # the replay / the old cookie
    used = c.application.extensions["lhpc_tx_used"]
    used["unrelated-expired"] = 1.0           # a stamp from 1970: a prune by age (or any prune, or an add) shows below
    before = dict(used)
    r = c.post("/auto-install/start", data=form, follow_redirects=True)
    assert b"RF confirmation refused" in r.data
    assert used == before                                          # nothing pruned, nothing recorded


# ---- C06 gate 2's lead: a used token stays used across a stall or a clock step, until 256 later ones ---
def _staged_at(csrf, c, svc, monkeypatch, at):
    """Stage a confirmation with the clock at `at` (the signed cookie's own timestamp included)."""
    import time as _time
    monkeypatch.setattr(_time, "time", lambda: at)
    return _confirmed(csrf, c, svc)


def test_a_used_token_stays_used_after_a_clock_step_back(tmp_path, monkeypatch, web, csrf):
    # T used (exp E); a later consume at now > E would have pruned T by expiry; the wall clock then steps BACK
    # below E; the replay of T passes the expiry check and must still find T used.
    import time as _time
    real = _time.time
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    t0 = real()
    form_t, cookie_t = _staged_at(csrf, c, svc, monkeypatch, t0)
    c.post("/auto-install/start", data=form_t)                     # B: T used, exp E = t0 + 300
    e = t0 + 300.0
    other = c.application.test_client()
    form_u, _cu = _staged_at(csrf, other, svc, monkeypatch, e + 0.5)
    monkeypatch.setattr(_time, "time", lambda: e + 1.0)
    other.post("/auto-install/start", data=form_u)                 # C: another token, now > E
    assert len(spawned) == 2
    monkeypatch.setattr(_time, "time", lambda: e - 1.0)           # the clock steps back below E
    c.set_cookie("session", cookie_t)
    r = c.post("/auto-install/start", data=form_t, follow_redirects=True)
    assert len(spawned) == 2, "a used confirmation started a second run after a clock step"
    assert b"already used" in r.data


def _lock_cell(app):
    """The closure cell holding the RF-confirmation lock (reached through the route's closure).
    Implementation-coupled on purpose: the lock is a local of `create_app` with no test hook or
    injectable seam, and the stall must sit exactly before its acquisition. A refactor that moves the
    lock fails here loudly ("lock not found"), never silently."""
    import threading
    lock_type = type(threading.Lock())
    for outer in app.view_functions["auto_install_start"].__closure__ or ():
        fn = outer.cell_contents
        for cell in getattr(fn, "__closure__", None) or ():
            if isinstance(cell.cell_contents, lock_type):
                return cell
    raise AssertionError("lock not found")


def test_a_replay_stalled_before_the_lock_is_refused(tmp_path, monkeypatch, web, csrf):
    # The replay A reads `now` <= E and passes the expiry check, then stalls before the lock; request C (another
    # token, its now > E) takes the lock first. A then must still find T used.
    import time as _time
    real = _time.time
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    t0 = real()
    form_t, cookie_t = _staged_at(csrf, c, svc, monkeypatch, t0)
    c.post("/auto-install/start", data=form_t)                     # B: T used, exp E
    e = t0 + 300.0
    other = c.application.test_client()
    form_u, _cu = _staged_at(csrf, other, svc, monkeypatch, e + 0.5)
    cell = _lock_cell(c.application)
    real_lock, fired = cell.cell_contents, []

    class _Stall:
        """A's lock: before A acquires it, C runs to completion (C's own acquisition passes through)."""
        def __enter__(self):
            if not fired:
                fired.append(1)
                monkeypatch.setattr(_time, "time", lambda: e + 1.0)
                other.post("/auto-install/start", data=form_u)    # C, now > E, inside the stall
            return real_lock.__enter__()

        def __exit__(self, *exc):
            return real_lock.__exit__(*exc)
    cell.cell_contents = _Stall()
    monkeypatch.setattr(_time, "time", lambda: e - 1.0)           # A's now, read before the stall
    c.set_cookie("session", cookie_t)
    c.post("/auto-install/start", data=form_t)                     # A: the replay of T
    cell.cell_contents = real_lock
    assert fired and len(spawned) == 2, "a stalled replay started a second run"


@pytest.mark.parametrize("later", [255, 256])
def test_the_limit_a_used_token_is_remembered_for_256_later_consumptions_whatever_the_time(
        tmp_path, monkeypatch, web, csrf, later):
    # THE LIMIT (gate 2, round 2): the record remembers a used token until 256 LATER tokens were consumed,
    # however much time passed; after that only the token's own 300 s by the wall clock guard it, so a
    # clock set back inside them makes it usable again. 255 later consumptions: refused; 256: it passes.
    import time as _time
    real = _time.time
    c, svc = _client(web, tmp_path)
    spawned = _no_spawn(monkeypatch, svc)
    t0 = real()
    form_t, cookie_t = _staged_at(csrf, c, svc, monkeypatch, t0)
    c.post("/auto-install/start", data=form_t)                     # T used, exp t0 + 300
    other = c.application.test_client()
    for _ in range(later):                                         # later ones, all AFTER T's expiry
        form_u, _cu = _staged_at(csrf, other, svc, monkeypatch, t0 + 400.0)
        other.post("/auto-install/start", data=form_u)
    assert len(spawned) == 1 + later
    monkeypatch.setattr(_time, "time", lambda: t0 + 299.0)        # the clock set back inside T's 300 s
    c.set_cookie("session", cookie_t)
    c.post("/auto-install/start", data=form_t)
    assert len(spawned) == (1 + later) + (1 if later >= 256 else 0)


# --- B5: the view inside the tree, Install › Install Stacks ----------------------------------------------------

_LEVEL = "controller-install-stacks"
_FROM = '<input type="hidden" name="from" value="tree">'


def test_apps_renders_the_level_lazily_and_defers_the_body_probes(tmp_path, monkeypatch, web):
    c, svc = _client(web, tmp_path)
    calls = []
    # the body's own probes; auto_install_status is still read on GET /stacks (_stacks_context "tasks" =
    # service.running_tasks(), app.py:1522; the running-task banner is fed by GET /api/tasks)
    for name in ("auto_install_rows", "auto_install_dep_preflight"):
        real = getattr(type(svc), name)
        monkeypatch.setattr(type(svc), name,
                            lambda self, *a, _n=name, _r=real, **k: (calls.append(_n), _r(self, *a, **k))[1])
    doc = parse(c.get("/stacks?open=controller-row").get_data(as_text=True))
    level = doc.by_id(_LEVEL)
    assert level is not None and level.tag == "details" and not level.has_attr("open")
    assert [d["data-body-url"] for d in doc.within(level).find("div", class_="lazy-body")] == ["/auto-install/body"]
    assert not calls, calls                                      # the body (and its probes) waits for the open


@pytest.mark.parametrize("refused", [False, True], ids=["clear", "refused"])
def test_the_level_body_is_the_pages_body(tmp_path, web, refused):
    if refused:                                                  # an unreadable run state: the gate and its ack show
        (tmp_path / "state").mkdir(parents=True)
        (tmp_path / "state" / "auto-install.json").write_text("{broken")
    c, _ = _client(web, tmp_path)
    page = c.get("/auto-install").get_data(as_text=True)
    assert ("Acknowledge &amp; recover" in page) is refused and (" disabled>Auto-install</button>" in page) is refused
    r = c.get("/auto-install/body")
    assert r.status_code == 200
    body = r.get_data(as_text=True)
    assert 'id="ai-form"' in body and "<html" not in body       # a fragment holding the start form
    assert body.count(_FROM) == body.count("<form ")              # every form returns to the level
    assert body.replace(_FROM, "").strip() in page                # the same view, from the same context


@pytest.mark.parametrize("tree", [True, False], ids=["from-tree", "from-page"])
def test_a_post_returns_where_its_form_sat(tmp_path, monkeypatch, web, csrf, tree):
    c, svc = _client(web, tmp_path)
    monkeypatch.setattr(type(svc), "spawn_auto_install_job", lambda self, *a, **k: ("l", None))
    back = f"/stacks#{_LEVEL}" if tree else "/auto-install"
    extra = {"from": "tree"} if tree else {}
    tok = csrf(c, "/auto-install")
    for url, data in (("/auto-install/start", _all_form(svc, tok, **extra)),
                      ("/auto-install/ack", {"_csrf": tok, **extra}),
                      ("/auto-install/abort", {"_csrf": tok, "run_id": "", **extra})):
        r = c.post(url, data=data)
        assert r.status_code == 302 and r.headers["Location"].removeprefix("http://localhost") == back, url
    # the RF confirmation round: the confirm page carries `from`, its confirmed POST returns the same way
    doc = parse(c.post("/auto-install/start", data=_all_form(svc, tok, source="stable", tx=True, **extra)).data)
    assert (doc.field_default("from") == "tree") is tree
    r = c.post("/auto-install/start", data=_all_form(svc, doc.field_default("_csrf"), source="stable", tx=True,
                                                     confirm_token=doc.field_default("confirm_token"), **extra))
    assert r.status_code == 302 and r.headers["Location"].removeprefix("http://localhost") == back


def test_apps_has_no_auto_install_card_only_the_level(tmp_path, web):
    c, _ = _client(web, tmp_path)
    html = c.get("/stacks").get_data(as_text=True)
    doc = parse(html)
    level = doc.by_id(_LEVEL)
    assert doc.within(level).find("div", class_="lazy-body")[0]["data-body-url"] == "/auto-install/body"
    # every link to the page is the level's: its no-JS fallback inside it, and its "page ›" link
    links = [a for a in doc.find("a") if a["href"] == "/auto-install"]
    inside = doc.within(level).find("a", href="/auto-install")
    assert len(inside) == 1 and [a for a in links if a not in inside and not a.has_class("pagelink")] == []
    assert len(links) == 2 and ">Auto-install</button>" not in html
