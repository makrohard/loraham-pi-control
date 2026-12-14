"""A firewall apply interrupted at every durable write is recovered and can be retried.

The root helper's apply (`firewall_helper.op_apply`) journals `firewall.journal.json` (begin),
writes the new snapshot to a staging name, journals `snapshot-staged`, loads and verifies the
live table, promotes the staging file over the canonical snapshot, records or drops the
transition file, writes the receipt `check.json` and its log line, syncs the etc directory and
removes the journal. The helper writes with its own `atomic_write`, `_durable_unlink`, `os.replace`
and `os.unlink` and syncs with `_fsync_dir` (it imports nothing from lhpc), which the harness
gates. Each case interrupts one write or directory sync (disk full, I/O error, Ctrl-C) while a
changed candidate replaces an applied one, and proves: the next check (`op_check`, the timer's and the
boot loader's entry, which run `recover()` first) leaves no journal or staging file and a live
table that is the canonical snapshot — old or new, never a mix — with a `verified` receipt, and
the same apply then succeeds.
"""
from __future__ import annotations

import errno
import json
import os

import pytest

from interrupts import FAILURES, durable_writes, run_interrupted, tree
from lhpc.core import firewall as fw
from lhpc.core import firewall_helper as fh

pytestmark = pytest.mark.safety("firewall-fail-closed")

# The record removal is the helper's own os.unlink (gated inside it, so its error handling runs);
# its error is raised, unlike the best-effort `_durable_unlink` removals'. The etc-directory sync
# before the journal removal raises too.
RAW = [(fh, "atomic_write"), (fh, "_durable_unlink", lambda e: None), (fh, "os.replace"),
       (fh, "os.unlink"), (fh, "_fsync_dir")]
# The re-apply's durable writes, in order (firewall_helper.py `op_apply`).
POINTS = [
    ("firewall_helper.atomic_write", "etc/firewall.journal.json"),               # begin
    ("firewall_helper.atomic_write", "etc/firewall.snapshot.json.staging-*"),
    ("firewall_helper.atomic_write", "etc/firewall.journal.json"),               # snapshot-staged
    ("os.replace", "etc/firewall.snapshot.json.staging-*"),                      # promote
    ("firewall_helper.atomic_write", "etc/firewall.transition.json"),
    ("firewall_helper.atomic_write", "run/check.json"),                          # the receipt
    ("firewall_helper.atomic_write", "run/firewall.log"),                        # its log line
    ("firewall_helper._fsync_dir", "etc"),                                       # the retire sync
    ("firewall_helper._durable_unlink", "etc/firewall.journal.json"),           # then the journal
]


def _candidate(allow, ingress=()):
    ep = {"id": "kiss.tnc.tcp-8001", "proto": "tcp", "family": "ipv4", "addr": "0.0.0.0",
          "port": 8001, "allow_cidrs": [allow], "selected": True, "deny_default": False,
          "auth": "none", "band": ""}
    return {"schema": fw.CANDIDATE_SCHEMA, "mode": "secure-default", "endpoints": [ep],
            "proxy_ingress": [{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": port,
                               "allow_cidrs": [allow]} for port in ingress],
            "ap": {"enabled": False, "interface": "", "cidr": ""}, "extra_allow": []}


# v2 narrows the endpoint and drops v1's proxy ingress, so the apply is transitional (the ingress
# stays allowed until the cleanup apply) and writes the transition record too.
V1 = _candidate("192.168.178.0/24", ingress=(8443,))
V2 = _candidate("10.0.0.0/8")


