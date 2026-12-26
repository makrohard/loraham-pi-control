"""Isolated tests for the controller deployment scripts install.sh / uninstall.sh.

Everything runs in a temp HOME with a fake `git`/`systemctl`/`lhpc` on PATH — no real services,
and never the developer machine's live deployment. The `git clone` of the *canonical* repo is
served from a local clone of this very checkout, so the controller-identity check is real without
reaching GitHub.

The `slow` tests run install.sh as shipped, which creates a real venv and pip-installs the lock and
the checkout into it. The autouse `_no_pip_install` guard patches an in-process runner a bash
subprocess never traverses, so these tests keep pip off the network through its environment:
`_offline_pip_env` gives it the wheelhouse CI's acquire step fills (`LHPC_TEST_WHEELHOUSE`) and no
index. Without a wheelhouse they skip locally and fail under CI.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
from pathlib import Path

import pytest

import ci_env
import repo_paths
from lhpc.core import updater_units as _updater_units

REPO = repo_paths.REPO
INSTALL = REPO / "install.sh"
HOST_NGINX = any(Path(p).exists() for p in ("/usr/sbin/nginx", "/usr/bin/nginx"))   # install.sh finds it there
UNINSTALL = REPO / "uninstall.sh"
_REAL_GIT = "/usr/bin/git"


def _fake_bin(tmp_path: Path, *, git_src: Path | None = None, systemctl: str = "ok",
              trap_lhpc: bool = False, break_restore: bool = False, hotspot: str = "") -> Path:
    """A bin dir (prepended to PATH) with fakes. `git_src` makes `git clone` serve a local
    clone of that repo as the canonical origin. `systemctl` = ok|stopfail|reloadfail|absent.
    `trap_lhpc` installs an `lhpc` that fails the test if the uninstaller ever calls it.
    `break_restore` overlays an `mv` that fails ONLY the restore direction (a `*.uninstall-staged`
    source), to simulate a rollback that cannot complete — staging and all other moves still pass.
    `nmcli` is always a fake: `hotspot` = whether the access point lhpc-hotspot starts by itself ("" = there is none);
    a "refused" one cannot be changed, and "silent" is a NetworkManager that does not run."""
    b = tmp_path / "fakebin"
    b.mkdir(exist_ok=True)
    (b / "nmcli").write_text(
        f'#!/usr/bin/env bash\necho "$*" >> "{tmp_path / "nmcli.log"}"\n[ -n "{hotspot}" ] || exit 10\n[ "{hotspot}" != silent ] || exit 8\n'
        f'case "$*" in *modify*) [ "{hotspot}" != refused ] ;; *) echo "{"yes" if hotspot == "refused" else hotspot}" ;; esac\n')
    (b / "nmcli").chmod(0o755)
    if break_restore:
        # The source (second-to-last positional arg of `mv -f SRC DST`) ending in .uninstall-staged
        # marks the restore rename; fail exactly those so restore_staged cannot complete.
        (b / "mv").write_text(
            "#!/usr/bin/env bash\n"
            'args=(); for a in "$@"; do case "$a" in -*) ;; *) args+=("$a");; esac; done\n'
            'n=${#args[@]}\n'
            'if [ "$n" -ge 2 ]; then case "${args[$((n-2))]}" in *.uninstall-staged) exit 1;; esac; fi\n'
            'exec /bin/mv "$@"\n')
        (b / "mv").chmod(0o755)
    elif (b / "mv").exists():
        (b / "mv").unlink()          # a later run in the same tmp_path must not inherit a broken mv
    if git_src is not None:
        # A fake `git clone` that serves this checkout as the canonical origin AND overlays the
        # working tree's uncommitted (tracked-modified + non-ignored untracked) files — so a
        # not-yet-committed feature (e.g. lhpc/core/updater_units.py) is present in the deployed
        # checkout, matching the post-commit reality the deployment expects.
        (b / "git").write_text(
            "#!/usr/bin/env bash\nset -e\n"
            f'REAL="{_REAL_GIT}"\n'
            f'SRC="{git_src}"\n'
            'if [ "${1:-}" = "clone" ]; then\n'
            '  dest=""; for a in "$@"; do dest="$a"; done\n'
            # Deploy the COMMIT UNDER TEST, then name it `main` in the destination.
            #
            # This used to `clone --branch main` from the checkout and overlay `main...HEAD`
            # on top. That needed a local `main` REF to exist in the source repo, which is an
            # ambient property of the working copy, not of the code: a PR checkout (detached
            # at the merge ref, `--single-branch`) has no `main`, so `git clone` died with
            # "Remote branch main not found in upstream origin" and these six tests failed on
            # every branch build while passing locally. Resolving HEAD and force-creating the
            # branch works from a branch, a detached HEAD or main itself, and deploys exactly
            # the code under test instead of main-plus-a-patch.
            #
            # install.sh still refuses a checkout that is not on `main` — a real property we
            # keep exercising, which is why the destination branch is named `main` here.
            '  sha="$("$REAL" -C "$SRC" rev-parse HEAD)"\n'
            '  "$REAL" clone --quiet --no-checkout "$SRC" "$dest"\n'
            '  "$REAL" -C "$dest" checkout --quiet -B main "$sha"\n'
            '  "$REAL" -C "$dest" remote set-url origin '
            '"https://github.com/makrohard/loraham-pi-control.git"\n'
            # Committed work is already present via the sha above; only UNCOMMITTED files
            # (tracked-modified + non-ignored untracked) still need overlaying, so a
            # not-yet-committed feature is present in the deployed checkout.
            '  ( cd "$SRC" && "$REAL" ls-files -m -o --exclude-standard | sort -u ) '
            '| while IFS= read -r f; do\n'
            '    [ -f "$SRC/$f" ] || continue\n'
            '    mkdir -p "$dest/$(dirname "$f")"; cp "$SRC/$f" "$dest/$f"\n'
            '  done\n'
            '  exit 0\nfi\nexec "$REAL" "$@"\n')
        (b / "git").chmod(0o755)
    if systemctl != "absent":
        log = tmp_path / "systemctl.log"
        if systemctl == "stopfail":
            fail = 'if [ "$2" = "stop" ]; then exit 1; fi\n'
        elif systemctl == "reloadfail":
            fail = 'if [ "$2" = "daemon-reload" ]; then exit 1; fi\n'
        elif systemctl == "bootenablefail":
            fail = ('if [ "$2" = "enable" ] && [ "$3" = "lhpc-boot-restore.service" ]; '
                    'then exit 1; fi\n')
        else:
            fail = ""
        (b / "systemctl").write_text(
            f'#!/usr/bin/env bash\necho "$@" >> "{log}"\n{fail}exit 0\n')
        (b / "systemctl").chmod(0o755)
        (b / "loginctl").write_text("#!/usr/bin/env bash\nexit 0\n")
        (b / "loginctl").chmod(0o755)
    if trap_lhpc:
        (b / "lhpc").write_text(
            f'#!/usr/bin/env bash\ntouch "{tmp_path}/LHPC_WAS_CALLED"\nexit 0\n')
        (b / "lhpc").chmod(0o755)
    return b


_HOST_FW_STATE = Path("/etc/lhpc").exists() or any(
    Path("/etc/systemd/system").glob("lhpc-firewall*"))
# uninstall.sh's fail-closed firewall preflight reads the real canonical roots. On a host that
# genuinely carries LHPC firewall state (an operator box) these tests would be judging that host,
# not the script, so they skip with a reason instead. CI and the lab are clean.
pytestmark = pytest.mark.skipif(
    _HOST_FW_STATE, reason="this host carries real LHPC firewall state under /etc/lhpc")


def _offline_pip_env(env):
    """`env` for a real install.sh run: pip reads only the wheelhouse in `LHPC_TEST_WHEELHOUSE`, never an index, and
    no inherited `PIP_*` setting. Without a wheelhouse a local run skips, CI fails (rule E7)."""
    wheels = env.get("LHPC_TEST_WHEELHOUSE", "")
    if not wheels:
        why = ("no LHPC_TEST_WHEELHOUSE; make one with `python -m pip download --require-hashes --no-deps "
               "--only-binary=:all: --python-version <X.Y of /usr/bin's python3> -d <dir> -r requirements.txt`")
        if ci_env.under_ci():
            pytest.fail(why)
        pytest.skip(why)
    return {**{k: v for k, v in env.items() if not k.startswith("PIP_")},
            "PIP_NO_INDEX": "1", "PIP_FIND_LINKS": wheels}


def _run(script: Path, args, home: Path, fakebin: Path, *, real_first=False, offline_pip=False, stdout=None,
         stderr=None, no_terminal=False):
    path = f"{fakebin}:/usr/bin:/bin" if not real_first else f"/usr/bin:/bin:{fakebin}"
    env = {**os.environ, "HOME": str(home), "PATH": path}
    env.pop("VIRTUAL_ENV", None)
    if offline_pip:                                 # a real install.sh run: its pip installs from the wheelhouse
        env = _offline_pip_env(env)
    # The SHIPPED script, executed as shipped. Dangerous external commands are sandboxed by the
    # fake bin on PATH; the script itself is never rewritten, so these tests cannot pass against a
    # program the product does not have. uninstall.sh reads the canonical firewall roots
    # (/etc/lhpc, /etc/systemd/system) in its fail-closed preflight — a host that carries real LHPC
    # firewall state is skipped at module level rather than being handed a doctored script.
    # `stdout` / `stderr`: an open file in place of the captured pipe (/dev/full: every write fails, as on a
    # terminal that is gone). `no_terminal`: a question reads no answer, also when pytest itself runs in a terminal.
    return subprocess.run(["bash", str(script), *args], env=env, cwd=str(home), stdout=stdout or subprocess.PIPE,
                          stderr=stderr or subprocess.PIPE, text=True, timeout=600, start_new_session=no_terminal)


def _deployment(root: Path, *, unit_home: Path, unit_target: Path | None = None,
                link_target: Path | None = None, marker: bool = True, canonical_units: bool = True,
                compatible: bool = False):
    """An installed layout laid out by the REAL `lhpc bootstrap` (its dirs and its doc links into
    the checkout, as install.sh step 3 makes them), with a WORKING venv/python (symlinked to this
    interpreter, which has lhpc importable) so uninstall's byte-exact unit render works, plus CANONICAL web+updater
    units and a root marker (`compatible`: the other release's units where it changes one, read
    `compatible`). `unit_target`/`link_target` default to this root; point them elsewhere to model
    another deployment's integration that must be left untouched."""
    import sys as _sys

    from lhpc.core import updater_units as _U
    checkout = root / "src" / "loraham-pi-control"
    (checkout / "docs").mkdir(parents=True, exist_ok=True)
    (checkout / "README.md").write_text("readme\n")
    subprocess.run([_sys.executable, "-m", "lhpc", "bootstrap", "--yes"], cwd=str(root), check=True,
                   env={**os.environ, "HOME": str(unit_home), "LHPC_RUNTIME_ROOT": str(root),
                        "PYTHONPATH": str(REPO)}, capture_output=True, text=True, timeout=120)
    for d in ("venv/lhpc/bin", "state/locks", "state/graywolf"):         # what bootstrap does not make
        (root / d).mkdir(parents=True, exist_ok=True)
    (root / "config" / "local.toml").write_text('[operator]\ncallsign = "KEEP"\n')
    (root / "config" / "secrets.toml").write_text("hmac = 'x'\n")
    (root / "state" / "locks" / "controller-runtime").write_text("")
    (root / "state" / "graywolf" / "graywolf.db").write_text("APP-DATA")       # kept by default
    (root / "profiles" / "known-working.toml").write_text("KEEP")
    # Executable fake controller: the uninstall quiescence gate invokes `lhpc _controller-uninstall-prep`
    # (answered "quiescent" -> exit 0 so teardown runs) and the ATOMIC guard claim/release, which we
    # delegate to the REAL CLI (via the fake python) so the guard file is created/removed for real.
    _lhpc = root / "venv" / "lhpc" / "bin" / "lhpc"
    _lhpc.write_text(
        "#!/bin/sh\ncase \"$1\" in\n"
        "  _controller-uninstall-prep) exit 0 ;;\n"
        f"  _uninstall-guard-claim|_uninstall-guard-release) exec \"{root}/venv/lhpc/bin/python\" -m lhpc \"$@\" ;;\n"
        "esac\n")
    _lhpc.chmod(0o755)
    # a python that imports lhpc from ANY cwd (a real deployment venv has lhpc pip-installed;
    # here we point PYTHONPATH at the dev checkout) so uninstall's byte-exact render works.
    py = root / "venv" / "lhpc" / "bin" / "python"
    py.write_text(f"#!/bin/sh\nexport PYTHONPATH={REPO}\nexec {_sys.executable} \"$@\"\n")
    py.chmod(0o755)
    if marker:
        (root / ".lhpc-root").write_text('{"schema_version": 1, "root": "%s"}\n' % root)
    ut = unit_target or root
    unit_dir = unit_home / ".config" / "systemd" / "user"
    unit_dir.mkdir(parents=True, exist_ok=True)
    if canonical_units:
        r, co, venv = _U.deployment_paths(str(ut))
        for k in _U.ALL_UNITS:
            nxt = _U.render_compatible(k, r, co, venv) if compatible else None
            (unit_dir / k).write_text(nxt or _U.render(k, r, co, venv))
    else:
        (unit_dir / "lhpc-web.service").write_text(
            f"[Service]\nEnvironment=LHPC_RUNTIME_ROOT={ut}\n"
            f"ExecStart={ut}/venv/lhpc/bin/lhpc web --host 127.0.0.1 --port 8770\n")
    lt = link_target or root
    localbin = unit_home / ".local" / "bin"
    localbin.mkdir(parents=True, exist_ok=True)
    (localbin / "lhpc").symlink_to(lt / "venv" / "lhpc" / "bin" / "lhpc")


