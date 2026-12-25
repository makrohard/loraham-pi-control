"""Every console script that asks the server again on a timer has browser tests of its polling: a file under static/ that
holds both a timer (`setInterval` / `setTimeout`) and a `fetch(` is listed here with them. They show what the console
promises: one request in flight (on a box whose network calls hang, an unguarded poller filled the console's workers with
the calls of one page), and none while the tab is hidden.

A whole-directory census no driven path can prove for every script (tests/README.md rule 1, exception): a new polling
script fails here until it is listed with its tests. It does not read how a script does it."""
import re

import repo_paths

STATIC = repo_paths.REPO / "lhpc" / "adapters" / "web" / "static"
BROWSER = repo_paths.REPO / "testlab" / "tests" / "browser"
POLLERS = {                                   # file -> the browser tests of one request in flight, and of a hidden tab
    "auto_install.js": ("test_poller_in_flight.py", "test_poll_cadence.py"),
    "daemoncfg.js": ("test_daemon_monitor_tree.py", "test_daemon_monitor_tree.py"),
    "dash.js": ("test_dash_polling.py", "test_poll_cadence.py", "test_dash_polling.py"),    # structural check, radio cards
    "gps.js": ("test_poller_in_flight.py", "test_gps_poll_rule.py"),
    "hmac.js": ("test_poller_in_flight.py", "test_poll_cadence.py"),
    "logs.js": ("test_poller_in_flight.py", "test_poll_cadence.py"),
    "rflog.js": ("test_poller_in_flight.py", "test_poll_cadence.py"),
    "system.js": ("test_poller_in_flight.py", "test_system_sections.py"),
    "taskbanner.js": ("test_poller_in_flight.py", "test_poll_cadence.py"),
    "time.js": ("test_poller_in_flight.py", "test_time_panel.py"),      # the position; the time source, and a hidden tab
}
TIMER = re.compile(r"\bset(Interval|Timeout)\(")


def test_every_script_that_polls_is_listed_with_its_browser_tests():
    polling = sorted(p.name for p in STATIC.glob("*.js")
                     if TIMER.search(p.read_text(encoding="utf-8")) and "fetch(" in p.read_text(encoding="utf-8"))
    assert polling == sorted(POLLERS), "a polling script is not listed (or a listed one no longer polls)"
    assert [t for tests in POLLERS.values() for t in tests if not (BROWSER / t).is_file()] == []
