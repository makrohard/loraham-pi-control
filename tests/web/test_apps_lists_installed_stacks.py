"""P2 (his word 12-09): the Apps page lists only the installed stacks, the controller row always (its Auto-install
installs the others). A running stack, a stack with a running job and a row the request names stay listed; a stack's
own body and pages still render when it is not installed."""
from htmlq import parse
from seams import seed_installed

from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem
from lhpc.core.services import ControllerService

_JOB = {"stack": "kiss", "log": "build-loraham-kiss-tnc.log", "op": "build", "target": "kiss"}   # test_lazy_stacks' job


def _rows(client, path="/stacks"):
    r = client.get(path)
    assert r.status_code == 200
    return [e["id"] for e in parse(r.get_data(as_text=True)).find("details", class_="stackrow")]


def test_apps_lists_only_installed_stacks(web):
    # red before P2: every stack of the manifest had its row
    assert _rows(web(installed=("chat", "graywolf"))) == ["controller-row", "stackrow-chat", "stackrow-graywolf"]


def test_apps_shows_the_controller_row_with_no_stack_installed(web):
    assert _rows(web()) == ["controller-row"]


def test_a_running_stack_is_listed_without_its_source(tmp_path, web):
    svc = ControllerService(system=FakeSystem(cmdlines_data={200: ["loraham-kiss-tnc"]}).system,
                            paths=Paths(runtime_root=tmp_path))
    st = svc.build_snapshot().stack("kiss").components["loraham-kiss-tnc"]
    assert (st.source_state.value, st.run_state.value) == ("missing", "degraded")     # no checkout, a kiss process
    assert _rows(web(service_factory=lambda: svc)) == ["controller-row", "stackrow-kiss"]


def test_a_stack_with_a_running_job_is_listed_when_not_installed(tmp_path, web):
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    svc.active_jobs = lambda: [dict(_JOB)]                         # the job seam of test_lazy_stacks.py (_scenario)
    assert _rows(web(service_factory=lambda: svc)) == ["controller-row", "stackrow-kiss"]


def test_a_named_row_is_listed_when_not_installed(web):
    assert _rows(web(), "/stacks?open=kiss") == ["controller-row", "stackrow-kiss"]


def test_a_stack_whose_probe_failed_is_listed(tmp_path, web):
    # a checkout whose git status does not read is `unknown`: shown, never hidden on a failed probe
    svc = ControllerService(system=FakeSystem(paths=seed_installed(tmp_path, "kiss", git=True)).system,
                            paths=Paths(runtime_root=tmp_path))
    assert svc.build_snapshot().stack("kiss").components["loraham-kiss-tnc"].source_state.value == "unknown"
    assert _rows(web(service_factory=lambda: svc)) == ["controller-row", "stackrow-kiss"]


def test_a_stack_body_still_renders_when_not_installed(web):
    r = web().get("/stacks/kiss/body")
    assert r.status_code == 200 and parse(r.get_data(as_text=True)).by_id("stack-install-kiss") is not None