class _Nft:
    """The helper's `Sys` seam over a simulated kernel table: `nft -f` loads a text, `nft -j list
    table` lists exactly the model that text was rendered from (handles as the kernel adds them),
    so the helper's real live verification decides."""

    def __init__(self, models):
        self.models = models            # rendered nft text -> the model it came from
        self.loaded = None

    def run(self, argv, timeout=30.0, stdin_text=None):
        if argv[:3] == ["nft", "-c", "-f"]:
            return 0, "", ""
        if argv[:2] == ["nft", "-f"]:
            self.loaded = stdin_text
            return 0, "", ""
        if argv[:4] in (["nft", "-j", "list", "ruleset"], ["nft", "-j", "list", "tables"]):
            tables = [{"table": {"family": "inet", "name": "lhpc"}}] if self.loaded else []
            return 0, json.dumps({"nftables": tables}), ""
        if argv[:4] == ["nft", "-j", "list", "table"]:
            if self.loaded is None:
                return 1, "", "Error: No such file or directory"
            listing = fh.expected_listing(self.models[self.loaded])
            for i, entry in enumerate(listing):
                for body in entry.values():
                    body["handle"] = i + 1
            return 0, json.dumps({"nftables": [{"metainfo": {"version": "1.1.3"}}, *listing]}), ""
        if argv[:2] == ["nft", "destroy"]:
            self.loaded = None
            return 0, "", ""
        return 0, "", ""

    def boot_id(self):
        return "boot-1"

    def boottime(self):
        return 1234.5

    def walltime(self):
        return 1_784_900_000.0


@pytest.fixture
def box(tmp_path, monkeypatch):
    """V1 applied and verified; returns (nft, apply-V2, etc, run)."""
    models = {}
    real_render = fh.render_nft_text

    def render(model):                  # spy: remember which model each loaded text came from
        text = real_render(model)
        models[text] = model
        return text
    monkeypatch.setattr(fh, "render_nft_text", render)
    etc, run = tmp_path / "etc", tmp_path / "run"
    nft = _Nft(models)
    for name, cand in (("v1.json", V1), ("v2.json", V2)):
        (tmp_path / name).write_text(json.dumps(cand))
    assert fh.op_apply(nft, str(tmp_path / "v1.json"), etc_dir=str(etc), run_dir=str(run)) == fh.EXIT_OK
    return nft, lambda: fh.op_apply(nft, str(tmp_path / "v2.json"), etc_dir=str(etc),
                                    run_dir=str(run)), etc, run


# best-effort points: an OSError there is swallowed and the apply goes on
LOG_LINE = POINTS.index(("firewall_helper.atomic_write", "run/firewall.log"))
JOURNAL_REMOVAL = len(POINTS) - 1


@pytest.fixture
def failing_os(monkeypatch):
    """`failing_os(name, target)` makes EVERY `os.<name>` call on `target` fail with EIO (a failing
    SD card) until `failing_os(name, None)`; the helper's own error handling decides. `target` is
    matched by device and inode: a path for `unlink`, the open directory for `fsync`."""
    targets = {}

    def ident(x):
        st = os.fstat(x) if isinstance(x, int) else os.stat(x)
        return st.st_dev, st.st_ino

    def gate(name, real):
        def call(x, *args, **kwargs):
            if targets.get(name) is not None:
                try:
                    hit = ident(x) == ident(targets[name])
                except OSError:
                    hit = False
                if hit:
                    raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real(x, *args, **kwargs)
        return call

    for name in ("fsync", "unlink"):
        monkeypatch.setattr(os, name, gate(name, getattr(os, name)))

    def switch(name, target):
        targets[name] = target
    return switch


def _settled(nft, etc, run):
    """No journal, staging or temp file; the live table is the canonical snapshot; the receipt
    says verified. Returns the snapshot's intent hash."""
    names = set(tree(etc)) | {f"run/{n}" for n in tree(run)}
    assert "firewall.journal.json" not in names
    assert not [n for n in names if ".staging-" in n or ".tmp" in n]
    snap = json.loads((etc / "firewall.snapshot.json").read_text())
    assert nft.loaded == snap["nft_text"]
    assert json.loads((run / "check.json").read_text())["verdict"] == "verified"
    return snap["intent_hash"]


