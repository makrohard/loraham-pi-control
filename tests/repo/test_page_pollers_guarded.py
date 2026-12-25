"""Every console script that asks the server again on a timer keeps one request in flight: a file under static/ that
holds both a timer (`setInterval` / `setTimeout`) and a `fetch(` is listed here with the guard it uses, and that guard
is in the file. On a box whose network calls hang, an unguarded poller filled the console's workers with the calls of
one page. PAUSES lists each one's hidden-tab check the same way: a hidden tab asks nothing.

A whole-directory census no driven path can prove for every script (tests/README.md rule 1, exception): a new polling
script fails here until it is guarded and listed. It proves only that each listed check is in the file, not that the
script pauses and resumes right; that is shown by the behavioural twins in testlab/tests/browser:
test_poller_in_flight.py and test_dash_polling.py (one request in flight), test_poll_cadence.py (hidden from the load,
shown again, the cadence after it), test_gps_poll_rule.py and test_install_stacks_level.py (a closed block around it,
an open NMEA pane after a hidden spell)."""
import re

import repo_paths

STATIC = repo_paths.REPO / "lhpc" / "adapters" / "web" / "static"
GUARDED = {                                   # file -> each poller's guard check, as it stands in the file
    "auto_install.js": ("if (inFlight || ",),
    "daemoncfg.js": ("if (panel.dvBusy)",),
    "dash.js": ("if (document.hidden || inFlight) return;", "|| r.polling ||"),   # structural check + radio cards
    "gps.js": ("|| monInFlight) return;", "|| nmeaInFlight) return;"),
    "hmac.js": ("if (inFlight || document.hidden) return;",),
    "logs.js": ("if (inFlight) return;",),
    "rflog.js": ("if (outGen === gen) return;",),
    "system.js": ("if (inflightCtl) return;", "if (gpsCtl ||", "if (ctl) return;"),        # `slow`: the folded lines
    "taskbanner.js": ("if (polling || document.hidden) return;",),
    "time.js": ("if (inFlight || --wait > 0) return;", "if (asking || --nextAsk > 0) return;"),
}
PAUSES = {                                    # file -> each poller's hidden-tab check, as it stands in the file
    "auto_install.js": ("if (inFlight || document.hidden || (level && !window.lhpcShown(level)))",
                        "if (!document.hidden) { tick(); timer = setInterval(tick, interval); }"),
    "daemoncfg.js": ("if (!shown(panel)) { stop(panel); return; }",),           # lhpcShown: false on a hidden tab
    "dash.js": ("if (document.hidden || inFlight) return;", "return hosts.some(window.lhpcShown);"),
    "gps.js": ("return window.lhpcShown(mon);", "if (document.hidden) stop();",
               "else if (nmeaOpen() && nmeaTimer === null && !nmeaInFlight) nmeaTick();"),   # shown: NMEA restarts
    "hmac.js": ("if (inFlight || document.hidden) return;", "if (!document.hidden && !reloaded) { tick();"),
    "logs.js": ("if (!document.hidden) { poll();",),
    "rflog.js": ("if (!document.hidden) { poll();",),
    "system.js": ("var shown = !document.hidden, open = shown && box.open;", "if (live) start(); else stop();",
                  "folded(!shown || live ? \"\" :", "foldedGps(open && !gps ?"),
    "taskbanner.js": ("if (reloading || document.hidden) return;", "if (polling || document.hidden) return;"),
    "time.js": ("if (!window.lhpcShown(row)) { wait = nextAsk = 0; return; }",),
}
TIMER = re.compile(r"\bset(Interval|Timeout)\(")


def test_every_script_that_polls_keeps_one_request_in_flight():
    polling = sorted(p.name for p in STATIC.glob("*.js")
                     if TIMER.search(p.read_text(encoding="utf-8")) and "fetch(" in p.read_text(encoding="utf-8"))
    assert polling == sorted(GUARDED), "a polling script is not listed (or a listed one no longer polls)"
    unguarded = [(name, check) for name, checks in GUARDED.items() for check in checks
                 if check not in (STATIC / name).read_text(encoding="utf-8")]
    assert unguarded == []


def test_every_script_that_polls_asks_nothing_while_the_tab_is_hidden():
    # a hidden tab's page asks the server nothing; its behavioural twin is testlab/tests/browser/test_poll_cadence.py
    assert sorted(PAUSES) == sorted(GUARDED), "a polling script has no hidden-tab check listed"
    missing = [(name, check) for name, checks in PAUSES.items() for check in checks
               if check not in (STATIC / name).read_text(encoding="utf-8")]
    assert missing == []
