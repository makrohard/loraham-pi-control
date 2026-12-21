"""The Time page's two actions: the switch "Use NTP/GPS if available" and setting the clock from one row."""
import datetime
import os
import time

import pytest

from lhpc.core import clock_controls, deps, pki, reslock
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem
from lhpc.core.services import ControllerService

CHRONY = "/usr/lib/systemd/system/chrony.service"
CHRONY_ON = "/etc/systemd/system/multi-user.target.wants/chrony.service"
SAVED = "/etc/fake-hwclock.data"
NOW = datetime.datetime(2026, 12, 20, 12, 0, tzinfo=datetime.UTC).timestamp()
DAY = 86_400.0
BUS = ["busctl", "--allow-interactive-authorization=no", "--timeout={}", "call", "org.freedesktop.timedate1",
       "/org/freedesktop/timedate1", "org.freedesktop.timedate1"]
OK, REFUSED = CommandResult(0, "", ""), CommandResult(1, "", "Call failed: Access denied\n")
TIMEOUT = CommandResult(-15, "", "", timed_out=True)


class Box:
    """A box whose system holds the clock and the switch: `busctl` acts on both, time passes only by `sleep` and by what
    a call takes. `ntp_answers` / `time_answers`: what the next calls answer (the last one stays)."""

    def __init__(self, tmp_path, monkeypatch, clock, on=True):
        clock.epoch = NOW
        self.clock, self.on, self.calls = clock, on, []
        self.ntp_takes, self.chrony_ends_after, self.repairs, self.renews = 0.0, 0.0, 0, "current"
        self.ntp_answers, self.time_answers = [OK], [OK]
        self.timed_out_set_works, self.source = False, "192.0.2.1"                     # chrony's source
        self.set_lands_late, self._late, self.crl_end = False, None, None
        self._ended = None if on else 0.0
        self.fake = FakeSystem(files={"/proc/412/comm": "chronyd\n"})
        self.fake.paths.add(CHRONY)
        self.svc = ControllerService(system=self.fake.system, paths=Paths(runtime_root=tmp_path))
        self.svc._system.runner = self
        self._files()
        monkeypatch.setattr(time, "monotonic", clock.monotonic)
        monkeypatch.setattr(time, "time", clock.time)
        monkeypatch.setattr(time, "sleep", self.pass_time)
        monkeypatch.setattr(ControllerService, "_crl_refresh", lambda s: self._repair())

    def _repair(self):
        self.repairs += 1
        if self.crl_end is not None:                            # the CRL's outcome follows the box's clock
            return "left" if self.clock.time() > self.crl_end else "current"
        return self.renews                                      # "current", "acted" or "left" (_crl_refresh)

    def pass_time(self, seconds):
        self.clock.advance(seconds)
        self._files()

    def _files(self):
        runs = self._ended is None or self.clock.now < self._ended
        self.fake.dirs["/proc"] = ["412"] if runs else []
        (self.fake.paths.add if self.on else self.fake.paths.discard)(CHRONY_ON)

    def run(self, argv, timeout, cwd=None, env=None):
        if argv[0] == "chronyc":
            return CommandResult(0, f"C0A8B201,{self.source},3,1790461010.9,0,0,0.001\n", "")
        if argv[0] != "busctl":
            return CommandResult(127, "", "", not_found=True)
        self.calls.append((argv, timeout))
        answers = self.ntp_answers if argv[7] == "SetNTP" else self.time_answers
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        if argv[7] == "SetNTP":
            if self._late is not None:                          # a timed-out set lands while the switch goes back on
                self.clock.epoch, self._late = self._late, None
            self.pass_time(self.ntp_takes)
            if answer is OK:
                self.on = argv[9] == "true"
                self._ended = None if self.on else self.clock.now + self.chrony_ends_after
        elif answer is TIMEOUT and self.timed_out_set_works and self.set_lands_late:
            self._late = int(argv[9]) / 1e6
        elif answer is OK or (answer is TIMEOUT and self.timed_out_set_works):
            self.clock.epoch = int(argv[9]) / 1e6
        self._files()
        return answer

    @property
    def sent(self):
        """[(method, first argument)] of the calls."""
        return [(a[7], a[9]) for a, _t in self.calls]

    def set_to(self):
        """The time the one SetTime carried."""
        (usec,) = [int(v) for m, v in self.sent if m == "SetTime"]
        return usec / 1e6