def test_the_reapply_writes_exactly_the_pinned_points(tmp_path, box):
    nft, apply, _etc, _run = box
    with durable_writes(tmp_path, raw=RAW) as log:
        assert apply() == fh.EXIT_OK
    assert log == POINTS


@pytest.mark.parametrize("failure", sorted(FAILURES))
@pytest.mark.parametrize("point", range(len(POINTS)), ids=[f"{w}:{p}" for w, p in POINTS])
def test_an_interrupted_apply_recovers_and_retries(tmp_path, box, point, failure, failing_os):
    nft, apply, etc, run = box
    v1, v2 = fw.intent_hash(V1), fw.intent_hash(V2)
    _, outcome = run_interrupted(tmp_path, apply, fail_at=point, exc=FAILURES[failure], raw=RAW)
    journal = etc / "firewall.journal.json"
    swallowed = failure != "KeyboardInterrupt" and point in (LOG_LINE, JOURNAL_REMOVAL)
    # the journal is retired only after every step before it succeeded (the begin write at
    # point 0 fails before any journal exists)
    if point >= 1 and not (swallowed and point == LOG_LINE):
        assert journal.exists()
    if failure == "KeyboardInterrupt":
        assert isinstance(outcome, KeyboardInterrupt)
    else:   # a propagated OSError is one line + EXIT_INTERNAL; a swallowed one lets the apply finish
        assert outcome == (fh.EXIT_OK if swallowed else fh.EXIT_INTERNAL)
    if journal.exists():
        # the recovery, too, keeps the journal while the etc directory cannot be synced
        failing_os("fsync", etc)
        rc = fh.op_check(nft, etc_dir=str(etc), run_dir=str(run))
        assert journal.exists()
        assert rc == fh.EXIT_INTERNAL
        failing_os("fsync", None)

    # (a)+(b) the next check recovers: old or new ruleset whole, live == canonical, verified
    assert fh.op_check(nft, etc_dir=str(etc), run_dir=str(run)) == fh.EXIT_OK
    settled = _settled(nft, etc, run)
    assert settled in (v1, v2)
    # the transition record belongs to the settled snapshot: v2's (keeps v1's proxy ingress)
    # when the apply was finished, v1's (none) when it was rolled back
    record = etc / "firewall.transition.json"
    if settled == v2:
        assert json.loads(record.read_text())["old_allow"] == V1["proxy_ingress"]
    else:
        assert not record.exists()
    # (c) the retry applies v2
    assert apply() == fh.EXIT_OK
    assert _settled(nft, etc, run) == v2


def _proxy(port, allow):
    c = _candidate("192.168.178.0/24")
    c["proxy_ingress"] = [{"proto": "tcp", "family": "ipv4", "addr": "0.0.0.0", "port": port,
                           "allow_cidrs": [allow]}]
    return c


def _applier(tmp_path, nft, etc, run):
    def apply(cand, name, cleanup=False):
        (tmp_path / name).write_text(json.dumps(cand))
        return fh.op_apply(nft, str(tmp_path / name), cleanup=cleanup, etc_dir=str(etc),
                           run_dir=str(run))
    return apply


