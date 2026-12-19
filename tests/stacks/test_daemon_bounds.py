"""Workstream G — daemon CONF/status protocol bounds: oversized, over-long, and
over-tokenized responses are rejected fail-closed (never parsed)."""

import pytest

from lhpc.core import daemon_control as dc
from lhpc.core.probes.backends import FakeSystem


def _view(reply: bytes):
    sys = FakeSystem(unix_replies={"/fake/state/loraham/loraconf433.sock": reply}).system
    return dc.read_view(sys, "433")


def test_normal_status_parses():
    v = _view(b"STATUS RADIO=READY TXMODE=MANAGED\n")
    assert v.reachable and v.status.get("TXMODE") == "MANAGED"


def test_oversized_response_rejected():
    big = b"STATUS " + b"X=1 " * 2000 + b"\n"        # exceeds _MAX
    v = _view(big)
    assert not v.reachable                            # fail-closed, not parsed


def test_overlong_first_line_rejected():
    line = b"STATUS " + b"A" * (dc._MAX_LINE + 10) + b"\n"
    v = _view(line)
    assert not v.reachable


def test_too_many_tokens_rejected():
    toks = b" ".join(b"K%d=1" % i for i in range(dc._MAX_TOKENS + 5))
    v = _view(b"STATUS " + toks + b"\n")
    assert not v.reachable


def test_malformed_prefix_rejected():
    v = _view(b"GARBAGE not a status line\n")
    assert not v.reachable


# --- §13: --live fully removed (not deprecated) ------------------------------

def test_the_cli_rejects_live_as_an_unknown_option():
    """`--live` was removed, not deprecated: the parser must refuse it, on every verb that
    could plausibly have carried it."""
    from lhpc.adapters.cli import main
    parser = main.build_parser()
    for argv in (["daemon", "--live"], ["config", "daemon", "--live"], ["test", "--live"]):
        with pytest.raises(SystemExit):
            parser.parse_args(argv)


def test_the_service_test_verb_takes_no_live_parameter():
    """The public signature IS the contract here — a `live=` parameter would re-open the
    interface the CLI flag was removed from."""
    import inspect

    from lhpc.core.services import ControllerService
    assert "live" not in inspect.signature(ControllerService.test).parameters


# --- §5.1 normal build pkg-config fail-closed --------------------------------

def test_build_step_argv_pkgconfig_failure_fails_closed(tmp_path):
    from lhpc.core import commands
    # FakeSystem.runner.run returns rc 127 (not_found) for any argv -> pkg-config "fails".
    runner = FakeSystem().system.runner
    with pytest.raises(commands.CommandError):
        commands.build_step_argv({"argv": ["gcc", "{pkgconfig:gtk+-3.0}"]},
                                 runner, str(tmp_path), str(tmp_path))


def test_build_step_argv_invalid_pkg_name_rejected(tmp_path):
    from lhpc.core import commands
    runner = FakeSystem().system.runner
    with pytest.raises(commands.CommandError):
        commands.build_step_argv({"argv": ["gcc", "{pkgconfig:bad name;rm}"]},
                                 runner, str(tmp_path), str(tmp_path))


# --- §5.2 apply_set readback uses the bounded parser -------------------------

class _StoreThenOversize:
    """SET stores the value; the GET read-back returns an OVERSIZED line so the
    bounded parser rejects it -> apply_set must NOT confirm."""
    def request(self, path, payload, timeout, max_bytes):
        if payload.startswith(b"SET "):
            return b"OK\n"                          # acked, so the read-back is what is tested
        return b"STATUS " + b"X=1 " * 5000 + b"\n"
    def send(self, path, payload, timeout):
        pass


def test_apply_set_oversized_readback_not_confirmed(tmp_path):
    sys = FakeSystem().system
    sys.unix = _StoreThenOversize()
    ok, confirmed, detail = dc.apply_set(sys, "433", "TXMODE", "DIRECT")
    assert not ok and not confirmed and "did not report" in detail.lower()


# --- TX-test STATS uses the ONE bounded parser --------------------------

def _life_stats(tmp_path, reply: bytes):
    from lhpc.core.lifecycle import Lifecycle
    from lhpc.core.config import Config, OperatorConfig
    from lhpc.core.paths import Paths
    sys = FakeSystem(unix_replies={"/fake/state/loraham/loraconf-r1.sock": reply}).system     # the baseline list: 433 is r1
    return Lifecycle(Paths(runtime_root=tmp_path), (), Config(operator=OperatorConfig()), sys)


def test_stats_txok_parses_valid(tmp_path):
    life = _life_stats(tmp_path, b"STATS TXOK=42 RXOK=7\n")
    assert life._stats_txok("433") == 42


def test_stats_txok_oversized_fails_closed(tmp_path):
    life = _life_stats(tmp_path, b"STATS " + b"X=1 " * 5000 + b"\n")   # > _MAX
    assert life._stats_txok("433") is None


def test_stats_txok_malformed_fails_closed(tmp_path):
    life = _life_stats(tmp_path, b"GARBAGE not stats\n")
    assert life._stats_txok("433") is None


# --- strict CONF parser grammar ----------------------------------------------

def test_prefix_must_match_exactly():
    assert not _view(b"STATUSX RADIO=READY TXMODE=MANAGED\n").reachable   # STATUSX != STATUS


def test_bare_token_among_valid_rejects_whole_response():
    assert not _view(b"STATUS RADIO=READY GARBAGE TXMODE=MANAGED\n").reachable


@pytest.mark.parametrize("reply", [
    pytest.param(b"STATUS =READY TXMODE=MANAGED\n", id="test_empty_key_rejected"),
    pytest.param(b"STATUS RADIO= TXMODE=MANAGED\n", id="test_empty_value_rejected"),
    pytest.param(b"STATUS RADIO=READY RADIO=BUSY\n", id="test_duplicate_key_rejected"),
    pytest.param(b"STATUS RADIO=RE\x01DY TXMODE=MANAGED\n", id="test_control_char_value_rejected"),
])
def test_status_reply_grammar_violation_rejected(reply):
    assert not _view(reply).reachable