@pytest.fixture
def box(tmp_path, monkeypatch, fake_clock):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield lambda **kw: Box(tmp_path, monkeypatch, fake_clock, **kw)
    monkeypatch.undo()
    time.tzset()


def _gps(state="3d", at="2026-12-21T12:00:00.000Z", dated=True):
    return {"state": state, "time": at, "time_has_date": dated}


# --- the right -----------------------------------------------------------------------------------------------------

def test_the_rule_opens_the_two_actions_to_one_user():
    assert deps.clock_rule_text("om") == """\
// Installed by LoRaHAM Pi Control — lets the operator user switch time synchronisation on or off and set the clock.
polkit.addRule(function(action, subject) {
    if (subject.user == "om" &&
        (action.id == "org.freedesktop.timedate1.set-ntp" ||
         action.id == "org.freedesktop.timedate1.set-time")) {
        return polkit.Result.YES;
    }
});
"""
    cmd = deps.clock_rule_install_cmd("om")
    assert "sudo install -D -m 0644 /dev/stdin /etc/polkit-1/rules.d/49-lhpc-clock.rules" in cmd
    assert deps.clock_rule_text("om") in cmd


_RIGHTS = ("org.freedesktop.timedate1.set-ntp", "org.freedesktop.timedate1.set-time")


@pytest.mark.parametrize("missing", [None, *_RIGHTS])
def test_both_rights_are_needed_and_asked_once_a_minute(tmp_path, monkeypatch, fake_clock, missing):
    fake = FakeSystem(commands={("pkcheck", "--action-id", a, "--process", str(os.getpid())): OK
                                for a in _RIGHTS if a != missing}, paths={"/usr/bin/pkcheck"})
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    monkeypatch.setattr(time, "monotonic", fake_clock.monotonic)
    assert svc.clock_supported() is (missing is None)
    asked = len(fake.calls)
    fake_clock.advance(59)
    svc.clock_supported()
    assert len(fake.calls) == asked
    fake_clock.advance(2)
    svc.clock_supported()
    assert len(fake.calls) > asked
    row = next(g for g in svc.controller_system_deps() if g["title"] == "Clock controls")["deps"][0]
    assert (row["satisfied"], row["required"], row["bootstrap"]) == (missing is None, False, False)
    assert "49-lhpc-clock.rules" in row["install"]


# --- setting the clock ---------------------------------------------------------------------------------------------

def test_the_switch_goes_off_before_the_clock_is_set_and_no_call_may_ask_for_a_password(box):
    b = box()
    res = b.svc.clock_use("browser", value=str(NOW + DAY), apply=True)
    assert res.ok, res.summary
    ntp, clock = b.calls
    assert ntp == ([*[a.format(15) for a in BUS], "SetNTP", "bb", "false", "false"], 17.0)
    assert clock == ([*[a.format(5) for a in BUS], "SetTime", "xbb", str(int((NOW + DAY) * 1e6)), "false", "false"], 7.0)
    assert "Mon 21 Dec 2026, 12:00:00" in res.summary and "is off" in res.summary
    assert b.repairs == 1 and res.data["crl"] == "current"


@pytest.mark.parametrize("row, value, want", [
    ("browser", str(NOW + 5.5), NOW + 5.5), ("gnss", "", NOW + DAY), ("rtc", "", NOW + 60),
    ("saved", str(NOW - 900), NOW - 900), ("hand", "2026-12-20 13:30", NOW + 5400)])
def test_each_rows_time_reaches_the_call(box, monkeypatch, row, value, want):
    b = box(on=False)
    monkeypatch.setattr(ControllerService, "gps_monitor", lambda s: _gps())
    b.fake.files.update({"/sys/class/rtc/rtc0/since_epoch": f"{int(NOW + 60)}\n", SAVED: "2026-01-01 00:00:00\n"})
    res = b.svc.clock_use(row, value=value, apply=True)
    assert res.ok, res.summary
    assert b.set_to() == want                        # the saved row's: the time confirmed, not the file's new one
    assert [m for m, _v in b.sent] == ["SetTime"]    # the switch was off