def test_interrupted_record_writes_never_reopen_a_narrowed_scope(tmp_path, box):
    # Two transitional applies in a row are cut at their transition record write; the recovery
    # must leave the record of the apply it finished, or a later apply brings back an
    # allowance an earlier apply had narrowed.
    nft, _apply, etc, run = box
    narrow, broad = "192.168.178.0/24", "10.0.0.0/8"
    apply = _applier(tmp_path, nft, etc, run)
    record_write = POINTS.index(("firewall_helper.atomic_write", "etc/firewall.transition.json"))
    assert apply(_proxy(8443, broad), "c1.json") == fh.EXIT_OK
    assert apply(_proxy(9444, narrow), "c2.json") == fh.EXIT_OK       # keeps 8443 from /8
    c2_record = (etc / "firewall.transition.json").read_text()
    staging = POINTS.index(("firewall_helper.atomic_write", "etc/firewall.snapshot.json.staging-*"))
    run_interrupted(tmp_path, lambda: apply(_proxy(8443, narrow), "c3.json"),
                    fail_at=staging, exc=FAILURES["EIO"], raw=RAW)
    assert fh.op_check(nft, etc_dir=str(etc), run_dir=str(run)) == fh.EXIT_OK
    assert (etc / "firewall.transition.json").read_text() == c2_record  # rolled back: old record
    for port, name in ((8443, "c3.json"), (9555, "c4.json")):           # 8443 narrowed, then moved
        run_interrupted(tmp_path, lambda: apply(_proxy(port, narrow), name),
                        fail_at=record_write, exc=FAILURES["EIO"], raw=RAW)
        assert fh.op_check(nft, etc_dir=str(etc), run_dir=str(run)) == fh.EXIT_OK
    assert apply(_proxy(9555, narrow), "c4.json") == fh.EXIT_OK
    _settled(nft, etc, run)
    model = json.loads((etc / "firewall.snapshot.json").read_text())["model"]
    assert [r.get("saddr") for r in model["rules"]
            if r["action"] == "accept" and r.get("port") == 8443] == [narrow]


@pytest.mark.parametrize("failure", sorted(FAILURES))
def test_a_cut_record_removal_is_finished_by_the_recovery(tmp_path, box, failure):
    # The cleanup apply removes the record at the slot where a transitional apply writes it.
    # A crash or an error there, and again in the first recovery, keeps the journal until a
    # recovery has removed the record.
    nft, _apply, etc, run = box
    apply = _applier(tmp_path, nft, etc, run)
    record, journal = etc / "firewall.transition.json", etc / "firewall.journal.json"
    removal = ("os.unlink", "etc/firewall.transition.json")
    assert apply(_proxy(8443, "10.0.0.0/8"), "c1.json") == fh.EXIT_OK
    assert apply(_proxy(9444, "192.168.178.0/24"), "c2.json") == fh.EXIT_OK
    assert record.exists()
    slot = POINTS.index(("firewall_helper.atomic_write", "etc/firewall.transition.json"))
    log, _ = run_interrupted(tmp_path, lambda: apply(_proxy(9444, "192.168.178.0/24"), "c2.json",
                                                     cleanup=True),
                             fail_at=slot, exc=FAILURES[failure], raw=RAW)
    assert log[slot] == removal
    assert record.exists() and journal.exists()
    log, _ = run_interrupted(tmp_path, lambda: fh.op_check(nft, etc_dir=str(etc), run_dir=str(run)),
                             fail_at=0, exc=FAILURES[failure], raw=RAW)
    assert log[0] == removal                                    # the recovery's first write
    assert record.exists() and journal.exists()
    assert fh.op_check(nft, etc_dir=str(etc), run_dir=str(run)) == fh.EXIT_OK
    _settled(nft, etc, run)
    assert not record.exists()


def test_a_cleanup_apply_keeps_its_journal_until_the_etc_directory_is_synced(tmp_path, box, monkeypatch,
                                                                            failing_os):
    # The record is already removed when the sync fails; the recovery finds it absent and must
    # still sync before the journal goes.
    nft, _apply, etc, run = box
    apply = _applier(tmp_path, nft, etc, run)
    record, journal = etc / "firewall.transition.json", etc / "firewall.journal.json"
    assert apply(_proxy(8443, "10.0.0.0/8"), "c1.json") == fh.EXIT_OK
    assert apply(_proxy(9444, "192.168.178.0/24"), "c2.json") == fh.EXIT_OK
    assert record.exists()
    real_run = nft.run

    def run_cmd(argv, timeout=30.0, stdin_text=None):
        if argv[:2] == ["nft", "-f"]:
            failing_os("fsync", etc)            # from the live load on (journal written) the etc sync fails
        return real_run(argv, timeout, stdin_text)
    monkeypatch.setattr(nft, "run", run_cmd)
    rc = apply(_proxy(9444, "192.168.178.0/24"), "c2.json", cleanup=True)
    assert journal.exists() and not record.exists()
    assert rc == fh.EXIT_INTERNAL
    rc = fh.op_check(nft, etc_dir=str(etc), run_dir=str(run))
    assert journal.exists()
    assert rc == fh.EXIT_INTERNAL
    monkeypatch.setattr(nft, "run", real_run)
    failing_os("fsync", None)
    assert fh.op_check(nft, etc_dir=str(etc), run_dir=str(run)) == fh.EXIT_OK
    _settled(nft, etc, run)
    assert not record.exists()