# =============================================================================== install.sh

def test_install_refuses_existing_checkout_without_touching_it(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    co = root / "src" / "loraham-pi-control"
    co.mkdir(parents=True)
    (co / ".git").mkdir()
    (co / "SENTINEL").write_text("do-not-touch")
    fb = _fake_bin(tmp_path, git_src=REPO)   # git present, but a clone must NOT happen
    r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert "not an uninstall remainder" in out and "found src" in out    # freshness refusal
    assert (co / "SENTINEL").read_text() == "do-not-touch"   # untouched
    # No fresh clone happened over it (the sentinel + our fake .git are intact).
    assert (co / ".git").is_dir() and not (co / "lhpc").exists()


def test_install_refuses_install_at_home(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    fb = _fake_bin(tmp_path)
    r = _run(INSTALL, ["--target", str(home), "--no-service"], home, fb)
    assert r.returncode != 0 and "install directly at" in (r.stdout + r.stderr)


def test_install_refuses_symlinked_config_remainder(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"; root.mkdir(parents=True)
    outside = tmp_path / "outside"; outside.mkdir()
    (root / "config").symlink_to(outside)          # a symlinked reused member
    fb = _fake_bin(tmp_path)
    r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    assert r.returncode != 0 and "symlink" in (r.stdout + r.stderr)


@pytest.mark.needs_nonroot
def test_install_refuses_a_state_folder_whose_links_it_cannot_see(tmp_path):
    """`state/` can be read but not searched and holds a link alone: listing it works, and the link does not look like one."""
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    _remainder(root)
    shutil.rmtree(root / "state")
    (root / "state").mkdir()
    (root / "state" / "graywolf").symlink_to(tmp_path)
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, clone_fails=True)
    (root / "state").chmod(0o400)
    try:
        r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    finally:
        (root / "state").chmod(0o700)
    assert r.returncode != 0 and "state cannot be read" in r.stderr and "1/4" not in r.stdout, r.stdout + r.stderr
    assert (root / "state" / "graywolf").is_symlink() and (root / "config" / "local.toml").is_file()


def test_install_refuses_linked_app_data_in_state(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    _remainder(root)
    outside = tmp_path / "outside"
    (root / "state" / "meshcore").rename(outside)
    (root / "state" / "meshcore").symlink_to(outside)
    r = _run(INSTALL, ["--target", str(root), "--no-service"], home, _fake_bin(tmp_path))
    assert r.returncode != 0 and "state/meshcore is a symlink" in r.stderr, r.stdout + r.stderr
    assert "1/4" not in r.stdout and outside.is_dir() and (root / "config" / "local.toml").is_file()


def test_install_refuses_symlinked_ancestor(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    realparent = tmp_path / "realparent"; realparent.mkdir()
    (home / "linkparent").symlink_to(realparent)   # an ancestor of the target is a symlink
    fb = _fake_bin(tmp_path)
    r = _run(INSTALL, ["--target", str(home / "linkparent" / "lhpc"), "--no-service"], home, fb)
    assert r.returncode != 0 and "symlink" in (r.stdout + r.stderr)


def _remainder(root: Path):
    """What a default uninstall leaves behind: config, marker, profiles and app data."""
    for d in ("config", "profiles", "state/graywolf", "state/meshcore", "state/meshcom", "state/meshcore-webui"):
        (root / d).mkdir(parents=True)
    (root / "config" / "local.toml").write_text("[operator]\ncallsign='X'\n")
    (root / ".lhpc-root").write_text('{"schema_version":1,"root":"%s"}' % root)
    (root / "state" / "graywolf" / "graywolf.db").write_text("APP-DATA")


@pytest.mark.slow
@pytest.mark.needs_git_checkout
def test_install_allows_uninstall_remainder(tmp_path):
    """A reinstall over what a default uninstall kept is permitted (freshness OK) and touches none of it."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"; _remainder(root)
    fb = _fake_bin(tmp_path, git_src=REPO)
    r = _run(INSTALL, ["--target", str(root)], home, fb, offline_pip=True)
    assert r.returncode == 0, r.stdout + r.stderr        # reused the remainder, installed fresh
    assert (root / "src" / "loraham-pi-control" / ".git").is_dir()
    assert (root / "state" / "graywolf" / "graywolf.db").read_text() == "APP-DATA"
    assert (root / "state" / "meshcom").is_dir() and (root / "state" / "meshcore-webui").is_dir()   # 0.13's top level


@pytest.mark.parametrize("leftover", ["state/locks", "state/registry", "state/loraham"])
def test_install_refuses_foreign_state_entry(tmp_path, leftover):
    """Controller state that survived (a crashed uninstall, a hand-made dir) is not a remainder."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"; _remainder(root)
    (root / leftover).mkdir(parents=True)
    fb = _fake_bin(tmp_path, git_src=REPO)
    r = _run(INSTALL, ["--target", str(root)], home, fb)
    assert r.returncode != 0 and "not a managed stack's app data" in (r.stdout + r.stderr)
    assert not (root / "src").exists()


def test_offline_pip_env_cuts_the_index():
    """A real install.sh run's pip gets the wheelhouse and no index; an inherited index or `PIP_NO_INDEX=0` goes."""
    env = _offline_pip_env({"LHPC_TEST_WHEELHOUSE": "/wh", "PIP_INDEX_URL": "x", "PIP_NO_INDEX": "0", "HOME": "/h"})
    pip = {k: v for k, v in env.items() if k.startswith("PIP_")}
    assert pip == {"PIP_NO_INDEX": "1", "PIP_FIND_LINKS": "/wh"}
    assert env["HOME"] == "/h"


@pytest.mark.parametrize("under_ci", [True, False])
def test_offline_pip_env_without_a_wheelhouse_fails_under_ci(monkeypatch, under_ci):
    """No wheelhouse: CI fails (a skipped install test would hide the gap), a local run skips with the command."""
    monkeypatch.setattr(ci_env, "under_ci", lambda: under_ci)
    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception), match="pip download") as outcome:
        _offline_pip_env({"HOME": "/h"})
    assert outcome.type is (pytest.fail.Exception if under_ci else pytest.skip.Exception)


@pytest.mark.parametrize("then", ["install", "purge"])
def test_old_remainder_with_doc_links_is_accepted(tmp_path, then):
    """A box an older default uninstall left with the dangling `docs` + `README.md` links bootstrap
    made: both scripts still take it as a remainder (install re-links them, purge removes the root)."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"; _remainder(root)
    (root / ".lhpc-root").write_text('{"schema_version": 1, "root": "%s"}\n' % root)   # as install.sh writes it
    (root / "docs").symlink_to("src/loraham-pi-control/docs")
    (root / "README.md").symlink_to("src/loraham-pi-control/README.md")
    fb = _fake_bin(tmp_path)
    if then == "install":
        _fake_toolchain(fb)
        r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
        assert r.returncode == 0 and "not an uninstall remainder" not in r.stdout + r.stderr, r.stdout + r.stderr
    else:
        r = _run(UNINSTALL, ["--target", str(root), "--purge", "--yes"], home, fb)
        assert r.returncode == 0, r.stdout + r.stderr
        assert not root.exists()


@pytest.mark.parametrize("then", ["install", "purge"])
def test_a_real_docs_entry_is_not_a_remainder(tmp_path, then):
    """Only the LINKS are a remainder: a real `docs/` dir is someone's data, so install and
    `--purge` both refuse it and leave the root as it was."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"; _remainder(root)
    (root / ".lhpc-root").write_text('{"schema_version": 1, "root": "%s"}\n' % root)   # as install.sh writes it
    (root / "docs").mkdir()
    fb = _fake_bin(tmp_path)
    if then == "install":
        r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
        assert r.returncode != 0 and "not an uninstall remainder (found docs)" in r.stdout + r.stderr, r.stdout + r.stderr
        assert not (root / "src").exists()
    else:
        r = _run(UNINSTALL, ["--target", str(root), "--purge", "--yes"], home, fb)
        assert r.returncode != 0 and "not an uninstall remainder" in r.stdout + r.stderr, r.stdout + r.stderr
        assert (root / "docs").is_dir() and (root / "config" / "local.toml").is_file()


def _fake_toolchain(fakebin: Path, *, clone_fails: bool = False, fail_render: str = "",
                    lhpc_log: Path | None = None, lhpc_fail: str = "") -> None:
    """Fakes for a fast install.sh run with no venv and no network: `git clone` fails or makes an
    empty dir, and `python3.13` hands out a stub venv whose python/pip/lhpc succeed — except
    `updater_units render <fail_render>`, which fails. Anything else goes to the real Python.
    `lhpc_log`: the stub `lhpc` appends `<its LHPC_RUNTIME_ROOT or unset> <args>` there per call.
    `lhpc_fail`: the stub `lhpc` exits 1 when its arguments are exactly this text."""
    lhpc_stub = ((f'echo "${{LHPC_RUNTIME_ROOT:-unset}} $*" >> "{lhpc_log}"\n' if lhpc_log else "")
                 + (f'[ "$*" = "{lhpc_fail}" ] && exit 1\n' if lhpc_fail else "") + "exit 0\n")
    (fakebin / "git").write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "clone" ]; then '
        + ('for a in "$@"; do d="$a"; done; [ ! -d "${d%/*}" ] || echo "clone fails with its folder there"; exit 1' if clone_fails else 'for a in "$@"; do d="$a"; done; mkdir -p "$d"; exit 0')
        + "; fi\nexit 0\n")
    venv_py = (
        "#!/usr/bin/env bash\n"
        'case "$*" in\n'
        f'  "-m lhpc.core.updater_units render {fail_render} "*) exit 1 ;;\n'
        '  "-m lhpc.core.updater_units render "*) echo "[Unit]" ;;\n'
        '  "-I -") cat >/dev/null ;;\n'
        "esac\nexit 0\n")
    (fakebin / "python3.13").write_text(
        "#!/usr/bin/env bash\n"
        'if [ "${1:-}" = "-m" ] && [ "${2:-}" = "venv" ]; then\n'
        '  d="${!#}"; mkdir -p "$d/bin"\n'                       # the venv dir is the last argument (after any flag)
        f"  cat > \"$d/bin/python\" <<'PY'\n{venv_py}PY\n"
        '  printf "#!/usr/bin/env bash\\nexit 0\\n" > "$d/bin/pip"\n'
        + ('  cp "$d/bin/pip" "$d/bin/lhpc"\n' if lhpc_log is None and not lhpc_fail else
           f"  cat > \"$d/bin/lhpc\" <<'LH'\n#!/usr/bin/env bash\n{lhpc_stub}LH\n")
        + '  chmod 755 "$d/bin/"*; exit 0\n'
        "fi\n"
        f'exec "{sys.executable}" "$@"\n')
    for f in ("git", "python3.13"):
        (fakebin / f).chmod(0o755)