def test_the_time_goes_on_while_the_switch_goes_off(box):
    b = box()
    b.ntp_takes = 4.0
    assert b.svc.clock_use("browser", value=str(NOW), apply=True).ok
    assert b.set_to() == NOW + 4


def test_the_clock_is_set_only_once_the_time_daemon_has_ended(box):
    b = box()
    b.chrony_ends_after = 0.5                        # it still runs at the first look
    assert b.svc.clock_use("browser", value=str(NOW), apply=True).ok
    assert b.set_to() == NOW + 1


def test_a_slow_receiver_does_not_put_the_clock_ahead(box, monkeypatch):
    b = box(on=False)
    monkeypatch.setattr(ControllerService, "gps_monitor", lambda s: b.pass_time(6) or _gps())
    assert b.svc.clock_use("gnss", apply=True).ok
    assert b.set_to() == NOW + DAY                   # its time is the one when the read returns


def test_a_time_by_hand_is_in_the_boxs_zone(box, monkeypatch):
    b = box(on=False)
    monkeypatch.setenv("TZ", "Europe/Berlin")
    time.tzset()
    assert b.svc.clock_use("hand", value="2026-12-20 13:30", apply=True).ok
    assert b.set_to() == NOW + 1800


# --- failures ------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("answer", [REFUSED, TIMEOUT])
def test_a_failed_set_turns_the_switch_back_on_and_is_not_tried_again(box, answer):
    b = box()
    b.time_answers = [answer]
    res = b.svc.clock_use("browser", value=str(NOW + DAY), apply=True)
    assert not res.ok and "is on" in res.summary
    assert [(m, v if m == "SetNTP" else "") for m, v in b.sent] == [("SetNTP", "false"), ("SetTime", ""), ("SetNTP", "true")]
    assert b.repairs == 1 and res.data["crl"] == "current"          # a tried set is followed by the CRL check


@pytest.mark.parametrize("answer, said", [(REFUSED, "Access denied"), (TIMEOUT, "no answer in time")])
def test_a_failed_switch_off_sets_nothing_and_turns_the_switch_on(box, answer, said):
    b = box()
    b.ntp_answers = [answer, OK]
    res = b.svc.clock_use("browser", value=str(NOW + DAY), apply=True)
    assert not res.ok and said in res.summary and "is on" in res.summary
    assert b.sent == [("SetNTP", "false"), ("SetNTP", "true")]


def test_a_time_daemon_that_does_not_end_is_waited_for_five_seconds_only(box):
    b = box()
    b.chrony_ends_after, b.time_answers = 1000.0, [REFUSED]          # the system refuses a set while it runs
    res = b.svc.clock_use("browser", value=str(NOW), apply=True)
    assert not res.ok and "is on" in res.summary
    assert b.set_to() == NOW + 5 and b.sent[-1] == ("SetNTP", "true")


def test_a_switch_that_was_off_stays_off_after_a_failed_set(box):
    b = box(on=False)
    b.time_answers = [REFUSED]
    res = b.svc.clock_use("browser", value=str(NOW + DAY), apply=True)
    assert not res.ok and "is off" in res.summary
    assert [m for m, _v in b.sent] == ["SetTime"]


@pytest.mark.parametrize("ends_after, reads", [(0.0, "is off"), (6.0, "is on")])       # 6 s: longer than LHPC waits
def test_a_failed_switch_back_is_told_also_while_the_time_daemon_still_ends(box, ends_after, reads):
    b = box()
    b.chrony_ends_after, b.time_answers, b.ntp_answers = ends_after, [REFUSED], [OK, REFUSED]
    res = b.svc.clock_use("browser", value=str(NOW + DAY), apply=True)
    assert not res.ok and reads in res.summary and "Switching it on again failed: " in res.summary
    assert b.sent[-1] == ("SetNTP", "true")
    b.pass_time(1)
    assert b.svc.clock_view()["sync"] == "off"


def test_a_set_that_timed_out_but_worked_shows_what_the_clock_reads(box):
    b = box()
    b.time_answers, b.timed_out_set_works, b.crl_end = [TIMEOUT], True, NOW + 3600   # the CRL ends between the times
    res = b.svc.clock_use("browser", value=str(NOW + DAY), apply=True)
    assert not res.ok and "Mon 21 Dec 2026, 12:00:00" in res.summary and "Setting the clock failed" in res.summary
    assert b.sent[-1] == ("SetNTP", "true")
    assert b.repairs == 1 and res.data["crl"] == "left"              # the jump is checked for its CRL, after the set


