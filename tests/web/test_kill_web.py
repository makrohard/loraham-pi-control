"""T-K5 (A §2.12): the whole-stack Kill shows only on a failed, timed-out or refused stop; the
component Kill sits beside each component's Stop; the confirm names the processes."""
import radios_fixture

from lhpc.core import commands
from lhpc.core.config import Config
from lhpc.core.services import ControllerService


def _kiss_argv(tmp_path):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    radios_fixture.write(tmp_path)                 # stage L5: the TNC is r1's client, on the web app's root too
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    comp = svc.stack("kiss").component("loraham-kiss-tnc")
    return commands.expand_argv(comp.run_argv, comp, svc.stack_config(comp.id, "433"),
                                Config().operator, str(tmp_path),
                                str(svc._paths.resolve_source(comp.source.path)), "433",
                                inst=commands.Instance(radios_fixture.RID["433"]))


def test_the_component_kill_sits_beside_each_stop_and_no_stack_kill_shows(web):
    page = web().get("/stacks/kiss/body").get_data(as_text=True)        # the stack's own body
    # The component card of kiss-serial has its Kill beside its Stop; the daemon's card (another
    # stack's process, B2 preparation Q9) has none.
    assert page.count('href="/kill/kiss?component=loraham-kiss-serial"') == 1
    assert "component=loraham-daemon" not in page
    assert 'id="kill-form"' not in page and "/kill/kiss\"" not in page


def test_the_confirm_names_the_processes(web, tmp_path):
    import os
    c = web(cmdlines={os.getpid(): _kiss_argv(tmp_path)})       # a live pid: it has an identity
    page = c.get("/kill/kiss?component=loraham-kiss-tnc").get_data(as_text=True)
    assert 'id="kill-form"' in page and f"pid {os.getpid()} loraham-kiss-tnc" in page
    assert c.get("/kill/nosuch").status_code == 404


def test_a_still_running_stops_kill_hint_reads_without_backticks(web, csrf, tmp_path, monkeypatch):
    # the stop's summary names the instance's `lhpc kill` (CLI text); the web shows that command as plain text
    import os
    from lhpc.core.service_base import ActionResult
    hint = ("Stop for 'kiss' is NOT fully verified — see details. A process is still running: "
            "`lhpc kill kiss@r1` hard-stops it.")
    monkeypatch.setattr(ControllerService, "stop", lambda self, *a, **k: ActionResult(False, hint))
    c = web(cmdlines={os.getpid(): _kiss_argv(tmp_path)})
    r = c.post("/action", data={"_csrf": csrf(c), "op": "stop", "target": "kiss@r1", "confirmed": "yes"})
    page = r.get_data(as_text=True)
    assert 'id="stop-failed"' in page and 'id="kill-form"' in page
    assert "lhpc kill kiss@r1 hard-stops it" in page and "`lhpc kill" not in page


def test_a_failed_stop_offers_the_whole_stack_kill(web, csrf, tmp_path):
    # A matching process LHPC does not own: the stop refuses (MANUAL_REQUIRED). A live pid: it has an identity.
    import os
    c = web(cmdlines={os.getpid(): _kiss_argv(tmp_path)})
    r = c.post("/action", data={"_csrf": csrf(c), "op": "stop", "target": "kiss@r1",
                                "confirmed": "yes"})
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and 'id="stop-failed"' in page and 'id="kill-form"' in page
    assert 'name="component" value=""' in page                       # the whole stack


def test_a_failed_stop_over_an_unverifiable_process_lists_it_and_offers_no_kill(web, csrf, tmp_path):
    # Part K0 (red-before 8d8a90e2: "Yes, kill" over a candidate the kill never signals): the page names it, no form
    c = web(cmdlines={radios_fixture.NO_PID: _kiss_argv(tmp_path)})
    r = c.post("/action", data={"_csrf": csrf(c), "op": "stop", "target": "kiss@r1", "confirmed": "yes"})
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and 'id="stop-failed"' in page and f"[unverifiable] pid {radios_fixture.NO_PID}" in page
    assert 'id="kill-form"' not in page and 'id="kill-cancel"' in page


def test_a_stop_that_succeeds_offers_no_kill(web, csrf):
    c = web()
    r = c.post("/action", data={"_csrf": csrf(c), "op": "stop", "target": "kiss@r1",
                                "confirmed": "yes"})
    assert r.status_code in (302, 303) and "kill" not in r.headers["Location"]


def test_the_kill_post_needs_the_csrf_token(web):
    assert web().post("/kill/kiss", data={"component": ""}).status_code == 400


def test_the_confirm_names_an_in_flight_start(web, tmp_path):
    # C27: the console's confirm lists the start a kill would end, not "0 process(es)".
    # Red-before at e7d24171: the page said "Kill kiss: 0 process(es)." and named nothing.
    import subprocess
    import sys
    from pathlib import Path

    from lhpc.core import jobs, procident
    from lhpc.core.paths import Paths
    hold = ("import signal, sys\nfrom pathlib import Path\nfrom lhpc.core import reslock\n"
            "from lhpc.core.paths import Paths\n"
            "with reslock.operation_lock(Paths(runtime_root=Path(sys.argv[1])),"
            " 'controller-task-admission', 'start', 'kiss'):\n"
            "    print('held', flush=True)\n    signal.pause()\n")
    repo = Path(__file__).resolve().parents[2]
    p = subprocess.Popen([sys.executable, "-c", hold, str(tmp_path)], cwd=repo, start_new_session=True,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        assert p.stdout.readline().strip() == b"held"
        assert jobs.write_job_marker(Paths(runtime_root=tmp_path), "start-kiss-1", p.pid, "kiss", "start",
                                     ident=procident.proc_identity(p.pid))
        page = web().get("/kill/kiss").get_data(as_text=True)
        assert f"pid {p.pid}" in page and "in-flight start" in page and "1 process(es)" in page
    finally:
        p.kill()
        p.wait(timeout=5)


def test_a_failed_stop_with_no_process_left_offers_no_kill(web, csrf, monkeypatch):
    # Part K (red-before 8d8a90e2): the page offered "Kill kiss@r1: 0 process(es)." with its button
    from lhpc.core.service_base import ActionResult
    c = web()
    monkeypatch.setattr(ControllerService, "stop", lambda self, *a, **kw: ActionResult(False, "Stop of kiss did not verify."))
    r = c.post("/action", data={"_csrf": csrf(c), "op": "stop", "target": "kiss@r1", "confirmed": "yes"})
    assert r.status_code in (302, 303) and "kill" not in r.headers["Location"]
    page = c.get(r.headers["Location"]).get_data(as_text=True)
    assert "Stop of kiss did not verify." in page and "Kill kiss@r1: 0 process(es)." in page


def test_the_kill_page_with_nothing_to_kill_has_no_kill_button(web):
    # Part K2 (red-before 8d8a90e2): the page itself, reached directly, carried "Yes, kill" over 0 processes
    page = web().get("/kill/kiss").get_data(as_text=True)
    assert "Kill kiss: 0 process(es)." in page and 'id="kill-form"' not in page and "SIGTERM" not in page
    assert 'id="kill-cancel"' in page                                    # Cancel and the summary outside the form