def test_install_target_runs_the_webserver_setup_for_the_target(tmp_path):
    """`--target`: bootstrap AND the HTTPS setup (`webserver init`, `start-service`) run for that
    root — the PKI and local.toml land there, never in the default ~/loraham-pi-control."""
    home = tmp_path / "home"; home.mkdir()
    target = home / "other"
    log = tmp_path / "lhpc.log"
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, lhpc_log=log)
    (fb / "nginx").write_text("#!/usr/bin/env bash\nexit 0\n")
    (fb / "nginx").chmod(0o755)
    r = _run(INSTALL, ["--target", str(target)], home, fb)
    assert r.returncode == 0, r.stdout + r.stderr
    calls = log.read_text().splitlines()
    for cmd in ("bootstrap --yes", "webserver init", "webserver start-service"):
        assert f"{target} {cmd}" in calls, calls


@pytest.mark.parametrize("nginx", [True, False], ids=["nginx", "no-nginx"])
@pytest.mark.parametrize("console", ["answers", "late", "failed", "no-service"])
def test_install_says_the_console_runs_only_when_it_answered(tmp_path, short_tmp_path, console, nginx):
    """Every unit start and the HTTPS setup succeed here; only the console's own socket (a real one, asked by the real
    curl) says whether it came up. One that answers at the second try runs; one systemd calls failed is named with
    its way out, not as running. Where systemd takes no unit there is nothing to wait for: not running, not failed."""
    from http.server import BaseHTTPRequestHandler
    from socketserver import ThreadingUnixStreamServer
    from threading import Thread

    from lhpc.core.webserver import WAITRESS_SOCK
    home = short_tmp_path / "h"; home.mkdir()
    fb, asked = _fake_bin(tmp_path), tmp_path / "asked"
    _fake_toolchain(fb)
    late = f'[ -e "{asked}" ] || {{ touch "{asked}"; exit 7; }}\n' if console == "late" else ""
    fakes = {"curl": f'{late}exec /usr/bin/curl "$@"\n', "sleep": "exit 0\n",
             "systemctl": f'[ "$2" != is-failed ] || exit {0 if console == "failed" else 1}\nexit {int(console == "no-service")}\n'}
    if nginx:
        fakes["nginx"] = "exit 0\n"
    for name, body in fakes.items():
        (fb / name).write_text("#!/usr/bin/env bash\n" + body)
        (fb / name).chmod(0o755)

    class Healthz(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/healthz" else 404)
            self.end_headers()

        def log_message(self, *a):
            pass
    sock = short_tmp_path / "s"
    # The installer makes the runtime root itself: the fake `loginctl` it calls next to the unit start links the socket in.
    link = home.joinpath("loraham-pi-control", *WAITRESS_SOCK)
    with ThreadingUnixStreamServer(str(sock), Healthz) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            if console in ("answers", "late"):
                (fb / "loginctl").write_text(f'#!/usr/bin/env bash\nmkdir -p "{link.parent}" && ln -s "{sock}" "{link}"\n')
            r = _run(INSTALL, [], home, fb)
        finally:
            server.shutdown()
    assert r.returncode == 0, r.stdout + r.stderr
    end = r.stdout.partition("Install complete")[2]
    if console == "failed":
        assert "did NOT start" in end and "running" not in end.lower(), end
        # The restart is advised for its one case; the two commands come after it, for a console that is still not there.
        restart, _, still = end.partition("did NOT start")[2].partition("still does not start")
        assert "If system packages were installed" in restart and "restart this machine once" in restart, end
        assert [line.strip() for line in still.splitlines() if line.startswith("    ")][:2] == [
            "systemctl --user status lhpc-web", f"tail {home}/loraham-pi-control/logs/lhpc-web.log"], end
        assert nginx or HOST_NGINX or "sudo apt install -y nginx" in end.partition("TO FINISH SETUP")[2], end
    elif console == "no-service":
        assert "NOT running (no service enabled)" in end and "did NOT start" not in end, end
    else:
        runs = "The HTTPS console is RUNNING" if nginx or HOST_NGINX else "managed web service is running"
        assert runs in end and "did NOT start" not in end and "NOT running" not in end, end


def test_an_interrupted_wait_for_the_console_leaves_the_install(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb)
    (fb / "curl").write_text("#!/usr/bin/env bash\nkill -TERM $PPID\nexit 7\n")       # the installer, at its first look
    (fb / "curl").chmod(0o755)
    r = _run(INSTALL, [], home, fb)
    assert r.returncode == -signal.SIGTERM and "rolling back" not in r.stderr, r.stdout + r.stderr
    assert (_unit_dir(home) / "lhpc-web.service").read_text() and (home / "loraham-pi-control" / "venv").is_dir()


@pytest.mark.parametrize("leaf,no_path", [("other", False), ("", False), ("", True)],
                         ids=["target", "default", "default-no-path"])
def test_install_prints_commands_for_its_root(tmp_path, leaf, no_path):
    """The `lhpc` commands install.sh prints for later name a --target root, so they act on it in
    the operator's own shell; on the default root they stay plain `lhpc`, or the venv's `lhpc`
    with --no-path (no PATH link then)."""
    home = tmp_path / "home"; home.mkdir()
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, lhpc_fail="webserver start-service")   # the HTTPS start fails: FINISH block
    (fb / "nginx").write_text("#!/usr/bin/env bash\nexit 0\n")
    (fb / "nginx").chmod(0o755)
    args = (["--target", str(home / leaf)] if leaf else []) + (["--no-path"] if no_path else [])
    r = _run(INSTALL, args, home, fb)
    assert r.returncode == 0, r.stdout + r.stderr
    root = home / (leaf or "loraham-pi-control")
    lhpc = (f"LHPC_RUNTIME_ROOT={root} " if leaf else "") + (f"{root}/venv/lhpc/bin/lhpc" if no_path else "lhpc")
    _, finish, steps = r.stdout.partition("TO FINISH SETUP")
    lines = [line.split("#")[0].strip() for line in r.stdout.splitlines()]   # whole lines, comment cut
    assert f"{lhpc} status" in lines, r.stdout
    assert finish and f"{lhpc} webserver init && {lhpc} webserver start-service" in [
        line.split("#")[0].strip() for line in steps.splitlines()], r.stdout
    assert leaf or "LHPC_RUNTIME_ROOT=" not in r.stdout, r.stdout


