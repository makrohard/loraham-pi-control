"""The auto-install run view's live poll: once a poll answer says the run ended, the Abort button goes away (a reload
shows none for an ended run either); while the run is live it stays. Each check waits for the answer's render (its log
chunk, then its badge): one answer renders in one synchronous step."""
from __future__ import annotations

RUN = "d" * 32


def test_the_live_poll_hides_abort_once_the_run_ended(tmp_path, monkeypatch, flask_page):
    from lhpc.core import auto_install as ai
    from lhpc.core.paths import Paths
    from lhpc.core.services import ControllerService
    m = ai.new_marker(RUN, "install", "pinned", False, False, [{"id": "daemon"}])
    m.update(state="running")
    assert ai.write_marker(Paths(runtime_root=tmp_path), m)
    monkeypatch.setattr(ControllerService, "log_running", lambda self, *a, **k: True)   # the run's job is alive
    api = {"/api/auto-install": {"run_id": RUN, "running": True, "state": {"state": "running", "stacks": []},
                                 "log": {"offset": 7, "data": "LIVE-1\n"}}}
    page, _posts = flask_page(path="/auto-install", api=api)
    abort = page.locator('form[action$="/auto-install/abort"]')
    page.wait_for_function("() => document.querySelector('#ai-logbox').textContent.includes('LIVE-1')")  # rendered
    assert abort.is_visible()
    api["/api/auto-install"] = {"run_id": RUN, "running": False, "state": {"state": "completed", "stacks": []},
                                "log": {"offset": 7}}
    page.wait_for_function("() => document.querySelector('#ai-status').textContent === 'run completed'")  # rendered
    assert not abort.is_visible()