def test_a_failed_apply_keeps_its_journal_until_the_etc_directory_is_synced(box, monkeypatch, failing_os):
    nft, apply, etc, run = box
    journal, v1_text, real_run = etc / "firewall.journal.json", nft.loaded, nft.run

    def run_cmd(argv, timeout=30.0, stdin_text=None):
        if argv[:2] == ["nft", "-f"] and stdin_text != v1_text:
            failing_os("fsync", etc)            # v2's load fails; from here the etc sync fails too
            return 1, "", "Error: load failed"
        return real_run(argv, timeout, stdin_text)
    monkeypatch.setattr(nft, "run", run_cmd)
    rc = apply()
    assert journal.exists()
    assert rc == fh.EXIT_INTERNAL
    assert json.loads((run / "check.json").read_text())["verdict"] == "error"
    failing_os("fsync", None)
    assert fh.op_check(nft, etc_dir=str(etc), run_dir=str(run)) == fh.EXIT_OK    # rolled back
    assert _settled(nft, etc, run) == fw.intent_hash(V1)


def _reset_files(etc, run):
    return [n for n in ("firewall.snapshot.json", "firewall.transition.json", "firewall.meta.json",
                        "firewall.journal.json") if (etc / n).exists()] + (
        ["check.json"] if (run / "check.json").exists() else [])


def test_a_reset_keeps_its_journal_until_the_etc_directory_is_synced(box, failing_os):
    nft, _apply, etc, run = box
    journal = etc / "firewall.journal.json"
    meta = json.loads((etc / "firewall.meta.json").read_text())
    journal.write_text(json.dumps({"op": "reset", "phase": "begin", "meta": meta}))  # a cut reset
    failing_os("fsync", etc)
    rc = fh.op_check(nft, etc_dir=str(etc), run_dir=str(run))
    assert journal.exists()
    assert rc == fh.EXIT_INTERNAL
    failing_os("fsync", None)
    fh.op_check(nft, etc_dir=str(etc), run_dir=str(run))        # finishes the reset
    assert not journal.exists() and not (etc / "firewall.meta.json").exists()
    assert nft.loaded is None


def test_a_reset_keeps_its_journal_while_a_state_file_cannot_be_removed(box, failing_os, capsys):
    nft, _apply, etc, run = box
    snapshot, journal = etc / "firewall.snapshot.json", etc / "firewall.journal.json"
    failing_os("unlink", snapshot)
    rc = fh.op_reset(nft, etc_dir=str(etc), run_dir=str(run))
    assert journal.exists() and snapshot.exists()
    assert rc == fh.EXIT_INTERNAL
    assert "firewall operation failed (" in capsys.readouterr().out
    failing_os("unlink", None)
    fh.op_check(nft, etc_dir=str(etc), run_dir=str(run))        # finishes the reset
    assert _reset_files(etc, run) == ["check.json"]             # the check's own receipt only


def test_a_failed_directory_sync_is_raised(tmp_path, failing_os):
    failing_os("fsync", tmp_path)
    with pytest.raises(OSError):
        fh._fsync_dir(str(tmp_path))