def test_a_timed_out_set_that_lands_after_the_crl_check_still_fails_and_names_the_new_time(box):
    """The set lands while the switch goes back on, after the CRL check saw the old time: the answer stays a failure
    (the Time page answers every failed tried set on its own page) and names the time the clock reads then."""
    b = box()
    b.time_answers, b.timed_out_set_works, b.set_lands_late, b.crl_end = [TIMEOUT], True, True, NOW + 3600
    res = b.svc.clock_use("browser", value=str(NOW + DAY), apply=True)
    assert b.sent[-1] == ("SetNTP", "true") and b.clock.time() >= NOW + DAY
    assert not res.ok and "Setting the clock failed" in res.summary and "Mon 21 Dec 2026, 12:00:00" in res.summary
    assert res.data["crl"] == "current"                             # the check came before the set landed


def test_a_failed_switch_off_tries_no_set_and_checks_no_crl(box):
    b = box()
    b.ntp_answers = [REFUSED, OK]
    res = b.svc.clock_use("browser", value=str(NOW + DAY), apply=True)
    assert not res.ok and b.repairs == 0 and res.data["crl"] == ""


# --- the switch ----------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("on", [True, False])
def test_the_switch_is_one_call_and_sets_no_time(box, on):
    b = box(on=not on)
    b.chrony_ends_after = 0.5
    b.svc._time_state(b.svc._system.fs)                                  # the Time row has read its daemons
    res = b.svc.clock_sync(on)
    assert res.ok and f"is {'on' if on else 'off'}." in res.summary
    assert b.sent == [("SetNTP", "true" if on else "false")]
    assert (b.svc._time_state(b.svc._system.fs)["label"] == "manual") is (not on)


def test_the_switch_drops_the_source_chrony_had_before(box, monkeypatch):
    b = box()
    monkeypatch.setattr(ControllerService, "_kernel_time_state", lambda s: {"synced": True, "maxerror_us": 1000})

    def source():
        return b.svc.clock_view()["time"]["label"]
    assert source() == "NTP"
    b.source = "GPS"
    assert source() == "NTP"                                             # kept for a minute
    assert b.svc.clock_sync(True).ok
    assert source() == "GNSS"


@pytest.mark.parametrize("on", [True, False])                            # it reads "on" both times: once as asked
def test_a_failed_switch_tells_what_it_reads_and_why(box, on):
    b = box()
    b.ntp_answers = [REFUSED]
    res = b.svc.clock_sync(on)
    assert not res.ok and "is on" in res.summary and "Access denied" in res.summary


def test_a_switch_off_is_not_called_done_while_the_time_daemon_still_ends(box):
    b = box()
    b.chrony_ends_after = 6.0                                            # longer than LHPC waits
    res = b.svc.clock_sync(False)
    assert not res.ok and "is on" in res.summary
    b.pass_time(1)
    assert b.svc.clock_view()["sync"] == "off"


def test_a_box_without_a_sync_service_says_so(box):
    b = box(on=False)
    b.fake.paths.discard(CHRONY)
    b.ntp_answers = [CommandResult(1, "", "Call failed: NTP not supported\n")]
    res = b.svc.clock_sync(True)
    assert not res.ok and "No time sync service is installed" in res.summary


@pytest.mark.parametrize("outcome", ["acted", "left"])
def test_a_set_says_what_the_crl_check_did(box, outcome):
    """The web answer then lets nginx's reload end, or the CRL wait for maintenance, before the Time page
    (`clock_action`)."""
    b = box()
    b.renews = outcome
    res = b.svc.clock_use("browser", value=str(NOW + DAY), apply=True)
    assert res.ok and res.data["crl"] == outcome and b.repairs == 1, res


def test_two_clicks_at_once_do_not_mix(box):
    b = box()
    with reslock.operation_lock(b.svc._paths, "clock", "set the clock"):
        results = [b.svc.clock_sync(False), b.svc.clock_use("browser", value=str(NOW), apply=True)]
    assert not any(r.ok for r in results) and all("try again" in r.summary for r in results)
    assert all("(set the clock)" in r.summary and "''" not in r.summary for r in results), results
    assert b.calls == []


