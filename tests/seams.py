"""Shared start-path probes for the ordinary tests (core/ and stacks/), beside `htmlq` and
`repo_paths`: importable as a plain module because pytest puts this directory on `sys.path`.

    from seams import LifecycleSeam, entry_args, exe, fake_kernel_clock, observe_refused_writes, outcomes, every_stack,
        readable_heads, seed_built, seed_installed, write_own_rev
"""


def exe(spec, default):
    """argv[0] of a hand-built process of the spec: this install's interpreter when the spec names one (`exec_path`,
    resolved by the service), else `default`."""
    return spec.exec_path or default


def entry_args(spec):
    """The argv tokens naming the program an interpreter spec runs (`-m <entry>`), else none: a hand-built
    argv of the spec is [exec_name, *entry_args(spec), *all_args, ...]."""
    return ("-m", spec.entry) if spec.entry else ()


class LifecycleSeam(Exception):
    """Raised at the first lifecycle side effect (daemon ensure / config write) — proves whether a
    start reached the seam or was blocked BEFORE any side effect, without launching anything."""


def observe_refused_writes(monkeypatch):
    """An Event set the first time a config WRITER is refused the exclusive flock — the moment
    the stability guard is doing its job. The kernel flock is the collaborator stubbed here,
    and only to watch: every call is passed through unchanged. Only config.py's calls route
    through the proxy (the guard itself flocks through its own import), so the event can only
    mean a writer met a held guard. Waiting on it, instead of sleeping and hoping the save
    thread had reached the lock, is what lets the negative assertion below fail.

    `unserved` holds the lock files that were refused and not granted since. A writer that ignores the
    refusal and goes on leaves its file there, so each user ends with `assert not refused.unserved`."""
    import fcntl as _fcntl
    import threading

    from lhpc.core import config as cfgmod
    refused = threading.Event()
    refused.unserved = set()

    class _Watched:
        def __getattr__(self, name):
            return getattr(_fcntl, name)

        def flock(self, fh, op):
            writer = op == (_fcntl.LOCK_EX | _fcntl.LOCK_NB)
            try:
                _fcntl.flock(fh, op)
            except OSError:
                if writer:
                    refused.unserved.add(fh)
                    refused.set()
                raise
            if writer:
                refused.unserved.discard(fh)

    monkeypatch.setattr(cfgmod, "fcntl", _Watched())
    return refused


def seed_built(tmp_path, *rels):
    """Installed AND built, through the real filesystem seams `is_installed`/`is_built` read: the
    source directory exists and the declared `bin` inside it is a file."""
    for rel in rels:
        (tmp_path / "src" / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / "src" / rel).write_text("#!bin")


def every_stack() -> tuple:
    """Every stack id of the shipped manifest: a test that walks every Apps row installs them all (seed_installed)."""
    from lhpc.core.manifest import load_manifest
    return tuple(s.id for s in load_manifest())


def seed_installed(root, *sids, git=False) -> set:
    """Stacks `sids` installed under the runtime root `root`, as the service reads them: a sourced main's source
    directory (the service's own Paths resolve it) goes into the returned set, a FakeSystem's `paths` (its source
    probe reads `not-a-repo` = on the box; with `git`, also its `.git`: a checkout whose git status the FakeSystem
    does not answer reads `unknown`); a source-less main's `build_root` is made on the real disk."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    paths = Paths(runtime_root=root)
    svc, out = ControllerService(system=FakeSystem().system, paths=paths), set()
    for sid in sids:
        main = svc.stack(sid).main_component
        if main.source:
            src = str(paths.resolve_source(main.source.path))
            out |= {src, f"{src}/.git"} if git else {src}
        else:
            paths.under(*main.build_root.split("/")).mkdir(parents=True, exist_ok=True)
    return out


def seed_framing_driver(root):
    """A Reticulum node built at the pins: its venv carries the LoRa driver's RNode framing module
    (the pinned rns-lora-interface has it). Framing is on by default since 0.14.0, and the start
    gate refuses a built driver without it, so a box that starts Reticulum needs this."""
    drv = root / "src" / "reticulum" / ".venv" / "lib" / "python3.13" / "site-packages" / "loraham_rns"
    drv.mkdir(parents=True, exist_ok=True)
    (drv / "framing.py").write_text("")


def outcomes(res):
    """What a start actually produced — an `any(...)` assertion otherwise reports only False,
    which is unusable when the run that fails is a CI runner you cannot attach to."""
    return [(r.component, getattr(r.outcome, "name", r.outcome), (r.summary or "")[:90])
            for r in res.results]


def readable_heads(root, sha="a" * 40):
    """`FakeSystem(commands=…)` entries answering `git rev-parse HEAD` for every shipped
    component's checkout under `root`: a build receipt then records real revisions (an
    unreadable one, `unknown`, never reads built)."""
    from lhpc.core.manifest import load_manifest
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import CommandResult
    paths = Paths(runtime_root=root)
    return {("git", "-C", str(paths.resolve_source(c.source.path)), "rev-parse", "HEAD"):
            CommandResult(0, sha + "\n", "")
            for st in load_manifest() for c in st.components if c.source}


def write_own_rev(svc, comp):
    """The side file a SOURCE build of a binary-capable component writes beside its marker
    (its own checkout's revision; nothing for any other component), as `svc.build` writes it."""
    rev = svc._own_rev(comp)
    if rev is not None:
        rev[0].parent.mkdir(parents=True, exist_ok=True)
        rev[0].write_text(rev[1])


# /etc/adjtime of a machine whose hardware clock keeps local time (a PC that also runs Windows), and of one in UTC
LOCAL_RTC = "0.0 0 0.0\n0\nLOCAL\n"
UTC_RTC = "0.0 0 0.0\n0\nUTC\n"


def fake_kernel_clock(monkeypatch, rc: int, status: int, maxerror: int, adjtime: str = "", timesyncd_synced: bool = False):
    """`read_kernel_time_state` meets this ntp_adjtime answer and these files, never the host's."""
    import ctypes

    from lhpc.core import clock_sources, service_system
    from lhpc.core.probes.backends import FakeSystem

    class _FakeLibc:
        def ntp_adjtime(self, ptr):
            tx = ctypes.cast(ptr, ctypes.POINTER(service_system._Timex)).contents
            tx.status, tx.maxerror = status, maxerror
            return rc

    fake = FakeSystem(files={"/etc/adjtime": adjtime},
                      paths={"/run/systemd/timesync/synchronized"} if timesyncd_synced else set())
    monkeypatch.setattr(service_system, "_libc", lambda: _FakeLibc())
    monkeypatch.setattr(clock_sources, "_HOST_FS", fake.system.fs)