@pytest.mark.parametrize("leaf", ["my lhpc", "a;b"], ids=["space", "semicolon"])
def test_install_refuses_unsafe_target(tmp_path, leaf):
    """A root outside [A-Za-z0-9._/-] is refused before anything is run or printed for later, which
    is what lets install.sh print its paths unquoted."""
    home = tmp_path / "home"; home.mkdir()
    target = home / leaf
    log = tmp_path / "lhpc.log"
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, lhpc_log=log)
    r = _run(INSTALL, ["--target", str(target), "--no-path"], home, fb)
    out = r.stdout + r.stderr
    assert r.returncode != 0 and "target path has unsafe characters" in out, out
    assert "lhpc status" not in r.stdout and "bin/lhpc" not in r.stdout, r.stdout
    assert not target.exists() and not log.exists()


@pytest.mark.parametrize("ls", ["works", "fails", "quotes"])
def test_install_rollback_keeps_an_uninstall_remainder(tmp_path, monkeypatch, ls):
    """A failure after the snapshot over a several-entry remainder: rollback removes only what
    this run created — config, profiles, the marker and the stacks' app data stay, also where `ls`
    fails or the user's QUOTING_STYLE makes it write names in quotes."""
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    _remainder(root)
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, clone_fails=True)
    if ls == "fails":
        (fb / "ls").write_text("#!/usr/bin/env bash\nexit 2\n")
        (fb / "ls").chmod(0o755)
    elif ls == "quotes":
        monkeypatch.setenv("QUOTING_STYLE", "shell-always")
    r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    assert r.returncode != 0 and "rollback done" in r.stderr, r.stdout + r.stderr
    assert "clone fails with its folder there" in r.stdout
    assert sorted(p.name for p in root.iterdir()) == [".lhpc-root", "config", "profiles", "state"]
    assert (root / "config" / "local.toml").is_file()
    assert (root / "state" / "graywolf" / "graywolf.db").read_text() == "APP-DATA"


@pytest.mark.parametrize("gone", ["terminal", "reader"])
def test_install_rollback_runs_when_its_messages_cannot_be_written(tmp_path, gone):
    """The SSH connection dropped: the terminal is gone and every message fails; or the output went to a pipe whose
    reader is gone (`install.sh 2>&1 | tee log`: Ctrl-C ends the tee too), where a message sends SIGPIPE. The rollback
    still removes what the run created, so the next install is not refused."""
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, clone_fails=True)
    if gone == "terminal":
        messages = open("/dev/full", "w")
    else:
        reader, writer = os.pipe()
        os.close(reader)
        messages = os.fdopen(writer, "w")
    with messages:
        r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb, stderr=messages)
    assert r.returncode != 0 and "clone fails with its folder there" in r.stdout, r.stdout
    assert not root.exists()


_READDIR_FAILS_ONCE = """
#define _GNU_SOURCE
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <sys/stat.h>
static int fails(DIR *d) {
    struct stat a, b;
    return !fstat(dirfd(d), &a) && !stat(getenv("FAIL_DIR"), &b) && a.st_ino == b.st_ino && a.st_dev == b.st_dev
        && open(getenv("FAIL_ONCE"), O_CREAT | O_EXCL, 0600) >= 0;
}
struct dirent *readdir(DIR *d) {
    if (fails(d)) { errno = EIO; return 0; }
    return ((struct dirent *(*)(DIR *))dlsym(RTLD_NEXT, "readdir"))(d);
}
struct dirent64 *readdir64(DIR *d) {
    if (fails(d)) { errno = EIO; return 0; }
    return ((struct dirent64 *(*)(DIR *))dlsym(RTLD_NEXT, "readdir64"))(d);
}
"""


@pytest.mark.parametrize("folder", ["", "state"])
def test_a_folder_whose_reading_fails_once_loses_nothing_to_a_failed_install(tmp_path, monkeypatch, folder):
    """A dying SD card: the first listing of the kept folder ends in EIO, the later ones work, and the clone fails. What
    the uninstall kept is still there; the next install takes it."""
    if shutil.which("cc") is None:
        assert not ci_env.under_ci(), "no C compiler"
        pytest.skip("no C compiler (cc): the failing readdir() is a preloaded library")
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    _remainder(root)
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, clone_fails=True)
    (tmp_path / "eio.c").write_text(_READDIR_FAILS_ONCE)
    subprocess.run(["cc", "-shared", "-fPIC", "-o", tmp_path / "eio.so", tmp_path / "eio.c", "-ldl"], check=True, timeout=60)
    with monkeypatch.context() as m:
        for name, value in (("LD_PRELOAD", tmp_path / "eio.so"), ("FAIL_DIR", root / folder), ("FAIL_ONCE", tmp_path / "failed")):
            m.setenv(name, str(value))
        r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    assert (tmp_path / "failed").exists() and r.returncode != 0, r.stdout + r.stderr
    assert (root / "config" / "local.toml").is_file()
    assert (root / "state" / "graywolf" / "graywolf.db").read_text() == "APP-DATA"
    assert "cannot be read" in r.stderr and "1/4" not in r.stdout, r.stdout + r.stderr
    _fake_toolchain(fb)
    r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    assert r.returncode == 0, r.stdout + r.stderr


@pytest.mark.needs_nonroot
@pytest.mark.parametrize("folder", ["", "state"])
def test_install_refuses_a_remainder_it_cannot_list(tmp_path, folder):
    """What is in the folder cannot be told, so nothing is changed there."""
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    _remainder(root)
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, clone_fails=True)
    (root / folder).chmod(0o300)
    try:
        r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    finally:
        (root / folder).chmod(0o700)
    assert r.returncode != 0 and "cannot be read" in r.stderr and "1/4" not in r.stdout, r.stdout + r.stderr
    assert sorted(p.name for p in root.iterdir()) == [".lhpc-root", "config", "profiles", "state"]
    assert (root / "state" / "graywolf" / "graywolf.db").read_text() == "APP-DATA"


def test_install_refuses_a_state_that_is_no_folder(tmp_path):
    """The list of the root decides that state/ is there and is checked, also when the look at it fails."""
    root = tmp_path / "home" / "loraham-pi-control"
    (root / "config").mkdir(parents=True)
    (root / "state").write_text("theirs")
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, clone_fails=True)
    r = _run(INSTALL, ["--target", str(root), "--no-service"], tmp_path / "home", fb)
    assert r.returncode != 0 and "state cannot be read" in r.stderr and "1/4" not in r.stdout, r.stdout + r.stderr
    assert (root / "state").read_text() == "theirs"


def test_install_rollback_stops_the_units_it_started(tmp_path):
    """An install interrupted after it started the console (here: SIGTERM from the fake `loginctl`, the command after
    the start): the rollback stops and disables every unit while its file is still there, then removes the file.
    Nothing keeps running from the removed folder. A second signal while it works (SIGHUP from the fake `systemctl`
    at its first `disable`; a dropped connection sends two) does not end the rollback. A link that leads nowhere
    goes too."""
    home = tmp_path / "home"
    home.mkdir()
    root, log = home / "loraham-pi-control", tmp_path / "systemctl.log"
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb)
    ud = home / ".config" / "systemd" / "user"
    (fb / "systemctl").write_text(
        f'#!/usr/bin/env bash\n[ ! -e "{ud}/${{4:-none}}" ] || there=" unit-file-there"\necho "$*${{there:-}}" >> "{log}"\n'
        f'[ "$2" != disable ] || [ -e "{log}.hup" ] || {{ touch "{log}.hup"; kill -HUP "$PPID"; }}\n')
    (fb / "loginctl").write_text(f'#!/usr/bin/env bash\nln -s nowhere "{root}/zz"\nkill -TERM "$PPID"\n')
    r = _run(INSTALL, ["--target", str(root), "--no-path"], home, fb)
    assert r.returncode != 0 and "rollback done" in r.stderr, r.stdout + r.stderr
    calls = log.read_text().splitlines()
    assert "--user enable --now lhpc-web.service unit-file-there" in calls, calls
    for unit in _updater_units.ALL_UNITS:
        assert f"--user disable --now {unit} unit-file-there" in calls, (unit, calls)
    assert list(ud.iterdir()) == [] and not root.exists()


def test_install_rollback_over_a_remainder_leaves_state_as_it_found_it(tmp_path):
    """An install over an uninstall remainder, interrupted after the console started (the fake `systemctl` makes the
    folders a started console makes under state/, the fake `loginctl` sends SIGTERM): the rollback removes them and
    keeps the app data, so the next install.sh run takes the folder as a remainder again."""
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    _remainder(root)
    kept = sorted(p.name for p in (root / "state").iterdir())
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb)
    (fb / "systemctl").write_text(
        f'#!/usr/bin/env bash\n[ "$2 $3" != "enable --now" ] || mkdir -p "{root}/state/run" "{root}/state/locks"\n')
    (fb / "loginctl").write_text('#!/usr/bin/env bash\nkill -TERM "$PPID"\n')
    for _run_no in (1, 2):                     # the second run is the user's next try: let on, not refused
        r = _run(INSTALL, ["--target", str(root), "--no-path"], home, fb)
        assert r.returncode != 0 and "rollback done" in r.stderr, r.stdout + r.stderr
        assert "refusing" not in r.stderr and "target safe" in r.stdout, r.stdout + r.stderr
        assert sorted(p.name for p in (root / "state").iterdir()) == kept
        assert (root / "state" / "graywolf" / "graywolf.db").read_text() == "APP-DATA"
        assert sorted(p.name for p in root.iterdir()) == [".lhpc-root", "config", "profiles", "state"]


@pytest.mark.parametrize("before", [("docs",), ("README.md",), ("docs", "README.md")], ids="+".join)
def test_a_failed_install_removes_the_doc_links_it_made_and_no_other(tmp_path, before):
    """An older uninstall left doc links. The run is interrupted when both links are there (the fake `systemctl` makes
    the missing one, as bootstrap does)."""
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    _remainder(root)
    for name in before:
        (root / name).symlink_to(f"src/loraham-pi-control/{name}")
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb)
    (fb / "systemctl").write_text('#!/usr/bin/env bash\n[ "$2 $3" != "enable --now" ] || for n in docs README.md; do '
                                  f'[ -L "{root}/$n" ] || ln -s "src/x/$n" "{root}/$n"; echo "$n" >> "{tmp_path}/linked"; done\n')
    (fb / "loginctl").write_text('#!/usr/bin/env bash\nkill -TERM "$PPID"\n')
    r = _run(INSTALL, ["--target", str(root), "--no-path"], home, fb)
    assert r.returncode != 0 and "rollback done" in r.stderr and (tmp_path / "linked").exists(), r.stdout + r.stderr
    assert {p.name for p in root.iterdir() if p.is_symlink()} == set(before)