# --- refusals and the question --------------------------------------------------------------------------------------

@pytest.mark.parametrize("row, value", [
    ("browser", "soon"), ("browser", "nan"), ("browser", "inf"), ("browser", ""), ("saved", ""),
    ("browser", str(datetime.datetime(2024, 12, 31, tzinfo=datetime.UTC).timestamp())),
    ("browser", str(datetime.datetime(2050, 1, 1, tzinfo=datetime.UTC).timestamp())),
    ("hand", "2026-12-20"), ("hand", "20.12.2026 13:30"), ("rtc", "")])
def test_what_is_no_usable_time_changes_nothing(box, row, value):
    b = box()
    for apply in (False, True):
        assert not b.svc.clock_use(row, value=value, apply=apply).ok
    assert b.calls == []


@pytest.mark.parametrize("gps", [_gps("no-fix"), _gps(dated=False), _gps(at=None), _gps(at="12:00:00"), {}])
def test_gnss_without_a_fix_or_a_date_changes_nothing(box, monkeypatch, gps):
    b = box()
    monkeypatch.setattr(ControllerService, "gps_monitor", lambda s: gps)
    assert not b.svc.clock_use("gnss", apply=True).ok
    assert b.calls == []


def test_a_time_outside_a_certificate_is_refused_with_its_name_and_the_shell_command(box, monkeypatch):
    b = box()
    monkeypatch.setattr(pki, "clock_window",
                        lambda paths, now: ((NOW - DAY, "server CA"), (NOW + DAY, "client certificate phone")))
    for at, name, date in ((NOW - 2 * DAY, "server CA", "19 Dec 2026"), (NOW + 2 * DAY, "client certificate phone", "21 Dec 2026")):
        res = b.svc.clock_use("browser", value=str(at), apply=True)
        assert not res.ok and name in res.summary and date in res.summary and "sudo timedatectl set-time" in res.summary

    def unreadable(paths, now):
        raise pki.PKIError("malformed certificate server.crt")
    monkeypatch.setattr(pki, "clock_window", unreadable)
    res = b.svc.clock_use("browser", value=str(NOW), apply=True)
    assert not res.ok and "malformed certificate server.crt" in res.summary and "sudo timedatectl set-time" in res.summary
    assert b.calls == []


def test_the_question_shows_both_times_and_changes_nothing(box):
    b = box()
    b.fake.files[SAVED] = "2026-10-08 17:17:01\n"
    res = b.svc.clock_use("saved")
    assert res.ok and b.calls == []
    assert res.data["now"] == "Sun 20 Dec 2026, 12:00" and res.data["new"] == "Thu 08 Oct 2026, 17:17"
    assert res.data["change"] == "72 days back"
    # what yes sets, whatever the file holds then
    assert float(res.data["value"]) == datetime.datetime(2026, 10, 8, 17, 17, 1, tzinfo=datetime.UTC).timestamp()


@pytest.mark.parametrize("seconds, text", [(1.5, "less than 2 seconds"), (-30, "30 seconds back"),
                                           (90, "90 seconds forward"), (-7200, "2 hours back"), (73.5 * DAY, "73 days forward")])
def test_the_difference_in_words(seconds, text):
    assert clock_controls.change_text(seconds) == text


@pytest.mark.parametrize("running, ahead, back_note, mesh_note", [
    ({"meshcore"}, 61, False, True), ({"meshcore"}, 59, False, False), ({"meshcore"}, -61, True, False),
    ({"reticulum"}, -61, True, False), ({"reticulum"}, -0.5, False, False), ({"reticulum"}, 61, False, False),
    (set(), -61, False, False), (set(), 61, False, False)])
def test_the_question_warns_only_where_a_running_stack_is_concerned(box, monkeypatch, running, ahead, back_note, mesh_note):
    b = box()
    monkeypatch.setattr(ControllerService, "stack_running", lambda s, sid: sid in running)
    res = b.svc.clock_use("browser", value=str(NOW + ahead))
    assert res.ok, res.summary
    notes = " ".join(res.details)
    assert ("The clock goes back" in notes, "MeshCore" in notes) == (back_note, mesh_note)