def test_a_failed_install_leaves_a_root_alone_that_it_neither_checked_nor_made(tmp_path):
    """The root is not there when "Target safety" looks, and there a moment later, with settings and a program (the fake
    `mkdir` makes it first): the install stops, and its rollback removes none of it."""
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, clone_fails=True)
    kept = [root / "config" / "local.toml", root / "src" / "theirs"]
    (fb / "mkdir").write_text("#!/usr/bin/env bash\n" + "".join(f'install -D /dev/null "{k}"\n' for k in kept)
                              + f'exec "{shutil.which("mkdir")}" "$@"\n')
    (fb / "mkdir").chmod(0o755)
    r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    assert r.returncode != 0 and "target safe" in r.stdout, r.stdout + r.stderr
    assert [k for k in kept if not k.is_file()] == [], r.stdout + r.stderr


def test_a_failed_install_into_a_folder_that_was_there_leaves_a_remainder(tmp_path):
    """The user made the folder, empty. The run is interrupted after bootstrap (the fake `systemctl` makes what bootstrap
    and a started console make there, the fake `loginctl` sends SIGTERM): the program goes, the new settings stay, and
    both the next install and the uninstall take what is left."""
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    root.mkdir()
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb)
    made = " ".join(f'"{root}/{d}"' for d in ("bin", "build", "config", "logs", "profiles", "systemd", "state/run"))
    (fb / "systemctl").write_text(
        f'#!/usr/bin/env bash\n[ "$2 $3" != "enable --now" ] || {{ mkdir -p {made}; ln -s src/x/docs "{root}/docs"; }}\n')
    (fb / "loginctl").write_text('#!/usr/bin/env bash\nkill -TERM "$PPID"\n')
    for _run_no in (1, 2):                     # the second run is the user's next try: let on, not refused
        r = _run(INSTALL, ["--target", str(root), "--no-path"], home, fb)
        assert r.returncode != 0 and "rollback done" in r.stderr, r.stdout + r.stderr
        assert "target safe" in r.stdout, r.stdout + r.stderr
        assert sorted(p.name for p in root.iterdir()) == [".lhpc-root", "config", "profiles", "state"]
        assert list((root / "state").iterdir()) == []
    r = _run(UNINSTALL, ["--target", str(root), "--purge", "--yes"], home, fb)
    assert r.returncode == 0 and not root.exists(), r.stdout + r.stderr


def test_install_rollback_removes_units_written_before_a_render_failure(tmp_path):
    """A unit render failing part-way rolls back the units already written AND the empty file its
    redirect created — none is left to block the next install."""
    home = tmp_path / "home"
    home.mkdir()
    root = home / "loraham-pi-control"
    fb = _fake_bin(tmp_path)
    _fake_toolchain(fb, fail_render="lhpc-nginx.service")
    r = _run(INSTALL, ["--target", str(root), "--no-path"], home, fb)
    assert r.returncode != 0 and "rollback done" in r.stderr, r.stdout + r.stderr
    ud = home / ".config" / "systemd" / "user"
    assert ud.is_dir() and list(ud.iterdir()) == []
    assert not root.exists()


def test_app_data_list_is_identical_in_both_scripts_and_in_the_docs():
    """ONE allowlist, in THREE places: the app data a default uninstall keeps is exactly what
    install.sh accepts and exactly what operations.md lists as app data. These directories hold
    identities — MeshChat's LXMF identity is its `--storage-dir`, and losing it silently changes the
    node's address — so a directory that reaches only some of the three is a trap, not a typo. It
    stays hand-curated because it cannot be derived: `state/loraham` is created by a pre-step and is
    NOT app data (SPI locks), while four entries are created by the apps themselves and have no
    pre-step at all."""
    lines = {s: [ln for ln in (REPO / s).read_text().splitlines() if ln.startswith("APP_DATA=")]
             for s in ("install.sh", "uninstall.sh")}
    assert lines["install.sh"] == lines["uninstall.sh"] and len(lines["install.sh"]) == 1
    # so is the list of the program's own folders, which the uninstall and a failed install's rollback remove
    programs = [re.findall(r"for sub in (src [a-z ]*); do", (REPO / s).read_text()) for s in ("install.sh", "uninstall.sh")]
    assert programs[0] == programs[1] and len(programs[0]) == 1
    listed = set(lines["install.sh"][0].split('"')[1].split())
    assert "state/graywolf" in listed and "state/meshchat" in listed
    ops = (REPO / "docs" / "operations.md").read_text()
    pat = re.compile(r"state/[A-Za-z0-9_.-]+")
    # The window is anchored so that a missing anchor FAILS here instead of silently widening
    # it to the whole file: the bullet runs from its bold lead-in to the parenthesis that
    # names the list's owner.
    bullet = re.search(r"\*\*App data under `state/`\*\*(.*?)\(the `APP_DATA` list", ops, re.S)
    assert bullet, "operations.md: the app-data bullet's anchors moved"
    prose = set(pat.findall(bullet.group(1)))
    assert prose == listed, "operations.md's prose list drifted"


def test_install_refuses_foreign_local_bin_link(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    lb = home / ".local" / "bin"; lb.mkdir(parents=True)
    (lb / "lhpc").write_text("#!/bin/sh\necho other\n")   # a foreign REGULAR file, not our symlink
    fb = _fake_bin(tmp_path)
    r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    assert r.returncode != 0 and "already exists" in (r.stdout + r.stderr)
    assert (lb / "lhpc").read_text() == "#!/bin/sh\necho other\n"   # untouched


@pytest.mark.parametrize("dropin", [False, True])
@pytest.mark.parametrize("unit", _updater_units.ALL_UNITS)
def test_install_refuses_foreign_existing_unit(tmp_path, unit, dropin):
    """A fresh install refuses to overwrite an existing managed unit OR its drop-in directory.

    Parametrized over the product's OWN unit registry, so a newly added unit that the installer
    forgets to preflight fails here. The predecessor read `install.sh` and matched four variable
    names inside a `for _u in ...; do` line: it pinned the loop's shape and had already gone
    stale — the script iterated seven units, and the test still claimed four.
    """
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    ud = home / ".config" / "systemd" / "user"; ud.mkdir(parents=True)
    if dropin:
        (ud / f"{unit}.d").mkdir()
    else:
        (ud / unit).write_text("[Service]\nExecStart=/usr/bin/whatever\n")
    fb = _fake_bin(tmp_path)
    r = _run(INSTALL, ["--target", str(root)], home, fb)   # default = with-service
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert ("drop-in dir" if dropin else "already exists") in out and "--no-service" in out
    if not dropin:
        assert (ud / unit).read_text() == "[Service]\nExecStart=/usr/bin/whatever\n"


def test_install_refuses_symlinked_target(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    real = tmp_path / "real_root"; real.mkdir()
    link = home / "loraham-pi-control"
    link.symlink_to(real)
    fb = _fake_bin(tmp_path, git_src=REPO)
    r = _run(INSTALL, ["--target", str(link), "--no-service"], home, fb)
    assert r.returncode != 0 and "symlink" in (r.stdout + r.stderr)
    assert not (real / "src").exists()          # destination of the symlink untouched


def test_install_refuses_symlinked_src(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"; root.mkdir(parents=True)
    outside = tmp_path / "outside"; outside.mkdir()
    (root / "src").symlink_to(outside)
    fb = _fake_bin(tmp_path, git_src=REPO)
    r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
    assert r.returncode != 0 and "symlink" in (r.stdout + r.stderr)
    assert not (outside / "loraham-pi-control").exists()


@pytest.mark.slow
@pytest.mark.needs_git_checkout
def test_install_full_creates_usable_layout_and_identity_ok(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    fb = _fake_bin(tmp_path, git_src=REPO)      # clone + fake systemctl, all offline
    r = _run(INSTALL, ["--target", str(root)], home, fb, offline_pip=True)   # default: also installs the service
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout + r.stderr
    assert "identity: ok" in out and "Install complete" in out
    assert (root / "src" / "loraham-pi-control" / ".git").is_dir()
    assert (root / "venv" / "lhpc" / "bin" / "lhpc").exists()
    assert not (root / ".git").exists()          # runtime root is a plain container
    # owner-only (no group/other write) on the whole chain
    for p in (root, root / "src", root / "src" / "loraham-pi-control", root / "venv" / "lhpc"):
        assert (p.stat().st_mode & 0o022) == 0
    # The generated units are EXACTLY the canonical renders for THIS target (byte-exact — the
    # single source of truth the one-click proof relies on), and every one is installed.
    from lhpc.core import updater_units as U
    ud = home / ".config" / "systemd" / "user"
    r_, co_, venv_ = U.deployment_paths(str(root))
    for kind in U.ALL_UNITS:
        assert (ud / kind).read_text() == U.render(kind, r_, co_, venv_), kind
    assert not (ud / "lhpc-selfupdate-overwrite.service").exists()
    web = (ud / "lhpc-web.service").read_text()
    assert "InaccessiblePaths=%t/bus %t/systemd/private" in web        # bus escape closed
    assert "Wants=network-online.target lhpc-selfupdate.path" in web
    # Independent confirmation via the DEPLOYMENT venv — CLEAN env (no dev VIRTUAL_ENV /
    # PYTHONPATH) so `import lhpc` resolves to the deployed checkout, not the dev one.
    v = subprocess.run([str(root / "venv" / "lhpc" / "bin" / "python"), "-c",
                        "from lhpc.core.services import ControllerService;"
                        "from lhpc.core.probes import RealSystem;"
                        "print(ControllerService(system=RealSystem()).controller_identity_live()['status'])"],
                       env={"LHPC_RUNTIME_ROOT": str(root), "HOME": str(home), "PATH": "/usr/bin:/bin"},
                       cwd=str(home),   # NOT the dev checkout — `python -c` puts cwd on sys.path
                       capture_output=True, text=True)
    assert v.stdout.strip() == "ok", v.stdout + v.stderr


@pytest.mark.slow
@pytest.mark.needs_git_checkout
def test_template_and_generated_unit_have_equivalent_security_semantics(tmp_path):
    """The generated unit is the SAME canonical render as the shipped template — they differ
    only in %h vs the literal target (the single source of truth)."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    fb = _fake_bin(tmp_path, git_src=REPO)
    r = _run(INSTALL, ["--target", str(root)], home, fb, offline_pip=True)
    assert r.returncode == 0, r.stdout + r.stderr
    generated = (home / ".config" / "systemd" / "user" / "lhpc-web.service").read_text()
    template = (REPO / "deploy" / "lhpc-web.service").read_text()
    assert generated == template.replace("%h/loraham-pi-control", str(root))


def test_service_template_is_least_privilege_with_runtime_owned_caches():
    """The shipped template restores least privilege (no broad $HOME/ /var write) while routing
    build-tool caches into the runtime root so builds + QEMU still work."""
    t = (REPO / "deploy" / "lhpc-web.service").read_text()
    active = [ln.strip() for ln in t.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert "ProtectSystem=strict" in active and "ProtectHome=read-only" in active
    assert not any(ln.startswith("ProtectSystem=full") for ln in active)    # rule-10: absence over a namespace; no value is compared by its prefix
    for var in ("PLATFORMIO_CORE_DIR", "IDF_TOOLS_PATH", "XDG_CACHE_HOME", "PIP_CACHE_DIR"):
        assert f"Environment={var}=%h/loraham-pi-control/build/tool-cache/" in t, var
    # No ACTIVE directive points at an unrelated user-home cache (comments may name them).
    assert not any(p in ln for ln in active for p in ("/.platformio", "/.espressif", "/.cache"))
    assert not any(ln.startswith("MemoryDenyWriteExecute") for ln in active)    # rule-10: absence over a namespace; no value is compared by its prefix; QEMU W+X exception


# =============================================================================== uninstall.sh

def _says_what_stays(out: str) -> None:
    """The closing text says that the bootstrap's system changes stay, with a link to a docs heading that exists."""
    assert "bootstrap-deps.sh changed in the system stays" in " ".join(out.split())
    ((page, anchor),) = re.findall(r"https://github\.com/makrohard/loraham-pi-control/blob/main/(docs/[\w-]+\.md)#([\w-]+)",
                                   out)
    assert "## " + anchor.replace("-", " ").capitalize() in (REPO / page).read_text(encoding="utf-8").splitlines()


def test_uninstall_default_preserves_config_removes_rest(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    fb = _fake_bin(tmp_path)                      # systemctl fake logs calls
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    assert r.returncode == 0, r.stdout + r.stderr
    for gone in ("src", "venv", "state/locks", "logs", "build", "bin", "systemd", "docs", "README.md"):
        assert not (root / gone).exists() and not (root / gone).is_symlink(), f"{gone} should be removed"
    assert (root / "state" / "graywolf" / "graywolf.db").read_text() == "APP-DATA"   # app data kept
    assert (root / "profiles" / "known-working.toml").read_text() == "KEEP"
    assert (root / "config" / "local.toml").read_text().count("KEEP") == 1   # preserved
    assert (root / "config" / "secrets.toml").exists()
    assert (root / ".lhpc-root").exists()                                    # marker preserved
    assert not (root / ".lhpc-uninstalling").exists()                        # guard cleared
    _says_what_stays(r.stdout)
    ud = home / ".config" / "systemd" / "user"
    for u in ("lhpc-web.service", "lhpc-selfupdate.service", "lhpc-selfupdate.path"):
        assert not (ud / u).exists(), u                                      # all 3 canonical units gone
    assert not (home / ".local" / "bin" / "lhpc").exists()
    log = (tmp_path / "systemctl.log").read_text()
    # ordered teardown: the .path watcher is disabled BEFORE the console is stopped
    assert log.index("disable lhpc-selfupdate.path") < log.index("stop lhpc-web.service")


@pytest.mark.wallclock("the fake rm waits for the test to close the terminal: polled, 10 s at most")
@pytest.mark.parametrize("cut", ["signal", "terminal-gone", "reader-gone"])
def test_uninstall_finishes_once_it_deletes(tmp_path, cut):
    """Ctrl-C or a dropped connection while the files go: the uninstall still ends with a remainder that install.sh
    and a second uninstall take, never with a half-removed root no command finishes. The fake `rm` that removes
    src/ sends SIGTERM (`signal`), or waits until the test has closed the other end of the script's terminal, so
    that every later progress line fails (`terminal-gone`), or of the pipe it writes to (`reader-gone`: SIGPIPE)."""
    import pty
    import select
    from threading import Thread
    home = tmp_path / "home"; home.mkdir()
    root, at_rm, closed = home / "loraham-pi-control", tmp_path / "rm-runs", tmp_path / "terminal-closed"
    _deployment(root, unit_home=home)
    fb = _fake_bin(tmp_path)
    cut_cmd = 'kill -TERM "$PPID"' if cut == "signal" else (
        f'touch "{at_rm}"; for _ in $(seq 100); do [ ! -e "{closed}" ] || break; sleep 0.1; done')
    (fb / "rm").write_text(f'#!/usr/bin/env bash\ncase "$*" in *"/src") {cut_cmd} ;; esac\nexec /bin/rm "$@"\n')
    (fb / "rm").chmod(0o755)
    master, slave = os.pipe() if cut == "reader-gone" else pty.openpty()

    def hang_up():                                    # reads what the script prints until `rm` runs, then hangs up
        while not at_rm.exists():
            if select.select([master], [], [], 0.05)[0]:
                os.read(master, 4096)
        os.close(master)
        closed.touch()
    if cut != "signal":
        Thread(target=hang_up, daemon=True).start()
    with os.fdopen(slave, "w") as tty:
        r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb, stdout=tty if cut != "signal" else None)
    if cut == "signal":
        os.close(master)
        assert r.returncode == 0, r.stdout + r.stderr
    assert closed.exists() or cut == "signal"
    assert sorted(p.name for p in root.iterdir()) == [".lhpc-root", "config", "profiles", "state"], r.stderr
    assert [p.name for p in (root / "state").iterdir()] == ["graywolf"]


@pytest.mark.parametrize("hotspot, mine, asks, says", [
    ("yes", True, True, "no longer starts by itself"), ("refused", True, True, "still starts by itself"),
    ("silent", True, False, "may still start by itself"), ("no", True, False, ""), ("", True, False, ""),
    ("yes", False, False, ""), ("silent", False, False, "")],
    ids=["on", "on, not allowed", "no answer", "off", "none", "of another deployment", "of another deployment, no answer"])
def test_uninstall_leaves_no_access_point_that_starts_by_itself(tmp_path, hotspot, mine, asks, says):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home, unit_target=None if mine else home / "other")
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path, hotspot=hotspot))
    assert r.returncode == 0, r.stdout + r.stderr
    log = tmp_path / "nmcli.log"
    asked = [c for c in (log.read_text().splitlines() if log.exists() else []) if "modify" in c]
    assert asked == ["connection modify lhpc-hotspot connection.autoconnect no"] * asks
    assert says in r.stdout and ("lhpc-hotspot" in r.stdout) is bool(says)


@pytest.mark.parametrize("hotspot, mine, says", [
    ("yes", True, True), ("no", True, False), ("", True, False), ("silent", True, False), ("yes", False, False)],
    ids=["on", "off", "none", "no answer", "of another deployment"])
@pytest.mark.parametrize("yes", [False, True], ids=["asks", "--yes"])
def test_uninstall_says_first_that_the_access_point_stops_starting(tmp_path, hotspot, mine, says, yes):
    """A box reached only over its access point: said before the question, and again with the command that keeps it."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home, unit_target=None if mine else home / "other")
    r = _run(UNINSTALL, ["--target", str(root), *(["--yes"] if yes else [])], home, _fake_bin(tmp_path, hotspot=hotspot),
             no_terminal=not yes)
    plan, _, rest = r.stdout.partition("Managed systemd units")
    assert ("only way to this box" in plan) is says, r.stdout + r.stderr
    assert bool(rest) is yes and (r.returncode == 0) is yes          # without a yes nothing is touched
    assert ("then: nmcli connection modify lhpc-hotspot connection.autoconnect yes\n" in rest) is (yes and says)


def test_uninstall_default_keeps_a_real_docs_and_readme(tmp_path):
    """Only bootstrap's `docs` + `README.md` LINKS go with a default uninstall: a real file or dir
    under those names is the operator's and stays."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    for name in ("docs", "README.md"):
        (root / name).unlink()
    (root / "README.md").write_text("MINE")
    (root / "docs").mkdir()
    (root / "docs" / "notes.md").write_text("MINE")
    fb = _fake_bin(tmp_path)
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (root / "src").exists()                                       # the uninstall ran
    assert (root / "README.md").read_text() == "MINE"
    assert (root / "docs" / "notes.md").read_text() == "MINE"


def _state_roots() -> list:
    """Every `state_root` the packaged manifest declares (a stack's or a component's data dir)."""
    import tomllib
    found = []
    def walk(o):
        if isinstance(o, dict):
            found.extend([o["state_root"]] if o.get("state_root") else [])
            for v in o.values():
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(tomllib.loads((REPO / "lhpc" / "data" / "manifest.example.toml").read_text()))
    return sorted(set(found))


def test_uninstall_default_keeps_every_stacks_data_dir(tmp_path):
    """A default uninstall keeps every stack's data dir (each manifest `state_root`), the top-level ones a 0.13.x box
    wrote included (MeshCom's node image, the MeshCore Web UI's data), and an instance's per-radio dir."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    kept = [*_state_roots(), "state/r3"]
    assert {"state/meshcom", "state/meshcore-webui"} <= set(kept)
    for d in kept:
        (root / d).mkdir(parents=True, exist_ok=True)
        (root / d / "data").write_text("APP-DATA")
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert [d for d in kept if not (root / d / "data").is_file()] == []


def test_every_manifest_data_dir_is_in_app_data():
    """APP_DATA (install.sh = uninstall.sh) names exactly the manifest's `state_root`s: no stack's data is removed by a
    default uninstall or refused as a reinstall remainder, and nothing uninstall keeps is missing from `lhpc backup`."""
    line = next(ln for ln in (REPO / "uninstall.sh").read_text().splitlines() if ln.startswith("APP_DATA="))
    assert sorted(line.split('"')[1].split()) == _state_roots()


@pytest.mark.parametrize("then", ["install", "purge"])
def test_reinstall_and_purge_after_default_uninstall(tmp_path, then):
    """What a default uninstall leaves is a remainder both scripts take: a reinstall over it, and
    `--purge` removing the root (the doc links bootstrap made must not stay behind dangling)."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    fb = _fake_bin(tmp_path)
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    assert r.returncode == 0, r.stdout + r.stderr
    if then == "install":
        _fake_toolchain(fb)
        r = _run(INSTALL, ["--target", str(root), "--no-service"], home, fb)
        assert r.returncode == 0 and "not an uninstall remainder" not in r.stdout + r.stderr, r.stdout + r.stderr
        assert (root / "config" / "local.toml").read_text().count("KEEP") == 1
    else:
        r = _run(UNINSTALL, ["--target", str(root), "--purge", "--yes"], home, fb)
        assert r.returncode == 0, r.stdout + r.stderr
        assert not root.exists()


def test_uninstall_purge_removes_config_and_root(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    fb = _fake_bin(tmp_path)
    r = _run(UNINSTALL, ["--target", str(root), "--purge", "--yes"], home, fb)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not root.exists()
    assert "the runtime root is removed" in r.stdout          # no more than the purge removes
    _says_what_stays(r.stdout)


def test_uninstall_never_invokes_lhpc_lifecycle(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    fb = _fake_bin(tmp_path, trap_lhpc=True)     # an `lhpc` that flags if called
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not (tmp_path / "LHPC_WAS_CALLED").exists()   # no stack/lifecycle command run


def test_uninstall_leaves_other_targets_service_and_link(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    other = home / "other-deploy"; other.mkdir()
    # the installed unit + PATH link belong to ANOTHER runtime root
    _deployment(root, unit_home=home, unit_target=other, link_target=other)
    fb = _fake_bin(tmp_path)
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (home / ".config" / "systemd" / "user" / "lhpc-web.service").exists()  # untouched
    assert (home / ".local" / "bin" / "lhpc").is_symlink()                        # untouched
    log = tmp_path / "systemctl.log"
    assert not log.exists() or "stop" not in log.read_text()   # never stopped the other's service


def test_uninstall_stop_failure_aborts_and_retains(tmp_path):
    # a `systemctl --user stop` failure ABORTS the uninstall — controller code, state, units,
    # and the guard are ALL retained, nonzero exit — never a partial "removed anyway".
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    fb = _fake_bin(tmp_path, systemctl="stopfail")
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    out = r.stdout + r.stderr
    assert r.returncode != 0
    assert "could not stop" in out
    assert (root / "src").exists() and (root / "venv").exists()            # RETAINED
    assert (home / ".config" / "systemd" / "user" / "lhpc-web.service").exists()   # unit retained
    assert (root / ".lhpc-uninstalling").exists()                          # guard retained


@pytest.mark.parametrize("bad", ["symlink", "home", "not-lhpc"])
def test_uninstall_refuses_unsafe_target(tmp_path, bad):
    home = tmp_path / "home"; home.mkdir()
    fb = _fake_bin(tmp_path)
    if bad == "symlink":
        real = tmp_path / "real"; real.mkdir()
        (real / "config").mkdir(); (real / "config" / "local.toml").write_text("x")
        target = home / "link"; target.symlink_to(real)
        args = ["--target", str(target), "--purge", "--yes"]
        r = _run(UNINSTALL, args, home, fb)
        assert r.returncode != 0 and "symlink" in (r.stdout + r.stderr)
        assert (real / "config" / "local.toml").exists()     # destination untouched
    elif bad == "home":
        r = _run(UNINSTALL, ["--target", str(home), "--purge", "--yes"], home, fb)
        assert r.returncode != 0
        assert home.exists()
    else:  # a real dir that is not an LHPC root (and not a config-only remainder)
        d = home / "random"; d.mkdir(); (d / "keep.txt").write_text("keep")
        r = _run(UNINSTALL, ["--target", str(d), "--purge", "--yes"], home, fb)
        out = r.stdout + r.stderr
        assert r.returncode != 0 and ("does not prove" in out or "cannot be proven" in out)
        assert (d / "keep.txt").exists()


# =============================================================================== updater helpers

@pytest.mark.slow
@pytest.mark.needs_git_checkout
def test_install_generates_canonical_updater_units(tmp_path):
    """install.sh writes the escape-proof one-click set: a sandboxed, bus-blocked, declarative
    helper (no ExecStopPost/systemctl) + the request-watcher .path; no overwrite variant."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    fb = _fake_bin(tmp_path, git_src=REPO)
    r = _run(INSTALL, ["--target", str(root)], home, fb, offline_pip=True)
    assert r.returncode == 0, r.stdout + r.stderr
    ud = home / ".config" / "systemd" / "user"
    assert not (ud / "lhpc-selfupdate-overwrite.service").exists()
    helper = (ud / "lhpc-selfupdate.service").read_text()
    active = [ln.strip() for ln in helper.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert "Type=oneshot" in active
    assert f"ExecStart={root}/venv/lhpc/bin/lhpc self-update --run-service" in active   # parameter-free
    assert "RefuseManualStart=yes" in active and "MemoryDenyWriteExecute=true" in active
    assert "InaccessiblePaths=%t/bus %t/systemd/private" in active
    assert not any("systemctl" in ln for ln in active) and not any(ln.startswith("ExecStopPost") for ln in active)    # rule-10: absence over a namespace; no value is compared by its prefix
    path_unit = (ud / "lhpc-selfupdate.path").read_text()
    assert f"PathExists={root}/state/selfupdate.request" in path_unit
    assert "Unit=lhpc-selfupdate.service" in path_unit


@pytest.mark.slow
@pytest.mark.needs_git_checkout
def test_install_enables_boot_restore_without_starting_it(tmp_path):
    """install.sh renders + plain-`enable`s the boot-restore oneshot: armed for the NEXT boot,
    never started during install (only `enable --now` or `start` would run it)."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    fb = _fake_bin(tmp_path, git_src=REPO)
    r = _run(INSTALL, ["--target", str(root)], home, fb, offline_pip=True)
    assert r.returncode == 0, r.stdout + r.stderr
    unit = (home / ".config" / "systemd" / "user" / "lhpc-boot-restore.service").read_text()
    active = [ln.strip() for ln in unit.splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
    assert "Type=oneshot" in active and "RemainAfterExit=yes" in active
    assert "KillMode=process" in active
    assert f"ExecStart={root}/venv/lhpc/bin/lhpc autostart --run-service" in active
    log = [ln.split() for ln in (tmp_path / "systemctl.log").read_text().splitlines()]
    boot = [ln for ln in log if ln and ln[-1] == "lhpc-boot-restore.service"]
    assert ["--user", "enable", "lhpc-boot-restore.service"] in boot
    assert not any("--now" in ln or ln[1] in ("start", "restart") for ln in boot)


@pytest.mark.slow
@pytest.mark.needs_git_checkout
def test_install_boot_enable_failure_is_unmistakable(tmp_path):
    """Only the boot-restore enable fails (working session otherwise): install must NOT report a
    clean success — restore would silently never run. The INCOMPLETE result names the fix."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    fb = _fake_bin(tmp_path, git_src=REPO, systemctl="bootenablefail")
    r = _run(INSTALL, ["--target", str(root)], home, fb, offline_pip=True)
    assert r.returncode == 0, r.stdout + r.stderr          # installer stays fail-soft overall
    out = r.stdout + r.stderr
    assert "INCOMPLETE" in out and "NOT armed" in out
    assert "systemctl --user enable lhpc-boot-restore.service" in out
    # the web unit was still enabled (the failure is scoped to the boot unit)
    log = (tmp_path / "systemctl.log").read_text()
    assert "--user enable --now lhpc-web.service" in log


def test_uninstall_removes_canonical_units_leaves_foreign(tmp_path):
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    ud = home / ".config" / "systemd" / "user"
    for u in _updater_units.ALL_UNITS:                       # the whole canonical set for this root
        (ud / u).write_text(_updater_units.render(u, *_updater_units.deployment_paths(str(root))))
    # a helper belonging to ANOTHER runtime root must survive untouched
    (ud / "lhpc-selfupdate-other.service").write_text(
        "[Service]\nEnvironment=LHPC_RUNTIME_ROOT=/elsewhere\n"
        "ExecStart=/elsewhere/venv/lhpc/bin/lhpc self-update --run-service\n")
    fb = _fake_bin(tmp_path)
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not [u for u in _updater_units.ALL_UNITS if (ud / u).exists()]
    assert (ud / "lhpc-selfupdate-other.service").exists()    # foreign left alone
    # teardown order: the boot-restore STARTER is stopped/disabled before any other unit, so a
    # crash mid-teardown cannot leave a reboot re-launching half-removed stacks
    log = [ln.split() for ln in (tmp_path / "systemctl.log").read_text().splitlines()]
    muts = [ln for ln in log if len(ln) > 1 and ln[1] in ("stop", "disable")]
    assert muts and muts[0][-1] == "lhpc-boot-restore.service", muts[:4]


def test_uninstall_rejects_copied_marker_from_other_root(tmp_path):
    """A .lhpc-root whose stored root names a DIFFERENT dir does not prove identity (copied
    marker) — with no structural triple either, uninstall refuses."""
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"; (root / "config").mkdir(parents=True)
    (root / "config" / "local.toml").write_text("x")
    (root / ".lhpc-root").write_text('{"schema_version":1,"root":"/somewhere/else"}')
    fb = _fake_bin(tmp_path)
    r = _run(UNINSTALL, ["--target", str(root), "--purge", "--yes"], home, fb)
    assert r.returncode != 0 and "does not prove it is an LHPC controller root" in (r.stdout + r.stderr)
    assert root.exists()


@pytest.mark.parametrize("leaf", ["loraham-pi-control", "other"], ids=["default", "target"])
def test_uninstall_customized_same_root_unit_aborts(tmp_path, leaf):
    """a customized (non-byte-exact) unit that references THIS root ABORTS the uninstall —
    we never delete a root a unit still points at. It is left in place and nothing is removed.
    The repair command it names acts on this root."""
    home = tmp_path / "home"; home.mkdir()
    root = home / leaf
    _deployment(root, unit_home=home)
    ud = home / ".config" / "systemd" / "user"
    (ud / "lhpc-selfupdate.service").write_text(
        (ud / "lhpc-selfupdate.service").read_text() + "\n# operator tweak\n")   # now non-canonical
    fb = _fake_bin(tmp_path)
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    out = r.stdout + r.stderr
    assert r.returncode != 0                                  # aborts
    assert (ud / "lhpc-selfupdate.service").exists()          # customized unit left in place
    assert "customized" in out.lower() or "refusing" in out.lower()
    assert (root / "src").exists() and (root / "venv").exists()   # nothing removed
    pre = "" if leaf == "loraham-pi-control" else f"LHPC_RUNTIME_ROOT={root.resolve()} "
    assert f"Run `{pre}lhpc self-update --repair-integration`" in out, out
    assert pre or "LHPC_RUNTIME_ROOT=" not in out, out


def test_web_units_set_killmode_process():
    """KillMode=process is set in BOTH the shipped template and the generated canonical web unit, so a
    web restart or self-update kills only the console — never the controller-managed stacks and detached
    jobs it lifecycle-tracks. Controller uninstall is the one path that stops+verifies them."""
    from lhpc.core import updater_units
    canonical = updater_units.deployment_paths("/home/pi/loraham-pi-control")
    assert "KillMode=process" in (repo_paths.REPO / "deploy/lhpc-web.service").read_text()
    assert "KillMode=process" in updater_units.render(updater_units.WEB_UNIT, *canonical)
    # same property for boot restore: restored stacks live in ITS cgroup — a later stop/restart/
    # timeout of the oneshot must never take them down with it
    assert "KillMode=process" in (repo_paths.REPO / "deploy/lhpc-boot-restore.service").read_text()
    assert "KillMode=process" in updater_units.render(updater_units.BOOT_RESTORE_UNIT, *canonical)


def test_uninstall_daemon_reload_failure_restores_units_and_retains(tmp_path):
    # a daemon-reload failure RESTORES the staged unit files (systemd still has them) and
    # retains ALL controller code/state + the guard — never a half-torn-down deployment.
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    ud = home / ".config" / "systemd" / "user"
    fb = _fake_bin(tmp_path, systemctl="reloadfail")
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    assert r.returncode != 0
    for k in ("lhpc-web.service", "lhpc-selfupdate.service", "lhpc-selfupdate.path"):
        assert (ud / k).exists()                                 # RESTORED (systemd still sees it)
        assert not (ud / (k + ".uninstall-staged")).exists()     # no staging leftover
    assert (root / "src").exists() and (root / "venv").exists()  # code retained
    assert (root / ".lhpc-uninstalling").exists()                # guard retained -> retry can reclaim


def test_uninstall_retry_after_reload_failure_succeeds(tmp_path):
    # after an interrupted uninstall (reload failed, guard retained), a RETRY with a working
    # systemctl reclaims the stale guard, re-stages, reloads, and only THEN removes controller files.
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    ud = home / ".config" / "systemd" / "user"
    r1 = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path, systemctl="reloadfail"))
    assert r1.returncode != 0 and (root / ".lhpc-uninstalling").exists()
    r2 = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path, systemctl="ok"))
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert not (root / "src").exists() and not (root / "venv").exists()   # NOW removed
    for k in ("lhpc-web.service", "lhpc-selfupdate.service", "lhpc-selfupdate.path"):
        assert not (ud / k).exists()


def test_uninstall_concurrent_guard_refused(tmp_path):
    # a pre-existing guard owned by a LIVE process (this test process) is NOT overwritten and
    # blocks a second uninstall.
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    guard = root / ".lhpc-uninstalling"
    import os
    from lhpc.core.service_base import _proc_start_time
    guard.write_text(f'{{"pid": {os.getpid()}, "nonce": "OTHER", "start_time": {_proc_start_time(os.getpid())}}}')
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path))
    assert r.returncode != 0 and "guard" in (r.stdout + r.stderr).lower()
    assert guard.read_text().count("OTHER") == 1                 # NOT overwritten
    assert (root / "src").exists()                               # nothing removed


# --------------------------------------------------------------------- item 3: retry-safe unit rollback

def _unit_dir(home: Path) -> Path:
    return home / ".config" / "systemd" / "user"


def test_uninstall_reload_failure_with_broken_restore_leaves_staged_and_retains(tmp_path):
    # when daemon-reload fails AND the restore itself cannot complete, the run must NOT report
    # success or delete anything — it retains ALL code/state + the guard and leaves the staged unit
    # files behind so a retry can recover them (the reload requirement is never bypassed).
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    ud = _unit_dir(home)
    fb = _fake_bin(tmp_path, systemctl="reloadfail", break_restore=True)
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, fb)
    assert r.returncode != 0
    assert (root / "src").exists() and (root / "venv").exists()   # code retained
    assert (root / ".lhpc-uninstalling").exists()                 # guard retained
    staged = [k for k in ("lhpc-web.service", "lhpc-selfupdate.service", "lhpc-selfupdate.path")
              if (ud / (k + ".uninstall-staged")).exists()]
    assert staged, "a restore that could not complete must leave the staged unit(s) behind"
    assert "recover from the staged unit files" in (r.stdout + r.stderr)


def test_uninstall_retry_recovers_leftover_staged_units_then_completes(tmp_path):
    # a retry after an interrupted uninstall that left ONLY `*.uninstall-staged` files (canonical
    # absent) must restore + successfully daemon-reload them BEFORE it may delete code/state. Run 1 breaks
    # both the reload and the restore (leftover staged, no canonical); run 2 (working) recovers + finishes.
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    ud = _unit_dir(home)
    r1 = _run(UNINSTALL, ["--target", str(root), "--yes"], home,
              _fake_bin(tmp_path, systemctl="reloadfail", break_restore=True))
    assert r1.returncode != 0
    assert any((ud / (k + ".uninstall-staged")).exists()
               for k in ("lhpc-web.service", "lhpc-selfupdate.service", "lhpc-selfupdate.path"))
    assert (root / "src").exists()                                # not deleted while staged/unreloaded
    r2 = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path, systemctl="ok"))
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert not (root / "src").exists() and not (root / "venv").exists()   # NOW removed
    for k in ("lhpc-web.service", "lhpc-selfupdate.service", "lhpc-selfupdate.path"):
        assert not (ud / k).exists() and not (ud / (k + ".uninstall-staged")).exists()


def test_uninstall_removes_a_newer_releases_unit_set(tmp_path):
    # units of the other release (`compatible`) are this deployment's: removed, not "CUSTOMIZED"
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home, compatible=True)
    ud = _unit_dir(home)
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path, systemctl="ok"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "CUSTOMIZED" not in r.stdout + r.stderr
    assert not (ud / "lhpc-web.service").exists() and not (root / "src").exists()


def test_uninstall_retry_recovers_a_newer_releases_staged_units(tmp_path):
    # the staged-recovery path reads the same verdict: a leftover `*.uninstall-staged` unit of the
    # other release is restored and the retry completes
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home, compatible=True)
    ud = _unit_dir(home)
    r1 = _run(UNINSTALL, ["--target", str(root), "--yes"], home,
              _fake_bin(tmp_path, systemctl="reloadfail", break_restore=True))
    assert r1.returncode != 0
    assert (ud / "lhpc-web.service.uninstall-staged").exists()
    r2 = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path, systemctl="ok"))
    assert r2.returncode == 0, r2.stdout + r2.stderr
    assert not (ud / "lhpc-web.service").exists() and not (root / "src").exists()


def test_uninstall_fails_closed_when_canonical_and_staged_both_exist(tmp_path):
    # a live canonical unit AND a `*.uninstall-staged` counterpart is ambiguous — refuse to
    # overwrite either and remove nothing.
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    ud = _unit_dir(home)
    canon = ud / "lhpc-web.service"
    (ud / "lhpc-web.service.uninstall-staged").write_text(canon.read_text())   # both present
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path))
    assert r.returncode != 0 and "BOTH" in (r.stdout + r.stderr)
    assert canon.exists() and (ud / "lhpc-web.service.uninstall-staged").exists()   # neither overwritten
    assert (root / "src").exists()                                # nothing removed


def test_uninstall_fails_closed_on_malformed_leftover_staged(tmp_path):
    # a leftover `*.uninstall-staged` whose content is NOT byte-exact canonical (customized or
    # corrupt), with no live canonical counterpart, must not be restored or deleted — fail closed.
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    ud = _unit_dir(home)
    (ud / "lhpc-web.service").unlink()                            # canonical absent (as after staging)
    (ud / "lhpc-web.service.uninstall-staged").write_text("[Service]\nExecStart=/bin/false\n")   # garbage
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path))
    assert r.returncode != 0 and "is not an unmodified" in (r.stdout + r.stderr)
    assert (ud / "lhpc-web.service.uninstall-staged").read_text() == "[Service]\nExecStart=/bin/false\n"
    assert not (ud / "lhpc-web.service").exists()                 # not resurrected
    assert (root / "src").exists()                                # nothing removed


def test_uninstall_reload_failure_restore_handles_spaces_in_path(tmp_path):
    # staged-path handling is space-safe (the staged paths live in a quoted Bash array). A
    # reload failure under a home with a space still restores every unit and leaves no staging leftover.
    home = tmp_path / "ho me"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    ud = _unit_dir(home)
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home,
             _fake_bin(tmp_path, systemctl="reloadfail"))
    assert r.returncode != 0
    for k in ("lhpc-web.service", "lhpc-selfupdate.service", "lhpc-selfupdate.path"):
        assert (ud / k).exists()                                  # restored despite the space in the path
        assert not (ud / (k + ".uninstall-staged")).exists()
    assert (root / "src").exists()


def test_uninstall_keeps_a_listed_instances_app_data(tmp_path):
    # 7d part 3: an instance's app data lives under state/<rid>/ (meshcore@r3's companion.db); a default uninstall
    # keeps it like the bare state/meshcore. A state/ entry that is no radio id still goes.
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"
    _deployment(root, unit_home=home)
    (root / "state" / "r3" / "meshcore").mkdir(parents=True)
    (root / "state" / "r3" / "meshcore" / "companion.db").write_text("INSTANCE")
    (root / "state" / "r100").mkdir()                                      # not a radio id (r1 … r99)
    r = _run(UNINSTALL, ["--target", str(root), "--yes"], home, _fake_bin(tmp_path))
    assert r.returncode == 0, r.stdout + r.stderr
    assert (root / "state" / "r3" / "meshcore" / "companion.db").read_text() == "INSTANCE"
    assert not (root / "state" / "r100").exists()


@pytest.mark.parametrize("leftover,kept", [("state/r3/meshcore", True), ("state/r100", False)])
def test_install_takes_an_instances_app_data_as_remainder(tmp_path, leftover, kept):
    # The run ends at the clone (a fake git with no source fails it): after the remainder decision, before the venv
    # and pip step that would reach an index (D6).
    home = tmp_path / "home"; home.mkdir()
    root = home / "loraham-pi-control"; _remainder(root)
    (root / leftover).mkdir(parents=True)
    r = _run(INSTALL, ["--target", str(root)], home, _fake_bin(tmp_path, git_src=tmp_path / "no-source"))
    out = r.stdout + r.stderr
    assert ("not a managed stack's app data" not in out, "==> 1/4" in out, "==> 2/4" in out) == (kept, kept, False), out
