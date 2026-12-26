"""Isolated fake-command tests for the generated, hardened bootstrap-deps.sh.

All privileged/mutating commands (sudo, apt-get, usermod, systemctl, curl, gpg, install, tee) are
faked on PATH; boot-config writes go to a temp CONFIG_TXT. No real system state is touched. Proves the
operator-identity, SPI-mode, idempotency, fail-closed, and dependency-order guarantees.
"""

import getpass
import os
import pathlib
import stat
import subprocess

import pytest

import repo_paths

_REPO = repo_paths.REPO
_BOOTSTRAP = _REPO / "bootstrap-deps.sh"
_USER = getpass.getuser()



# The measured systemctl of box H (BOOTSTRAP-RETRY-measure-H): a filtered `list-unit-files UNIT` answers rc 0 with a
# line when the unit is present and rc 1 with nothing when it is absent; `show --property=UnitFileState
# --property=ActiveState --value` prints ActiveState then UnitFileState (an absent unit: "inactive" and an empty
# line); `disable --now` leaves the unit disabled and stopped (recorded under $FAKE_SYSTEMCTL_STATE). A plan file
# ($FAKE_SYSTEMCTL_SCRIPT) scripts single calls per verb (list, show, disable, enable, restart), or per verb and unit
# (`show@gpsd.service ...`, taken first), first line first: timeout, deny,
# hang, empty (rc 0, no output), absent (rc 1, no output), plumb (rc 125, which `timeout` passes on: the helper's
# plumbing), ok (the call as without a plan), took (the disable takes effect, then times out), half (disabled but
# still active, then a timeout), or value:<UnitFileState>:<ActiveState> for a show. Each consumed line is logged to <plan>.log.
_FAKE_SYSTEMCTL_STATE = r"""st="${FAKE_SYSTEMCTL_STATE:-}"
last=""; verb=1; for a in "$@"; do [ "$verb" = 1 ] && { verb=0; continue; }; case "$a" in --*) ;; *) last="$a" ;; esac; done
u="${last%.service}.service"
plan_take() {
  [ -n "${FAKE_SYSTEMCTL_SCRIPT:-}" ] || return 1
  k="$1@$u"; l=$(grep -m1 -n "^$k " "$FAKE_SYSTEMCTL_SCRIPT") || { k="$1"; l=$(grep -m1 -n "^$1 " "$FAKE_SYSTEMCTL_SCRIPT"); } || return 1
  sed -i "${l%%:*}d" "$FAKE_SYSTEMCTL_SCRIPT"; a="${l#*:}"; a="${a#* }"
  echo "$k $a" >> "$FAKE_SYSTEMCTL_SCRIPT.log"; printf '%s' "$a"
}
act() {
  case "$1" in
    timeout) echo "Failed to $2: Connection timed out" >&2; exit 1 ;;
    deny) echo "Failed to $2: Access denied" >&2; exit 1 ;;
    hang) sleep 30; exit 0 ;;    # wallclock: the fake's hang scenario, killed by the caller's timeout
    tick) c=$(cut -d' ' -f1 "$SVC_UPTIME"); echo "$((${c%%.*} + 5)).00 0.00" > "$SVC_UPTIME"; return 0 ;;
    empty) exit 0 ;;
    absent) exit 1 ;;
    plumb) exit 125 ;;
  esac
}
known() { case " $units " in *" $u "*|*" ${u%.service} "*) return 0 ;; esac; return 1; }
is_dis() {
  [ -n "$st" ] && [ -e "$st/disabled/$u" ] && return 0
  case " ${FAKE_SYSTEMCTL_DISABLED:-} " in *" $u "*|*" ${u%.service} "*) return 0 ;; esac; return 1
}
is_stop() {
  [ -n "$st" ] && [ -e "$st/stopped/$u" ] && return 0
  case " ${FAKE_SYSTEMCTL_DISABLED:-} " in *" $u "*|*" ${u%.service} "*) return 0 ;; esac; return 1
}
mark() { mkdir -p "$st/$1"; : > "$st/$1/$u"; }
if [ "$1" = "show" ] && [ -n "$last" ]; then
  if a=$(plan_take show); then
    case "$a" in value:*) v="${a#value:}"; printf '%s\n%s\n' "${v#*:}" "${v%%:*}"; exit 0 ;; esac
    act "$a" "get properties"
  fi
  known || { printf 'inactive\n\n'; exit 0; }
  if is_stop; then echo inactive; else echo active; fi
  if is_dis; then echo disabled; else echo enabled; fi
  exit 0
fi
if [ "$1" = "list-unit-files" ] && [ -n "$last" ]; then
  if a=$(plan_take list); then act "$a" "list unit files"; fi
  known && { echo "$u enabled enabled"; exit 0; }
  exit 1
fi
if [ "$1" = "enable" ] || [ "$1" = "restart" ]; then
  if a=$(plan_take "$1"); then act "$a" "$1 unit"; fi
fi
if [ "$1" = "stop" ] && [ -n "$st" ]; then
  mkdir -p "$st"; echo "stop $u" >> "$st/calls"
  a=$(plan_take stop) || a=""
  [ -z "$a" ] || act "$a" "stop unit"
  known || { echo "Failed to stop unit: Unit $u not loaded." >&2; exit 1; }
  mark stopped; exit 0
fi
if [ "$1" = "disable" ] && [ -n "$st" ]; then
  mkdir -p "$st"; echo "disable $u" >> "$st/calls"; echo "$u" >> "$st/reloads"   # a unit-file change: one reload
  a=$(plan_take disable) || a=""
  case "$a" in
    took) mark disabled; mark stopped; act timeout "disable unit" ;;
    half) mark disabled; act timeout "disable unit" ;;
    ?*) act "$a" "disable unit" ;;
  esac
  case " ${FAKE_SYSTEMCTL_FAIL:-} " in *" $last "*|*" ${last%.service} "*) echo "Failed to disable unit: $last" >&2; exit 1 ;; esac
  known || { echo "Failed to disable unit: Unit file $u does not exist." >&2; exit 1; }
  mark disabled; mark stopped; exit 0
fi
"""

def _fakebin(tmp_path, *, no_sudo=False):
    b = tmp_path / "fb"; b.mkdir(exist_ok=True)
    apt = tmp_path / "apt.log"; um = tmp_path / "usermod.log"

    def w(name, body):
        p = b / name; p.write_text("#!/usr/bin/env bash\n" + body); p.chmod(0o755)

    # POISON sudo: the script must NEVER invoke a sudo binary — it requires root and carries no
    # sudo prefix at any command position (manifest commands lose theirs when emitted). Any
    # call site that escaped the function would hit this poison and fail the test loudly. This is a
    # stronger guarantee than removing sudo from PATH (/usr/bin, with the real sudo, stays on it).
    # no_sudo=True removes it entirely for the explicit sudo-less-environment test.
    if no_sudo:
        (b / "sudo").unlink(missing_ok=True)
    else:
        w("sudo", 'echo "POISON: a sudo BINARY was invoked — the script must never need one" >&2; exit 97\n')
    # Root-required script: the fake `id` reports uid 0 by default, so every test runs the documented
    # `sudo bash` scenario. FAKE_UID overrides it for the non-root refusal test. Other invocations
    # (`id -u <user>` operator validation, `id -nG`, ...) pass through to the real binary.
    w("id", 'if [ "$#" -eq 1 ] && [ "$1" = "-u" ]; then echo "${FAKE_UID:-0}"; exit 0; fi\n'
            'if [ "$#" -eq 1 ] && [ "$1" = "-un" ]; then\n'
            '  if [ "${FAKE_UID:-0}" = "0" ]; then echo root; exit 0; else exec /usr/bin/id -un; fi\n'
            'fi\n'
            'exec /usr/bin/id "$@"\n')
    w("apt-get", f'echo "apt-get $*" >> "{apt}"; exit 0\n')
    w("apt", f'echo "apt $*" >> "{apt}"; exit 0\n')
    w("usermod", f'echo "usermod $*" >> "{um}"; exit 0\n')
    # Faithful systemctl. `list-unit-files` honours the positional unit filter (the pipeline-free
    # form) and, in the UNFILTERED form, emits the units EARLY then `exec seq`s a huge tail so an
    # early downstream `grep -q` match SIGPIPEs the fake to 141 — reproducing the pipefail inversion
    # that a one-line fake hid. Enabling, disabling or restarting a unit not listed FAILS (exit 1) like
    # a clean image, so a restart of a service that was never installed cannot pass unnoticed.
    w("systemctl", 'units="${FAKE_SYSTEMCTL_UNITS:-}"\n[ -n "${FAKE_SYSTEMCTL_BROKEN:-}" ] && { echo "Failed to connect to bus: No such file or directory" >&2; exit 1; }\n' + _FAKE_SYSTEMCTL_STATE + 'if [ "$1" = "list-unit-files" ] && [ -n "${FAKE_SYSTEMCTL_PLAN:-}" ] && [ "$#" -eq 2 ]; then\n  step=$(head -n 1 "$FAKE_SYSTEMCTL_PLAN"); sed -i 1d "$FAKE_SYSTEMCTL_PLAN"; echo "list-unit-files ${step:-ok}" >> "$FAKE_SYSTEMCTL_PLAN.log"\n  case "$step" in\n    timeout) echo "Failed to list unit files: Connection timed out" >&2; exit 1 ;;\n    deny) echo "Failed to list unit files: Access denied" >&2; exit 1 ;;\n    hang) sleep 30 ;;\n  esac\nfi\nif [ "$1" = "list-unit-files" ]; then\n  shift\n  pattern=""\n  for a in "$@"; do case "$a" in --*) ;; *) pattern="$a" ;; esac; done\n  if [ -n "$pattern" ]; then\n    for u in $units; do [ "$u" = "$pattern" ] && echo "$u enabled enabled"; done\n    exit 0\n  fi\n  echo "aaa-first-decoy.service enabled enabled"\n  for u in $units; do echo "$u enabled enabled"; done\n  exec seq 1 200000\nfi\nif [ "$1" = "is-enabled" ] || [ "$1" = "is-active" ]; then\n  last=""; for a in "$@"; do case "$a" in --*) ;; *) last="$a" ;; esac; done\n  case " ${FAKE_SYSTEMCTL_DISABLED:-} " in *" $last "*|*" ${last%.service} "*) exit 1 ;; esac\n  case " $units " in *" $last "*|*" $last.service "*) exit 0 ;; esac\n  exit 1\nfi\nif [ "$1" = "disable" ] || [ "$1" = "enable" ] || [ "$1" = "restart" ]; then\n  last=""; for a in "$@"; do last="$a"; done\n  case " ${FAKE_SYSTEMCTL_FAIL:-} " in\n    *" $last "*) echo "Failed to disable unit: $last" >&2; exit 1 ;;\n  esac\n  case " $units " in\n    *" $last.service "*|*" $last "*) exit 0 ;;\n  esac\n  echo "Failed to $1 unit: Unit file $last.service does not exist." >&2\n  exit 1\nfi\nexit 0\n')    # wallclock: the fake's hang scenario
    w("curl", "exit 0\n")
    w("gpg", "cat >/dev/null 2>&1 || true; exit 0\n")
    # install: keyring dirs stay a no-op; the polkit RULE writes (targets under
    # /etc/polkit-1) are captured PER RULE — args to power.log / network.log / clock.log, the heredoc
    # bodies to POWER_RULE_OUT / NETWORK_RULE_OUT / CLOCK_RULE_OUT — so tests can assert each real runtime
    # write (mode, path, $OP-resolved content) independently.
    pw = tmp_path / "power.log"
    nw = tmp_path / "network.log"
    cu = tmp_path / "clock-unit.log"      # the clock save unit's temp write, its rename and the clock rule, in order
    w("install", 'if printf "%s" "$*" | grep -q "lhpc-clock-save.service.new"; then\n'
                 f'  echo "install $*" >> "{cu}"\n'
                 '  if [ -n "${FAKE_CLOCK_UNIT_FAIL:-}" ]; then head -c 20 > "$CLOCK_UNIT_OUT.new"; exit 1; fi\n'
                 '  cat > "$CLOCK_UNIT_OUT.new"\n'
                 'elif printf "%s" "$*" | grep -q "49-lhpc-power"; then\n'
                 f'  echo "install $*" >> "{pw}"\n'
                 '  cat > "${POWER_RULE_OUT:-/dev/null}"\n'
                 'elif printf "%s" "$*" | grep -q "49-lhpc-network"; then\n'
                 f'  echo "install $*" >> "{nw}"\n'
                 '  cat > "${NETWORK_RULE_OUT:-/dev/null}"\n'
                 'elif printf "%s" "$*" | grep -q "49-lhpc-clock"; then\n'
                 f'  echo "install $*" >> "{tmp_path / "clock.log"}"\n'
                 f'  echo "rule $*" >> "{cu}"\n'
                 '  cat > "${CLOCK_RULE_OUT:-/dev/null}"\n'
                 # A real install ONLY when the DESTINATION (the last argument) is inside this test's
                 # tmp tree -- a source under tmp_path with a system destination stays a no-op.
                 # Everything else stays a no-op, because the script also installs to real system
                 # paths (/boot/firmware, /etc/NetworkManager) that a test must never touch. The
                 # bare `exit 0` this replaces silently discarded the file AND any heredoc feeding
                 # it, so a newly added `install` step looked like it worked and wrote nothing —
                 # which is exactly how the time-source drop-in first "passed".
                 'else\n'
                 '  last=""; for a in "$@"; do last="$a"; done\n'
                 f'  case "$last" in "{tmp_path}"/*) exec /usr/bin/install "$@" ;; esac\n'
                 "fi\nexit 0\n")
    w("wget", "exit 0\n")
    # swap provisioning: fake the mutating tools and log every call. fallocate/dd also create the
    # target file (last / of= arg) so a re-run's "already present" file check behaves realistically.
    sw = tmp_path / "swap.log"
    w("fallocate", f'f=""; for a in "$@"; do f="$a"; done; : > "$f"; echo "fallocate $*" >> "{sw}"\n')
    w("dd", f'o=""; for a in "$@"; do case "$a" in of=*) o="${{a#of=}}";; esac; done; '
            f'[ -n "$o" ] && : > "$o"; echo "dd $*" >> "{sw}"\n')
    # mkswap FORMATS (writes a swap header) and swapon only succeeds on a formatted file, appending
    # it to the fake /proc/swaps — so "is it active?" is answered by the same evidence the real
    # kernel gives. This makes the interrupted-run state (allocated, never formatted) behave for
    # real: the first swapon fails exactly as it does in the field.
    w("mkswap", f'f=""; for a in "$@"; do f="$a"; done; printf "SWAPSPACE2" > "$f"; '
                f'echo "mkswap $*" >> "{sw}"; exit 0\n')
    w("swapon", f'echo "swapon $*" >> "{sw}"\n'
                'f=""; for a in "$@"; do f="$a"; done\n'
                '[ -n "${FAKE_SWAPON_FAIL:-}" ] && { echo "swapon: $f: swapon failed" >&2; exit 1; }\n'
                # Real swapon on an ABSENT file prints THIS (distinct from a present-but-unformatted
                # file, which gives "read swap header failed"). The generator must not leak it as a
                # failure when an fstab entry merely points at a deleted swapfile.
                '[ ! -e "$f" ] && { echo "swapon: cannot open $f: No such file or directory" >&2; exit 1; }\n'
                'if grep -qs SWAPSPACE2 "$f" 2>/dev/null; then\n'
                '  printf "%s\\tfile\\t786428\\t0\\t10\\n" "$f" >> "$SWAPS"; exit 0\n'
                'fi\n'
                'echo "swapon: $f: read swap header failed" >&2; exit 1\n')
    # swapoff: the script now calls it only when /proc/swaps PROVES the file is active, and its
    # failure aborts the attempt instead of being swallowed — so it must exist on the fake PATH
    # (it did not before, which is precisely what the old `2>/dev/null || true` was hiding).
    w("swapoff", f'echo "swapoff $*" >> "{sw}"\n'
                 'f=""; for a in "$@"; do f="$a"; done\n'
                 '[ -n "${FAKE_SWAPOFF_FAIL:-}" ] && exit 1\n'
                 'awk -v f="$f" \'$1 != f\' "$SWAPS" > "$SWAPS.tmp" && mv "$SWAPS.tmp" "$SWAPS"\n')
    # df: report a controllable free-space figure (default ~100 GiB) so the free-space guard is
    # host-independent; the insufficient-space test lowers FAKE_DF_FREE_KB. Mirrors `df -Pk` columns.
    w("df", 'echo "Filesystem 1024-blocks Used Available Capacity Mounted"\n'
            'echo "fake 200000000 1000000 ${FAKE_DF_FREE_KB:-104857600} 1% /"\n')
    # tee: /etc/* writes are sandboxed to nothing; CONFIG_TXT / FSTAB (temp files) are written for real.
    w("tee", 'last=""; for a in "$@"; do case "$a" in -*) ;; *) last="$a";; esac; done\n'
             'case "$last" in /etc/*) cat >/dev/null ;; *) exec /usr/bin/tee "$@" ;; esac\n')
    # Wi-Fi: the section derives presence, device pick AND default-route classification from ONE
    # `nmcli -t -f DEVICE,TYPE device` call plus `ip -o route show default`. The fakes make BOTH fully
    # deterministic on any host: FAKE_NM_DEVS is the whole device table ("dev:type" lines), and
    # FAKE_DEFROUTE_DEV names the default-route device (unset -> NO default route). FAKE_NM_ACTIVE is the
    # active-connection table ("name:dev" lines, unset -> none, so `connection modify` is skipped) and
    # FAKE_NM_FAIL the nmcli verb that fails (modify, reapply); other `ip` calls pass
    # through to the real binary. iw is a no-op unless FAKE_IW_FAIL (drives the live-apply failure
    # path). The section's file write is redirected by WIFI_PSAVE_CONF (set in _run) to a temp path;
    # the persistent write goes through a same-dir temp (sudo mktemp) that the fake tee writes for real
    # (the temp is NOT under /etc, so tee does not sandbox it).
    w("nmcli", 'if [ "$1" = "-t" ] && [ "$2" = "-f" ] && [ "$3" = "DEVICE,TYPE" ] && [ "$4" = "device" ]; then\n'
               '  [ -n "${FAKE_NM_DEVS:-}" ] && printf "%s\\n" "$FAKE_NM_DEVS"\n'
               '  exit 0\n'
               'fi\n'
               'if [ "$3 $4 $5" = "NAME,DEVICE connection show" ]; then\n'
               '  [ -n "${FAKE_NM_ACTIVE:-}" ] && printf "%s\\n" "$FAKE_NM_ACTIVE"\n'
               '  exit 0\n'
               'fi\n'
               '[ "$2" != "${FAKE_NM_FAIL:-}" ] || exit 1\n'
               'exit 0\n')
    w("ip", 'if [ "$1" = "-o" ] && [ "$2" = "route" ] && [ "$3" = "show" ] && [ "$4" = "default" ]; then\n'
            '  [ -n "${FAKE_DEFROUTE_DEV:-}" ] && echo "default via 192.168.1.1 dev $FAKE_DEFROUTE_DEV proto dhcp metric 100"\n'
            '  exit 0\n'
            'fi\n'
            'for p in /usr/sbin/ip /sbin/ip /usr/bin/ip /bin/ip; do [ -x "$p" ] && exec "$p" "$@"; done\n'
            'exit 1\n')
    w("iw", '[ -n "${FAKE_IW_FAIL:-}" ] && exit 1\nexit 0\n')
    # The time source installs fake-hwclock; its tool must then exist (the setup checks it).
    w("fake-hwclock", 'exit 0\n')
    # The USB setup (W226): udevadm logs its argv; FAKE_UDEVADM_FAIL makes it fail. The rule file goes under
    # LHPC_USB_ROOT (set in _run), never the real /etc.
    w("udevadm", f'echo "udevadm $*" >> "{tmp_path / "udevadm.log"}"\n[ -n "${{FAKE_UDEVADM_FAIL:-}}" ] && exit 1\nexit 0\n')
    # With the LHPC_USB_ROOT seam unset (the real call) the block writes /etc/udev/rules.d: mktemp and mv catch
    # exactly that directory into tmp_path/etc-udev and log it; every other call is the real tool.
    eu = tmp_path / "etc-udev"; eu.mkdir(exist_ok=True)
    w("mktemp", f'case "${{1:-}}" in /etc/udev/rules.d/*) t="{eu}/${{1##*/}}"; t="${{t%XXXXXX}}tmp"; : > "$t"; '
                f'echo "mktemp $*" >> "{tmp_path / "etc-udev.log"}"; echo "$t"; exit 0 ;; esac\nexec /usr/bin/mktemp "$@"\n')
    # The clock save unit's rename: the scratch temp replaces CLOCK_UNIT_OUT, which gets bytes only this way.
    w("mv", 'last=""; for a in "$@"; do last="$a"; done\n'
            f'case "$last" in /etc/systemd/system/lhpc-clock-save.service) echo "mv $*" >> "{cu}"; '
            'exec /usr/bin/mv -f "$CLOCK_UNIT_OUT.new" "$CLOCK_UNIT_OUT" ;; esac\n'
            f'case "$last" in /etc/udev/rules.d/*) echo "mv $*" >> "{tmp_path / "etc-udev.log"}"; '
            f'src=""; for a in "$@"; do case "$a" in -*) ;; *) [ "$a" = "$last" ] || src="$a";; esac; done; '
            f'exec /usr/bin/mv -f "$src" "{eu}/${{last##*/}}" ;; esac\nexec /usr/bin/mv "$@"\n')
    return b, apt, um


_SUDO_BASH = object()   # sentinel: the default `sudo bash bootstrap-deps.sh` scenario (SUDO_USER set)


def _run(tmp_path, args, *, sudo_user=_SUDO_BASH, nonroot=False, no_sudo=False, config_seed=None,
         meminfo=None, swaps=None, swapfile=None, fstab=None, free_kb=None,
         swapon_fail=False, swapoff_fail=False, systemctl_units="", systemctl_fail="",
         systemctl_broken=False, systemctl_disabled="", wifi_iw_fail=False,
         wifi_iw_absent=False, fake_hwclock_absent=False, nm_devs=None, defroute_dev=None,
         chrony_conf=None, gpsd_default=None, lhpc_gps_source=None, runtime_root_env=True,
         operator_home=None, systemd_running=True, udev_running=True, usb_seams=True, extra_env=None, no_systemctl=False,
         platform_machine="aarch64", platform_os_release='ID=debian\nVERSION_ID="13"\n', rtc=False, host_groups=None):
    fb, apt, um = _fakebin(tmp_path, no_sudo=no_sudo)
    if operator_home is not None:
        # The operator's home from `getent passwd` — a tmp dir, never a real user's home.
        g = fb / "getent"
        g.write_text('#!/usr/bin/env bash\nif [ "$1" = passwd ] && [ -n "${2:-}" ]; then\n'
                     f'\techo "$2:x:1000:1000::{operator_home}:/bin/bash"; exit 0\nfi\n'
                     'exec /usr/bin/getent "$@"\n')
        g.chmod(0o755)
    if host_groups is not None:
        # The host's group database: `getent group <name>` answers from host_groups only (the real host's
        # groups never count); every other getent call goes on as before.
        g = fb / "getent"
        rest = g.read_text().split("\n", 1)[1] if g.exists() else 'exec /usr/bin/getent "$@"\n'
        g.write_text('#!/usr/bin/env bash\nif [ "$1" = group ]; then\n'
                     f'\tcase " {" ".join(host_groups)} " in *" $2 "*) echo "$2:x:999:"; exit 0 ;; esac; exit 2\nfi\n' + rest)
        g.chmod(0o755)
    if wifi_iw_absent:
        (fb / "iw").unlink()                           # box without iw: `command -v iw` fails
    if fake_hwclock_absent:
        (fb / "fake-hwclock").unlink()                 # the package did not land
    config = tmp_path / "config.txt"
    if config_seed is not None:
        config.write_text(config_seed)
    # Sandbox the swap section fully: default to HIGH-RAM meminfo + an EMPTY (header-only) /proc/swaps
    # so it is a deterministic no-op unless a test opts into low-RAM / disk-swap fixtures. Real
    # /proc/{meminfo,swaps} and /etc/fstab are NEVER read/written.
    if meminfo is None:
        meminfo = tmp_path / "meminfo.default"; meminfo.write_text("MemTotal:       8000000 kB\n")
    if swaps is None:
        swaps = tmp_path / "swaps.default"; swaps.write_text("Filename\tType\tSize\tUsed\tPriority\n")
    path = f"{fb}:/usr/bin:/bin"
    if no_systemctl:                                   # L56: a box without systemctl — the host's own is not on PATH either
        (fb / "systemctl").unlink()
        shadow = tmp_path / "host-bin-without-systemctl"
        shadow.mkdir()
        for d in (pathlib.Path("/usr/bin"), pathlib.Path("/bin")):
            for e in d.iterdir():
                if e.name != "systemctl" and not os.path.lexists(shadow / e.name):
                    (shadow / e.name).symlink_to(e)
        path = f"{fb}:{shadow}"
    # The platform: a Pi unless a test names another (the host's own `uname -m` and /etc/os-release never count).
    os_release = tmp_path / "os-release"
    os_release.write_text(platform_os_release)
    if rtc:
        (tmp_path / "rtc0").touch()                    # the machine's hardware clock (never the host's /dev/rtc0)
    env = {**os.environ, "PATH": path, "CONFIG_TXT": str(config),
           "UNAME_M": platform_machine, "OS_RELEASE": str(os_release), "RTC_DEV": str(tmp_path / "rtc0"),
           "MEMINFO": str(meminfo), "SWAPS": str(swaps),
           "LHPC_SWAPFILE": str(swapfile or (tmp_path / "swap.lhpc")),
           "FSTAB": str(fstab or (tmp_path / "fstab")),
           "WIFI_PSAVE_CONF": str(tmp_path / "wifi-nopowersave.conf"),   # redirect the Wi-Fi write to a temp
           "CLOCK_RULE_OUT": str(tmp_path / "clock-rule.out"),
           "CLOCK_UNIT_OUT": str(tmp_path / "clock-unit.out"),
           "POWER_RULE_OUT": str(tmp_path / "power-rule.out"),   # capture the polkit-rule heredoc bodies
           "NETWORK_RULE_OUT": str(tmp_path / "network-rule.out")}

    # Time source: redirect EVERY write into tmp_path. The harness fakes root (`id -u` -> 0), so
    # without these seams the step would go at the developer's real /etc/chrony and /etc/default.
    ts = tmp_path / "ts"; (ts / "sources.d").mkdir(parents=True, exist_ok=True)
    conf = ts / "chrony.conf"
    conf.write_text(chrony_conf if chrony_conf is not None else _STOCK_CHRONY_CONF)
    gpsd = ts / "gpsd"
    gpsd.write_text(gpsd_default if gpsd_default is not None else _STOCK_GPSD_DEFAULT)
    env["CHRONY_DROPIN"] = str(ts / "10-lhpc-gps.conf")
    env["CHRONY_CONF"] = str(conf)
    env["CHRONY_SOURCES_DIR"] = str(ts / "sources.d")
    env["GPSD_DEFAULT"] = str(gpsd)
    env["FAKE_HWCLOCK_DEFAULT"] = str(ts / "fake-hwclock")
    env["CLOCK_EPOCH"] = str(ts / "clock-epoch")
    env["LHPC_TMPDIR"] = str(ts)
    # "Is systemd running" is a directory test; point it at a tmp dir (running) or a missing
    # path (a container/image build) so no test depends on the host's own systemd.
    rundir = ts / "systemd-run"
    if systemd_running:
        rundir.mkdir(exist_ok=True)
    env["SYSTEMD_RUNDIR"] = str(rundir)
    udevctl = ts / "udev-control"                      # udevd's control socket: present = a udevd runs
    if systemd_running and udev_running:
        udevctl.touch()
    env["UDEV_CONTROL"] = str(udevctl)
    usbroot = tmp_path / "usbroot"; (usbroot / "etc" / "udev" / "rules.d").mkdir(parents=True, exist_ok=True)
    env["LHPC_USB_ROOT"] = str(usbroot)                # the USB setup's rule file lands here, never in /etc
    if not usb_seams:                                  # the real call: neither seam is in the environment
        env.pop("LHPC_USB_ROOT"); env.pop("SYSTEMD_RUNDIR"); env.pop("UDEV_CONTROL")
    # The NMEA pre-flight reads <runtime root>/config/local.toml. Always point it at a tmp root:
    # the default would resolve through the REAL operator's home and read their real config.
    rt = tmp_path / "runtime"; (rt / "config").mkdir(parents=True, exist_ok=True)
    if runtime_root_env:
        env["LHPC_RUNTIME_ROOT"] = str(rt)
    else:
        # The REAL documented shape has no LHPC_RUNTIME_ROOT. Setting it unconditionally is why
        # the unprivileged-dry-run defect escaped every test here: TS_ROOT was never empty.
        # Safe to omit only together with sudo_user=None, which leaves the operator unresolvable
        # so nothing can reach a real user's home.
        env.pop("LHPC_RUNTIME_ROOT", None)
    if lhpc_gps_source is not None:
        (rt / "config" / "local.toml").write_text(
            f'[stacks]\nfoo = true\n\n[gps]\nsource = "{lhpc_gps_source}"\n')
    if free_kb is not None:
        env["FAKE_DF_FREE_KB"] = str(free_kb)
    if swapon_fail:
        env["FAKE_SWAPON_FAIL"] = "1"
    if swapoff_fail:
        env["FAKE_SWAPOFF_FAIL"] = "1"
    if wifi_iw_fail:
        env["FAKE_IW_FAIL"] = "1"                      # force the live `iw` apply to fail (-> "after reboot")
    if nm_devs is not None:
        env["FAKE_NM_DEVS"] = nm_devs                  # nmcli device table, "dev:type" lines (Wi-Fi seam)
    if defroute_dev is not None:
        env["FAKE_DEFROUTE_DEV"] = defroute_dev        # default-route device; omit -> NO default route
    # The time source installs chrony and gpsd, so their units EXIST by the time it enables them
    # — the fake must model that or every default run looks like a failed activation. Tests that
    # care about a unit being absent (nginx, meshtasticd) name those units, not these.
    env["FAKE_SYSTEMCTL_UNITS"] = (systemctl_units + " gpsd chrony").strip()
    env["FAKE_SYSTEMCTL_FAIL"] = systemctl_fail        # units whose disable/enable must FAIL
    if systemctl_broken:
        env["FAKE_SYSTEMCTL_BROKEN"] = "1"             # systemd unqueryable — inspection fails
    env["FAKE_SYSTEMCTL_DISABLED"] = systemctl_disabled  # units that are already disabled+inactive
    env["FAKE_SYSTEMCTL_STATE"] = str(tmp_path / "systemd-state")   # what a disable left (per unit)
    env.pop("SUDO_USER", None)
    if sudo_user is _SUDO_BASH:
        env["SUDO_USER"] = _USER            # the documented `sudo bash` invocation (default scenario)
    elif sudo_user is not None:
        env["SUDO_USER"] = sudo_user        # explicit None = a TRUE root login (no SUDO_USER at all)
    if nonroot:
        env["FAKE_UID"] = "1000"            # fake id reports a non-root uid -> the exit-10 refusal
    env.update(extra_env or {})
    r = subprocess.run(["bash", str(_BOOTSTRAP), *args], env=env, capture_output=True, text=True, timeout=90)
    r.ts = ts            # noqa: B010 - the time-source tmp tree, for the tests below
    r.runtime_root = rt  # noqa: B010
    return r, config, (apt.read_text() if apt.exists() else ""), (um.read_text() if um.exists() else "")


# A stock Debian Trixie chrony.conf, trimmed to what the editor must reason about, plus the
# awkward shapes the audit asked for. Byte-for-byte survival of everything except the added
# word is the actual contract, so these fixtures are compared whole, not line by line.
_STOCK_CHRONY_CONF = (
    "confdir /etc/chrony/conf.d\n"
    "pool 2.debian.pool.ntp.org iburst\n"
    "sourcedir /run/chrony-dhcp\n"
    "sourcedir /etc/chrony/sources.d\n"
    "keyfile /etc/chrony/chrony.keys\n"
    "driftfile /var/lib/chrony/chrony.drift\n"
    "makestep 1 3\n"
    "rtcsync\n"
)
_STOCK_GPSD_DEFAULT = (
    'START_DAEMON="true"\n'
    'USBAUTO="true"\n'
    'DEVICES="/dev/ttyACM0"\n'
    'GPSD_OPTIONS=""\n'
)


# --- operator identity ----------------------------------------------------------------------------

def test_non_root_invocation_refused_before_any_mutation(tmp_path):
    # The script REQUIRES root (`sudo bash bootstrap-deps.sh`): a plain-user invocation refuses with
    # the documented exit 10 and the exact remedy, BEFORE any apt/config/group mutation.
    r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "soft-cs"], nonroot=True)
    assert r.returncode == 10, (r.returncode, r.stderr)
    assert "must run as root" in r.stderr and "sudo bash bootstrap-deps.sh" in r.stderr
    assert apt == "" and um == ""                              # nothing touched


def test_dry_run_stays_unprivileged(tmp_path):
    # DELIBERATE exception to the root gate: --dry-run is the read-only zero-trust pre-flight, meant
    # to be vetted BEFORE the script is ever granted root — it must fully work as a plain user.
    r, _cfg, apt, um = _run(tmp_path, ["--dry-run"], nonroot=True)
    assert r.returncode == 0, (r.returncode, r.stderr, r.stdout)
    assert "dry run OK" in r.stdout
    assert "must run as root" not in r.stderr
    assert um == ""                                            # simulation only, no grants


def test_sudo_bash_grants_groups_to_sudo_user_not_root(tmp_path):
    # `sudo bash` (the default harness scenario) -> invoker is root but SUDO_USER names the operator;
    # grants go to the operator, and the run works WITHOUT any usable sudo binary on PATH (the poison
    # sudo would fail the run if the script ever PATH-invoked one).
    r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "soft-cs"])
    assert r.returncode == 0, r.stderr
    assert f"usermod -aG spi,gpio {_USER}" in um
    assert "usermod -aG spi,gpio root" not in um
    assert "apt-get install" in apt                            # mutation happened (validation passed)
    assert "POISON" not in r.stdout + r.stderr                 # no sudo binary was ever invoked


def test_root_without_sudo_binary_full_run_succeeds(tmp_path):
    # The explicit no-sudo environment (unattended runs; this exact gap blocked Phase C/D): no sudo
    # binary in the fake PATH dir at all — the in-script no-op function must cover every privileged
    # call site, so the full run succeeds where sudo is absent/unconfigured.
    r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "soft-cs"], no_sudo=True)
    assert not (tmp_path / "fb" / "sudo").exists()
    assert r.returncode == 0, r.stderr
    assert "apt-get install" in apt                            # full mutation path ran as root
    assert f"usermod -aG spi,gpio {_USER}" in um


def test_root_without_operator_fails_before_any_mutation(tmp_path):
    # TRUE root login: no SUDO_USER, no --operator-user -> refuse BEFORE apt/usermod (unchanged).
    r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "soft-cs"], sudo_user=None)
    assert r.returncode != 0 and "non-root operator" in r.stderr
    assert apt == "" and um == ""                              # no mutation attempted


def test_explicit_operator_user_is_used(tmp_path):
    r, _cfg, _apt, um = _run(tmp_path, ["--spi-mode", "soft-cs", "--operator-user", _USER],
                             sudo_user=None)
    assert r.returncode == 0, r.stderr
    assert f"usermod -aG spi,gpio {_USER}" in um


def test_root_operator_user_is_rejected(tmp_path):
    r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "soft-cs", "--operator-user", "root"])
    assert r.returncode != 0 and ("uid-0" in r.stderr or "non-root" in r.stderr)
    assert apt == "" and um == ""


# --- SPI mode -------------------------------------------------------------------------------------

def test_soft_cs_writes_overlay(tmp_path):
    r, cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs", "--operator-user", _USER])
    assert r.returncode == 0, r.stderr
    txt = cfg.read_text()
    assert "dtparam=spi=on" in txt and "dtoverlay=spi0-0cs" in txt


def test_hardware_cs_enables_spi_without_overlay(tmp_path):
    r, cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "hardware-cs", "--operator-user", _USER])
    assert r.returncode == 0, r.stderr
    txt = cfg.read_text()
    assert "dtparam=spi=on" in txt and "dtoverlay=spi0-0cs" not in txt   # CE0/CE1 preserved


def test_skip_makes_no_boot_config_change(tmp_path):
    r, cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip", "--operator-user", _USER])
    assert r.returncode == 0, r.stderr
    assert not cfg.exists() or ("spi" not in cfg.read_text().lower())


def test_soft_cs_is_idempotent(tmp_path):
    _run(tmp_path, ["--spi-mode", "soft-cs", "--operator-user", _USER])
    r, cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs", "--operator-user", _USER],
                             config_seed=(tmp_path / "config.txt").read_text())
    assert r.returncode == 0
    txt = cfg.read_text()
    assert txt.count("dtparam=spi=on") == 1 and txt.count("dtoverlay=spi0-0cs") == 1


def test_spi_line_never_glues_onto_an_unterminated_last_line(tmp_path):
    # A config.txt whose last line has no newline: appending must not turn the operator's last
    # directive (here the USB-gadget overlay a headless box may need to stay reachable) into
    # `dtoverlay=dwc2dtparam=spi=on` — both would be lost.
    r, cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "hardware-cs", "--operator-user", _USER],
                             config_seed="dtoverlay=dwc2")
    assert r.returncode == 0, r.stderr
    assert cfg.read_text() == "dtoverlay=dwc2\ndtparam=spi=on\n"


def test_conflicting_soft_cs_fails_closed(tmp_path):
    # SPI already enabled WITHOUT the soft-CS overlay (hardware-CS layout) -> refuse to add it.
    # the conflict is caught in the UP-FRONT pre-flight, so NOTHING is mutated (the old code
    # aborted only at the config.txt step, after apt + the nginx disable had already run).
    r, cfg, apt, um = _run(tmp_path, ["--spi-mode", "soft-cs", "--operator-user", _USER],
                           config_seed="dtparam=spi=on\n")
    assert r.returncode == 3 and "conflicting" in r.stderr.lower()
    assert apt == "" and um == ""                                # no apt, no group grant
    assert cfg.read_text() == "dtparam=spi=on\n"                 # config.txt untouched
    # actionable: names concrete remedies, not just "resolve by hand"
    assert "dtoverlay=spi0-0cs" in r.stderr and "--spi-mode skip" in r.stderr


def test_conflicting_hardware_cs_fails_closed(tmp_path):
    r, cfg, apt, um = _run(tmp_path, ["--spi-mode", "hardware-cs", "--operator-user", _USER],
                           config_seed="dtoverlay=spi0-0cs\n")
    assert r.returncode == 3 and "incompatible" in r.stderr.lower()
    assert apt == "" and um == ""                                # nothing mutated
    assert cfg.read_text() == "dtoverlay=spi0-0cs\n"
    assert "--spi-mode soft-cs" in r.stderr and "--spi-mode skip" in r.stderr


def test_missing_spi_mode_is_rejected(tmp_path):
    r, _cfg, apt, um = _run(tmp_path, [])
    assert r.returncode == 2 and "spi-mode is required" in r.stderr
    assert apt == "" and um == ""                              # validated before any mutation


# --- platform (a Pi, or Debian 13 / Ubuntu 26.04 on x86; unsupported = a warning, the run goes on) --------

_DEBIAN13 = 'ID=debian\nVERSION_ID="13"\n'
_UBUNTU2604 = 'ID=ubuntu\nVERSION_ID="26.04"\n'


def _merged_install(apt):
    return [ln for ln in apt.splitlines() if "install -y --no-install-recommends" in ln]


@pytest.mark.parametrize("machine, os_release", [("aarch64", _DEBIAN13), ("x86_64", _DEBIAN13),
                                                 ("x86_64", _UBUNTU2604)])
def test_a_supported_platform_runs_without_the_warning(tmp_path, machine, os_release):
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip"], platform_machine=machine,
                             platform_os_release=os_release)
    assert r.returncode == 0, r.stderr
    assert len(_merged_install(apt)) == 1
    assert "unsupported platform" not in r.stderr


@pytest.mark.parametrize("machine, os_release, seen", [
    ("x86_64", "ID=ubuntu\nVERSION_ID=24.04\n", "x86_64, ubuntu:24.04"),
    ("x86_64", "ID=fedora\nVERSION_ID=41\n", "x86_64, fedora:41"),
    ("riscv64", _DEBIAN13, "riscv64, debian:13"),
])
def test_an_unsupported_platform_warns_and_the_run_goes_on(tmp_path, machine, os_release, seen):
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip"], platform_machine=machine,
                             platform_os_release=os_release)
    assert r.returncode == 0, r.stderr
    assert f"[bootstrap-deps] WARNING: unsupported platform ({seen}):" in r.stderr
    assert len(_merged_install(apt)) == 1


@pytest.mark.parametrize("machine, os_release, has_lgpio", [("aarch64", _DEBIAN13, True), ("x86_64", _DEBIAN13, False),
                                                            ("x86_64", _UBUNTU2604, False)])
def test_the_pi_only_packages_ride_the_transaction_on_a_pi_only(tmp_path, machine, os_release, has_lgpio):
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip"], platform_machine=machine,
                             platform_os_release=os_release)
    assert r.returncode == 0, r.stderr
    (merged,) = _merged_install(apt)
    assert "cmake" in merged.split()
    assert ("liblgpio-dev" in merged.split()) is has_lgpio


@pytest.mark.parametrize("machine, rtc, runs", [
    ("aarch64", True, True),                  # a Pi: as before, whatever clock it has
    ("aarch64", False, True),
    ("x86_64", True, False),                  # a PC with its hardware clock: skipped
    ("x86_64", False, True),                  # a PC without one: as on a Pi
])
def test_off_a_pi_the_time_source_runs_only_without_a_hardware_clock(tmp_path, machine, rtc, runs):
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip"], platform_machine=machine, rtc=rtc)
    assert r.returncode == 0, r.stderr
    (merged,) = _merged_install(apt)
    assert "cmake" in merged.split()
    time_source = {"chrony", "gpsd", "fake-hwclock"}
    assert time_source & set(merged.split()) == (time_source if runs else set())     # all three or none
    assert ("time source SKIPPED: this machine has a hardware clock" in r.stdout) is not runs


@pytest.mark.parametrize("mode", ["soft-cs", "hardware-cs"])
def test_off_a_pi_config_txt_stays_untouched(tmp_path, mode):
    r, cfg, _apt, _um = _run(tmp_path, ["--spi-mode", mode], platform_machine="x86_64", config_seed="# pc\n")
    assert r.returncode == 0, r.stderr
    assert cfg.read_text() == "# pc\n"
    assert f"SPI: --spi-mode {mode} is for a Raspberry Pi; this machine uses skip." in r.stdout


def test_on_a_pi_the_spi_mode_still_writes_config_txt(tmp_path):
    r, cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"], config_seed="# pi\n")
    assert r.returncode == 0, r.stderr
    assert cfg.read_text() == "# pi\ndtparam=spi=on\ndtoverlay=spi0-0cs\n"


@pytest.mark.parametrize("host_groups, granted", [((), None), (("spi",), "spi"), (("spi", "gpio"), "spi,gpio")])
def test_off_a_pi_only_the_hardware_groups_the_system_has_are_granted(tmp_path, host_groups, granted):
    r, _cfg, _apt, um = _run(tmp_path, ["--spi-mode", "skip"], platform_machine="x86_64",
                             host_groups=("plugdev", *host_groups))
    assert r.returncode == 0, r.stderr
    hw = [ln for ln in um.splitlines() if "spi" in ln or "gpio" in ln]
    assert hw == ([] if granted is None else [f"usermod -aG {granted} {_USER}"])
    assert f"usermod -aG plugdev {_USER}" in um.splitlines()   # the USB grant is not a hardware group: unchanged


def test_on_a_pi_the_hardware_groups_are_granted_without_a_lookup(tmp_path):
    """A Pi grants spi,gpio as before, even when the lookup would not find them: a failed grant stays loud."""
    r, _cfg, _apt, um = _run(tmp_path, ["--spi-mode", "skip"], host_groups=("plugdev",))
    assert r.returncode == 0, r.stderr
    assert f"usermod -aG spi,gpio {_USER}" in um.splitlines()
    (granted,) = [ln for ln in r.stdout.splitlines() if "granted spi,gpio" in ln]
    assert "reboot the box" in granted                # with the console running a log-in does not bring the groups


# --- small-RAM swapfile provisioning --------------------------------------------------------------

def _meminfo(tmp_path, mem_mb):
    p = tmp_path / "meminfo"
    p.write_text(f"MemTotal:       {mem_mb * 1024} kB\nSwapTotal:      0 kB\n")
    return p


def _swaps(tmp_path, *rows):
    p = tmp_path / "swaps"
    p.write_text("Filename\tType\tSize\tUsed\tPriority\n" + "".join(r + "\n" for r in rows))
    return p


def _swaparg(*extra):
    # skip SPI (isolate the swap section from config writes) + a real operator.
    return ["--spi-mode", "skip", "--operator-user", _USER, *extra]


def test_swap_provisioned_on_low_ram(tmp_path):
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460))   # ~449 MB < 600
    assert r.returncode == 0, r.stderr
    log = (tmp_path / "swap.log").read_text()
    assert "mkswap" in log and "swapon -p 10" in log                     # formatted + low-priority swapon
    assert "swap.lhpc none swap sw,pri=10 0 0" in (tmp_path / "fstab").read_text()
    assert (tmp_path / "swap.lhpc").exists()                             # file allocated
    assert "swap: created" in r.stdout


def test_swap_skipped_when_enough_ram(tmp_path):
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 4096))
    assert r.returncode == 0, r.stderr
    assert "swap: skipped (MemTotal" in r.stdout
    assert not (tmp_path / "swap.log").exists()                          # no mutating tools called


def test_zram_swap_is_not_counted_as_disk_backing(tmp_path):
    # 800 MiB of zram present but ZERO disk swap -> STILL provisions (the field-proven OOM-with-zram case).
    sw = _swaps(tmp_path, "/dev/zram0 partition 819200 78324 100")
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swaps=sw)
    assert r.returncode == 0, r.stderr
    assert "mkswap" in (tmp_path / "swap.log").read_text() and "swap: created" in r.stdout


def test_swap_skipped_when_disk_swap_already_sufficient(tmp_path):
    # 900 MiB disk-backed file swap (>= 768 target) already present (plus zram) -> skip.
    sw = _swaps(tmp_path, "/dev/zram0 partition 819200 0 100", "/var/oldswap file 921600 0 -2")
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swaps=sw)
    assert r.returncode == 0, r.stderr
    assert "swap: skipped (disk-backed swap" in r.stdout
    assert not (tmp_path / "swap.log").exists()


def test_no_swapfile_opts_out(tmp_path):
    r, *_ = _run(tmp_path, _swaparg("--no-swapfile"), meminfo=_meminfo(tmp_path, 460))
    assert r.returncode == 0, r.stderr
    assert "swap: skipped (--no-swapfile)" in r.stdout
    assert not (tmp_path / "swap.log").exists()


def test_swap_provisioning_is_idempotent(tmp_path):
    mi = _meminfo(tmp_path, 460)
    a = _run(tmp_path, _swaparg(), meminfo=mi)[0]
    assert a.returncode == 0 and "swap: created" in a.stdout
    (tmp_path / "swap.log").unlink()                                     # isolate the 2nd run's tool calls
    b = _run(tmp_path, _swaparg(), meminfo=mi)[0]
    assert b.returncode == 0 and "swap: already present" in b.stdout
    log2 = (tmp_path / "swap.log").read_text() if (tmp_path / "swap.log").exists() else ""
    assert "mkswap" not in log2                                          # never re-formats
    assert (tmp_path / "fstab").read_text().count("swap.lhpc none swap") == 1   # no duplicate fstab line


def test_swap_size_override(tmp_path):
    r, *_ = _run(tmp_path, _swaparg("--swap-size", "512"), meminfo=_meminfo(tmp_path, 460))
    assert r.returncode == 0, r.stderr
    assert "fallocate -l 512M" in (tmp_path / "swap.log").read_text()
    assert "512MB" in r.stdout


def test_swap_insufficient_space_is_fatal_when_required(tmp_path):
    # Only ~97 MB free but 768 MB target needs 2x=1536 MB -> refuse (never fill the card). On a
    # LOW-RAM host the swap is REQUIRED, so refusing to provision it is a hard failure: the box
    # cannot be trusted to build, and silently continuing is how the OOM kill happened.
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), free_kb=100_000)
    assert r.returncode == 4, r.stdout
    assert "refusing to fill the card" in r.stderr
    assert "REQUIRED on this low-memory host" in r.stderr and "--no-swapfile" in r.stderr
    assert not (tmp_path / "swap.log").exists()          # nothing allocated or formatted
    assert not (tmp_path / "swap.lhpc").exists()


def test_swap_interrupted_mkswap_state_is_recreated(tmp_path):
    # An earlier run died between allocate and mkswap: the file EXISTS but has no swap header, so
    # the first swapon fails. The run must (re)create + format it, not claim "already present".
    stale = tmp_path / "swap.lhpc"
    stale.write_bytes(b"\0" * 4096)                                      # allocated, never formatted
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swapfile=stale)
    assert r.returncode == 0, r.stderr
    log = (tmp_path / "swap.log").read_text()
    assert "mkswap" in log and "swapon -p 10" in log                      # recovered by formatting
    assert "swap: created" in r.stdout
    assert "already present" not in r.stdout                              # never claimed unproven
    assert "read swap header failed" in r.stderr                          # real swapon error surfaced


def test_swap_commented_or_similar_fstab_line_is_not_present(tmp_path):
    # Anchored FIRST-FIELD matching: a commented-out entry and a longer path that merely CONTAINS
    # the swapfile name must not count as declared (a substring grep matched both).
    swapfile = tmp_path / "swap.lhpc"
    fstab = tmp_path / "fstab"
    fstab.write_text(f"# {swapfile} none swap sw,pri=10 0 0\n"
                     f"{swapfile}.old none swap sw,pri=10 0 0\n")
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460),
                 swapfile=swapfile, fstab=fstab)
    assert r.returncode == 0, r.stderr
    assert "swap: created" in r.stdout and "already present" not in r.stdout
    # the real entry is appended exactly once, and the decoy lines are untouched
    lines = fstab.read_text().splitlines()
    assert lines.count(f"{swapfile} none swap sw,pri=10 0 0") == 1
    assert f"# {swapfile} none swap sw,pri=10 0 0" in lines


def test_swap_activation_failure_is_fatal_when_required(tmp_path):
    # swapon never succeeds -> after the single recreate the swap is REQUIRED but absent: the run
    # must exit nonzero and never claim the swap is present/created.
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swapon_fail=True)
    assert r.returncode == 4, r.stdout
    assert "swap: FAILED to activate" in r.stderr
    assert "builds on this machine may OOM" in r.stderr
    assert "REQUIRED on this low-memory host" in r.stderr
    assert "swap: created" not in r.stdout and "already present" not in r.stdout
    log = (tmp_path / "swap.log").read_text()
    assert log.count("mkswap") == 2                      # one retry, then give up
    assert not (tmp_path / "fstab").exists() or "swap.lhpc" not in (tmp_path / "fstab").read_text()
    assert not list(tmp_path.glob(".swap.lhpc.*"))       # no half-built image left behind


def test_swap_activation_failure_is_not_fatal_when_not_required(tmp_path):
    # Same failure on a host with plenty of RAM: warn loudly, but the bootstrap still succeeds —
    # swap is insurance there, not a prerequisite.
    sf = tmp_path / "swap.lhpc"
    sf.write_bytes(b"\0" * 4096)                          # present -> the reuse path is entered
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 4096), swapon_fail=True)
    assert r.returncode == 0, r.stderr
    assert "swap: FAILED to activate" in r.stderr
    assert "REQUIRED on this low-memory host" not in r.stderr


def test_swap_active_entry_is_matched_by_exact_first_field(tmp_path):
    # A DIFFERENT active swap whose path contains ours is not ours: provisioning must still run.
    swapfile = tmp_path / "swap.lhpc"
    sw = _swaps(tmp_path, f"{swapfile}.old file 786428 0 10")
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swaps=sw, swapfile=swapfile)
    assert r.returncode == 0, r.stderr
    assert "swap: created" in r.stdout and "already present" not in r.stdout


def test_swap_size_must_be_numeric(tmp_path):
    r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "skip", "--swap-size", "abc"])
    assert r.returncode == 2 and "positive integer" in r.stderr
    assert apt == "" and um == ""                                        # rejected up front


# --- dependency closure ordering + snapshot -------------------------------------------------------

def test_apt_block_carries_the_tools_later_sections_need():
    # The merged apt block is the FIRST thing installed, so the utilities the later sections and the
    # managed builds rely on (HTTPS fetch of the web UI; the from-source QEMU build's git+toolchain)
    # are present by then. The prebuilt-tarball fetch (wget/xz-utils) is gone — QEMU is built from
    # source now, so git + meson + ninja-build replace it.
    text = _BOOTSTRAP.read_text()
    apt_i = text.index("\napt-get install -y")
    apt_block = text[apt_i:text.index("\n\n", apt_i)]
    for pkg in ("ca-certificates", "curl", "git", "meson", "ninja-build"):
        assert f"\n    {pkg}" in apt_block, pkg


# --- Wi-Fi power-save (default-disable + opt-out; Pi Zero 2W brcmfmac drops under build load) -------

def test_wifi_keep_flag_leaves_wifi_untouched(tmp_path):
    # --keep-wifi-powersave opts out: no NetworkManager write, and a warning explains the drop risk.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip", "--keep-wifi-powersave"])
    assert r.returncode == 0, r.stderr
    assert "Wi-Fi: left untouched (--keep-wifi-powersave)" in r.stdout
    assert "can DROP Wi-Fi" in r.stdout                                  # the warning is shown
    assert not (tmp_path / "wifi-nopowersave.conf").exists()             # nothing written


# The Wi-Fi cases below are DETERMINISTIC on any host: presence + default-route classification come
# from the harness seams (FAKE_NM_DEVS device table + FAKE_DEFROUTE_DEV), never from the runner's
# real interfaces. `_WIFI_ON` is the standard "install runs over Wi-Fi" fixture.
_WIFI_ON = dict(nm_devs="wlan0:wifi\neth0:ethernet", defroute_dev="wlan0")


def test_wifi_default_disables_powersave_with_warning_and_revert(tmp_path):
    # DEFAULT (no flag), install over Wi-Fi (default route via a TYPE=wifi device): disable power-save
    # via a NetworkManager drop-in, report the write on its own, and print the exact revert.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], **_WIFI_ON)
    assert r.returncode == 0, r.stderr
    conf = tmp_path / "wifi-nopowersave.conf"
    assert "Wi-Fi: DISABLING power-save on wlan0" in r.stdout
    assert "persistent config written" in r.stdout                       # write reported on its own
    assert _revert_commands(r.stdout) == [["sudo", "rm", "-f", str(conf)]]     # no active connection: the file is all
    assert conf.exists() and "wifi.powersave = 2" in conf.read_text()
    # the same-dir temp is atomically renamed away, never left behind
    assert not list(tmp_path.glob(".wifi-nopowersave.*"))


def _revert_commands(stdout):
    """The commands of the printed REVERT line as bash runs them, `sudo` only noting its words; [] without such a line."""
    lines = [ln.partition("REVERT (then reboot): ")[2] for ln in stdout.splitlines() if "REVERT" in ln]
    assert len(lines) <= 1, lines
    note = 'sudo() { printf "%s\\t" sudo "$@"; echo; }\n'
    return [cmd.split("\t")[:-1] for ln in lines
            for cmd in subprocess.run(["bash", "-c", note + ln], capture_output=True, text=True, check=True).stdout.splitlines()]


@pytest.mark.parametrize("fail, conf_refused, reverts", [
    (None, False, ["file", "connection"]),
    ("reapply", False, ["file", "connection"]),     # the profile holds the value although it is not live yet
    ("modify", False, ["file"]),                    # nmcli refused: the connection is as it was
    (None, True, ["connection"]),                   # the drop-in was refused (a symlink), the profile was changed
    ("modify", True, []),                           # nothing changed, nothing to revert
])
def test_wifi_revert_names_what_was_changed(tmp_path, fail, conf_refused, reverts):
    # A value in the connection wins over the drop-in: removing the file alone would leave power-save off.
    conf = tmp_path / "wifi-nopowersave.conf"
    if conf_refused:
        conf.symlink_to(tmp_path / "elsewhere")
    name = "Dad's $HOME Wi-Fi"                      # pasted into a shell, it must stay this one name
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], **_WIFI_ON, extra_env={
        "FAKE_NM_ACTIVE": f"lan:eth0\n{name}:wlan0", "FAKE_NM_FAIL": fail or ""})
    assert r.returncode == 0, r.stderr
    undo = {"file": ["sudo", "rm", "-f", str(conf)],
            "connection": ["sudo", "nmcli", "connection", "modify", name, "wifi.powersave", "default"]}
    assert _revert_commands(r.stdout) == [undo[k] for k in reverts]


def test_wifi_a_changed_connection_counts_as_persisted(tmp_path):
    # The drop-in is refused and nothing works live, but the connection holds the value from the next reboot on.
    (tmp_path / "wifi-nopowersave.conf").symlink_to(tmp_path / "elsewhere")
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], **_WIFI_ON, wifi_iw_fail=True,
                              extra_env={"FAKE_NM_ACTIVE": "Home:wlan0", "FAKE_NM_FAIL": "reapply"})
    assert "takes effect after the next reboot" in r.stdout and "UNCHANGED" not in r.stdout + r.stderr, r.stdout


def test_wifi_no_wifi_device_nothing_to_do(tmp_path):
    # No TYPE=wifi device in the nmcli table (wired-only box) -> nothing to do, nothing written.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"],
                              nm_devs="eth0:ethernet", defroute_dev="eth0")
    assert r.returncode == 0, r.stderr
    assert "no NetworkManager-managed wlan interface" in r.stdout
    assert not (tmp_path / "wifi-nopowersave.conf").exists()


def test_wifi_lan_install_leaves_wifi_untouched(tmp_path):
    # THE GATE: a Wi-Fi device exists, but the default route is classified non-wifi (LAN carries the
    # install) -> Wi-Fi is left untouched, and the note explains why + gives the manual one-liner.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"],
                              nm_devs="wlan0:wifi\neth0:ethernet", defroute_dev="eth0")
    assert r.returncode == 0, r.stderr
    assert "left untouched — the install runs over LAN" in r.stdout
    assert "default route via eth0, type ethernet" in r.stdout
    assert "sudo tee" in r.stdout and "wifi-nopowersave.conf" in r.stdout   # manual remedy printed
    assert "DISABLING power-save" not in r.stdout                        # disable path never entered
    assert "disabled now (live)" not in r.stdout
    assert not (tmp_path / "wifi-nopowersave.conf").exists()             # nothing written


def test_wifi_no_default_route_still_disables(tmp_path):
    # NO default route detectable -> conservative fallback: disable (a mis-detection must never remove
    # the protection the feature exists for — the fresh-Zero case).
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], nm_devs="wlan0:wifi")
    assert r.returncode == 0, r.stderr
    assert "Wi-Fi: DISABLING power-save on wlan0" in r.stdout
    assert (tmp_path / "wifi-nopowersave.conf").exists()


def test_wifi_non_wlan_named_wifi_still_protected(tmp_path):
    # Predictable interface naming (wlp2s0): classification is TYPE-based, never a wlan* name glob —
    # at BOTH spots (presence/device pick AND the route gate). The box installs over Wi-Fi -> protected.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"],
                              nm_devs="wlp2s0:wifi\neth0:ethernet", defroute_dev="wlp2s0")
    assert r.returncode == 0, r.stderr
    assert "Wi-Fi: DISABLING power-save on wlp2s0" in r.stdout
    assert (tmp_path / "wifi-nopowersave.conf").exists()


def test_wifi_unclassifiable_route_dev_still_disables(tmp_path):
    # Default-route device not in the nmcli table (unclassifiable) -> conservative fallback: disable.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"],
                              nm_devs="wlan0:wifi", defroute_dev="usb9")
    assert r.returncode == 0, r.stderr
    assert "Wi-Fi: DISABLING power-save on wlan0" in r.stdout
    assert (tmp_path / "wifi-nopowersave.conf").exists()


def test_wifi_symlink_leaf_refused_untouched(tmp_path):
    # Fail-closed: a symlink (or non-regular) WIFI_PSAVE_CONF leaf is refused WITHOUT being written
    # through under sudo — the symlink and its target are left exactly as they were.
    target = tmp_path / "real-target"; target.write_text("ORIGINAL")
    conf = tmp_path / "wifi-nopowersave.conf"
    conf.symlink_to(target)                                              # plant a symlink at the leaf
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], **_WIFI_ON)
    assert r.returncode == 0, r.stderr
    assert conf.is_symlink() and pathlib.Path(conf).resolve() == target.resolve()
    assert target.read_text() == "ORIGINAL"                             # target untouched
    assert "is a symlink or non-regular file - NOT touching it" in r.stderr   # warning goes to stderr


def test_wifi_device_table_read_survives_a_reader_that_stops_at_the_first_match(tmp_path):
    # The device table is fed to the Wi-Fi pick and the default-route type through a pipe whose reader
    # stops at its first match. bash's printf writes a multi-line value one line per write(), so a
    # reader that exits after line 1 leaves the writer writing into a closed pipe: SIGPIPE, and under
    # `set -euo pipefail` the whole script exits 141 (CI 43804887901, two-line table, timing-dependent).
    # A table larger than a pipe buffer makes the early exit certain; it must not matter.
    rows = "\n".join(f"veth{i:05d}:ethernet" for i in range(6000))   # ~108 KB > the 64 KiB pipe buffer
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"],
                              nm_devs="wlan0:wifi\n" + rows, defroute_dev="wlan0")
    assert r.returncode == 0, (r.returncode, r.stderr[-400:])
    assert "Wi-Fi: DISABLING power-save on wlan0" in r.stdout
    assert (tmp_path / "wifi-nopowersave.conf").exists()


def test_wifi_live_apply_failure_says_after_reboot(tmp_path):
    # The persistent write and the live apply are reported separately: when the live `iw` apply fails,
    # the section says it takes effect after reboot — never that power-save is disabled now.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], wifi_iw_fail=True, **_WIFI_ON)
    assert r.returncode == 0, r.stderr
    conf = tmp_path / "wifi-nopowersave.conf"
    assert conf.exists() and "wifi.powersave = 2" in conf.read_text()   # persistent write still succeeds
    assert "takes effect after the next reboot" in r.stdout
    assert "disabled now (live)" not in r.stdout


def test_wifi_combined_persist_and_live_failure_reports_unchanged(tmp_path):
    # Finding B: when persistence is REFUSED (symlink leaf) AND the live apply also fails, the section must
    # NOT falsely promise "after reboot" — nothing was persisted — it reports power-save is UNCHANGED.
    target = tmp_path / "real-target"; target.write_text("ORIGINAL")
    conf = tmp_path / "wifi-nopowersave.conf"
    conf.symlink_to(target)                                             # persistence refused (symlink leaf)
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"],
                              wifi_iw_fail=True, **_WIFI_ON)             # live apply also fails
    assert r.returncode == 0, r.stderr
    combined = r.stdout + r.stderr
    assert "DISABLING power-save on wlan0" in combined                  # the seam forced the branch
    assert "is a symlink or non-regular file - NOT touching it" in combined   # persistent write REFUSED
    assert "NOT applied live and NOT persisted" in combined            # honest combined-failure report
    assert "power-save is UNCHANGED" in combined
    assert "takes effect after the next reboot" not in combined        # the false promise is gone
    assert conf.is_symlink() and target.read_text() == "ORIGINAL"      # symlink still untouched


@pytest.mark.parametrize("active, stored", [("Home:wlan0", True), ("", False)],
                         ids=["the connection stores it", "nothing stores it"])
def test_wifi_a_drop_in_that_cannot_be_written_leaves_the_verdict_to_the_last_line(tmp_path, active, stored):
    (tmp_path / "plain").write_text("x")
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], **_WIFI_ON, extra_env={
        "FAKE_NM_ACTIVE": active, "WIFI_PSAVE_CONF": str(tmp_path / "plain" / "x.conf")})
    said = r.stdout + r.stderr
    assert r.returncode == 0 and "could not write" in said and "disabled now (live)" in said, said
    (warned,), (last,) = ([line for line in said.splitlines() if what in line] for what in ("could not write", "disabled now (live)"))
    assert ("persisted" in warned, "NOT persisted" in last) == (False, not stored), said


def test_wifi_no_live_op_available_reports_after_reboot_not_live(tmp_path):
    # HONESTY regression: with no active NM profile (the fake returns none) and NO iw on the box,
    # no live operation ran at all — the old script still claimed "disabled now (live)" because
    # _live_ok started TRUE. Persisted-only must be reported as taking effect after reboot.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], wifi_iw_absent=True, **_WIFI_ON)
    assert r.returncode == 0, r.stderr
    conf = tmp_path / "wifi-nopowersave.conf"
    assert conf.exists() and "wifi.powersave = 2" in conf.read_text()   # persisted fine
    assert "disabled now (live)" not in r.stdout                        # never a false live claim
    assert "takes effect after the next reboot" in r.stdout


def test_wifi_flag_and_disable_logic_present_in_generated_script():
    # Deterministic source check: the flag, the default-disable drop-in and the revert all ship.
    text = _BOOTSTRAP.read_text()
    assert "--keep-wifi-powersave" in text
    assert "wifi.powersave = 2" in text
    assert "REVERT (then reboot):" in text and "wifi-nopowersave.conf" in text
    # Live-claim honesty: starts unproven, and the NM path must REAPPLY the device — a profile
    # modify alone does not change the active connection.
    assert "_live_ok=0" in text and "_live_ok=1" not in text.split("_live_ok=0")[0]
    assert 'nmcli device reapply "$WIFI_DEV"' in text


def test_no_third_party_apt_repository_is_configured():
    # meshtasticd is BUILT from the managed source (upstream env `native`), so the bootstrap adds no
    # third-party repo and installs no OBS package — that package's Depends are what pulled a
    # 99-package desktop cascade onto a headless image.
    text = _BOOTSTRAP.read_text()
    assert "opensuse" not in text
    assert "sources.list.d" not in text
    assert "/etc/apt/keyrings/" not in text
    assert "install -y meshtasticd" not in text


def test_dry_run_simulates_against_an_empty_status_database():
    # STATE-INDEPENDENT verdict: without an empty installed-package database, a machine that already
    # has the packages reports a clean "nothing to do" and the closure a FRESH image would pull
    # stays invisible — which is exactly how the original cascade went unnoticed.
    text = _BOOTSTRAP.read_text()
    sim = next(ln for ln in text.splitlines() if "DRY_OUT=" in ln)
    assert "-o Dir::State::status=/dev/null" in sim
    assert "apt-get install -s" in sim and "--no-install-recommends" in sim


def test_default_package_set_carries_voice_cli_audio_but_never_gtk():
    # ALSA + Codec2 joined core with the Voice terminal variant (loraham-voice-cli): Voice is a
    # first-class headless stack now, and both libraries are lean (no graphical chain). The GTK
    # toolchain stays strictly in the --with-gui opt-in scope — a headless/Lite image must never
    # pull a graphical environment. libncurses-dev is SHARED with chat and stays in core.
    text = _BOOTSTRAP.read_text()
    apt_i = text.index("\napt-get install -y --no-install-recommends")
    core_block = text[apt_i:text.index("\n\n", apt_i)]
    assert "libasound2-dev" in core_block
    assert "libcodec2-dev" in core_block
    assert "libgtk-3-dev" not in core_block                      # graphical chain stays opt-in
    assert "\n    libncurses-dev" in core_block                  # shared -> core wins


def test_default_apt_install_drops_recommends():
    # Recommends are how the cascade arrived (git -> openssh-client -> xauth -> libX11), so the one
    # merged install runs --no-install-recommends. Only hard Depends land on a headless image.
    text = _BOOTSTRAP.read_text()
    assert "\napt-get install -y --no-install-recommends \\" in text


def test_committed_snapshot_equals_generator(tmp_path):
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert _BOOTSTRAP.read_text() == svc.deps_script()


# --- F3: persistence, self-repair and leaf/fstab safety --------------------------------------

_FSTAB_LINE = "none swap sw,pri=10 0 0"


def _formatted(path):
    """A file that the fake `swapon` will accept (mkswap writes this marker)."""
    path.write_text("SWAPSPACE2")
    return path


def test_swap_active_without_fstab_entry_publishes_it(tmp_path):
    # Success requires BOTH active swap AND a persistent declaration. An active swap with no
    # fstab line is NOT done — it would silently vanish on the next reboot.
    sf = _formatted(tmp_path / "swap.lhpc")
    sw = _swaps(tmp_path, f"{sf} file 786428 0 10")
    fstab = tmp_path / "fstab"
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swaps=sw, fstab=fstab)
    assert r.returncode == 0, r.stderr
    assert "already present and active" in r.stdout
    assert fstab.read_text().splitlines().count(f"{sf} {_FSTAB_LINE}") == 1
    assert not (tmp_path / "swap.log").exists()          # nothing re-allocated to fix a DECLARATION


def test_swap_reactivated_without_fstab_entry_publishes_it(tmp_path):
    # The file exists and is formatted but is not active (a reboot lost the swapon and there is no
    # fstab line): reactivate in place, then publish the declaration. No reformat.
    sf = _formatted(tmp_path / "swap.lhpc")
    fstab = tmp_path / "fstab"
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), fstab=fstab)
    assert r.returncode == 0, r.stderr
    assert "reactivated" in r.stdout
    log = (tmp_path / "swap.log").read_text()
    assert "mkswap" not in log and "swapon -p 10" in log
    assert fstab.read_text().splitlines().count(f"{sf} {_FSTAB_LINE}") == 1


def test_swap_interrupted_publication_self_repairs(tmp_path):
    # Crash between swapon and fstab publication: the next run finds the swap active, finds no
    # canonical entry, and repairs the declaration WITHOUT touching the image.
    sw = _swaps(tmp_path)                                # shared across both runs
    a = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swaps=sw)[0]
    assert a.returncode == 0 and "swap: created" in a.stdout
    (tmp_path / "fstab").write_text("# unrelated\n")     # the lost publication
    (tmp_path / "swap.log").unlink()
    b = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swaps=sw)[0]
    assert b.returncode == 0, b.stderr
    assert "already present and active" in b.stdout
    lines = (tmp_path / "fstab").read_text().splitlines()
    assert "# unrelated" in lines                        # foreign content preserved
    assert lines.count(f"{tmp_path / 'swap.lhpc'} {_FSTAB_LINE}") == 1
    assert not (tmp_path / "swap.log").exists()          # no reallocation to fix a declaration


def test_swap_stale_fstab_line_is_replaced_not_duplicated(tmp_path):
    # A wrong-options line whose FIRST FIELD matches is not a valid declaration: it is rewritten,
    # exactly once, while comments / longer paths / unrelated mounts survive verbatim.
    sf = tmp_path / "swap.lhpc"
    fstab = tmp_path / "fstab"
    fstab.write_text(f"# {sf} {_FSTAB_LINE}\n{sf}.old {_FSTAB_LINE}\n"
                     f"{sf} none swap defaults 0 0\n{sf} {_FSTAB_LINE}\n"
                     "UUID=x / ext4 defaults 0 1\n")
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), fstab=fstab)
    assert r.returncode == 0, r.stderr
    lines = fstab.read_text().splitlines()
    assert lines.count(f"{sf} {_FSTAB_LINE}") == 1               # exactly one canonical entry
    assert f"{sf} none swap defaults 0 0" not in lines           # stale options dropped
    assert f"# {sf} {_FSTAB_LINE}" in lines                      # comment untouched
    assert f"{sf}.old {_FSTAB_LINE}" in lines                    # longer path untouched
    assert "UUID=x / ext4 defaults 0 1" in lines
    assert sum(1 for ln in lines if ln.split() and ln.split()[0] == str(sf)) == 1


def test_swap_refuses_symlinked_fstab_leaving_target_unchanged(tmp_path):
    # The script is PRIVILEGED: following a planted/configured symlink would let it overwrite an
    # arbitrary file. Refuse without touching the link or its target.
    victim = tmp_path / "victim"
    victim.write_text("IMPORTANT\n")
    fstab = tmp_path / "fstab"
    fstab.symlink_to(victim)
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), fstab=fstab)
    assert r.returncode == 4, r.stdout                   # required + not persistable
    assert "SYMLINK" in r.stderr and "refusing to publish" in r.stderr
    assert victim.read_text() == "IMPORTANT\n"           # target byte-identical
    assert fstab.is_symlink()                            # link itself untouched


def test_swap_refuses_symlink_leaf_without_touching_target(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("secret")
    victim.chmod(0o644)
    (tmp_path / "swap.lhpc").symlink_to(victim)
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460))
    assert r.returncode == 4, r.stdout
    assert "SYMLINK" in r.stderr
    assert victim.read_text() == "secret"
    assert oct(victim.stat().st_mode & 0o777) == "0o644"   # never chmod 600'd
    assert (tmp_path / "swap.lhpc").is_symlink()
    assert not (tmp_path / "swap.log").exists()            # no mkswap/swapon on the target


def test_swap_refuses_directory_and_fifo_leaves(tmp_path):
    import os
    d = tmp_path / "swap.lhpc"
    d.mkdir()
    (d / "keep").write_text("x")
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460))
    assert r.returncode == 4 and "DIRECTORY" in r.stderr
    assert (d / "keep").exists() and d.is_dir()
    fifo_dir = tmp_path / "f"
    fifo_dir.mkdir()
    os.mkfifo(fifo_dir / "swap.lhpc")
    r2, *_ = _run(fifo_dir, _swaparg(), meminfo=_meminfo(fifo_dir, 460),
                  swapfile=fifo_dir / "swap.lhpc")
    assert r2.returncode == 4 and "not a regular file" in r2.stderr


def test_swap_leaf_refusal_is_not_fatal_on_a_high_ram_host(tmp_path):
    victim = tmp_path / "victim"
    victim.write_text("secret")
    (tmp_path / "swap.lhpc").symlink_to(victim)
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 4096))
    assert r.returncode == 0, r.stderr                   # not required here -> warn only
    assert "SYMLINK" in r.stderr
    assert victim.read_text() == "secret"


def test_swap_corrupt_image_is_recreated_exactly_once(tmp_path):
    # A junk leftover cannot be formatted in place: the probe swapon fails (visibly), then ONE
    # recreate succeeds. The retry budget is not spent gratuitously.
    (tmp_path / "swap.lhpc").write_bytes(b"\xff" * 4096)
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460))
    assert r.returncode == 0, r.stderr
    assert "swap: created" in r.stdout
    assert "read swap header failed" in r.stderr         # the real swapon error is surfaced
    assert (tmp_path / "swap.log").read_text().count("mkswap") == 1


def test_swap_publish_failure_is_fatal_when_required(tmp_path):
    # The image is provisioned and active, but the declaration cannot be written -> the swap will
    # not survive a reboot, which on a low-RAM host is a hard failure.
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460),
                 fstab=tmp_path / "missing-dir" / "fstab")
    assert r.returncode == 4, r.stdout
    assert "could not be updated" in r.stderr and "NOT survive a reboot" in r.stderr
    assert "swap: created" not in r.stdout
    assert "mkswap" in (tmp_path / "swap.log").read_text()   # allocation itself succeeded


def test_swap_file_mode_and_no_temp_artifacts(tmp_path):
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460))
    assert r.returncode == 0, r.stderr
    assert oct((tmp_path / "swap.lhpc").stat().st_mode & 0o777) == "0o600"
    assert not list(tmp_path.glob(".swap.lhpc.*"))
    assert not list(tmp_path.glob(".fstab.lhpc.*"))


def test_swap_fstab_permissions_are_retained(tmp_path):
    fstab = tmp_path / "fstab"
    fstab.write_text("UUID=x / ext4 defaults 0 1\n")
    fstab.chmod(0o640)
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), fstab=fstab)
    assert r.returncode == 0, r.stderr
    assert oct(fstab.stat().st_mode & 0o777) == "0o640"      # mode carried onto the replacement
    assert "UUID=x / ext4 defaults 0 1" in fstab.read_text()


def test_swap_idempotent_rerun_is_byte_identical(tmp_path):
    sw = _swaps(tmp_path)
    a = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swaps=sw)[0]
    assert a.returncode == 0 and "swap: created" in a.stdout
    fstab_after_1 = (tmp_path / "fstab").read_text()
    (tmp_path / "swap.log").unlink()
    b = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swaps=sw)[0]
    assert b.returncode == 0 and "already present" in b.stdout
    assert (tmp_path / "fstab").read_text() == fstab_after_1   # a correct fstab is never rewritten
    assert not (tmp_path / "swap.log").exists()                # and nothing is re-formatted


def test_swap_size_bounds_are_enforced(tmp_path):
    for bad, frag in (("999999", "64-16384"), ("20000", "64-16384"), ("32", "64-16384"),
                      ("18446744073709551617", "--swap-size"), ("abc", "positive integer")):
        r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "skip", "--swap-size", bad])
        assert r.returncode == 2, (bad, r.stdout)
        assert frag in r.stderr, (bad, r.stderr)
        assert apt == "" and um == ""                     # rejected before any mutation



def test_swap_size_is_checked_as_one_whole_value(tmp_path):
    # The check is a whole-string test, not `printf | grep -q`: a per-line grep accepted a value whose
    # FIRST line is a number (and, under pipefail, its early exit could SIGPIPE the writer and flip it).
    for bad in ("512\nx", "512\n" + "x" * 100_000):            # small: grep reads both; large: early exit
        r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "skip", "--swap-size", bad])
        assert r.returncode == 2, (len(bad), r.returncode, r.stdout[-300:])
        assert "positive integer" in r.stderr, (len(bad), r.stderr[-300:])
        assert apt == "" and um == ""                     # rejected before any mutation

# --- headless-safe default: GUI dependencies are OPT-IN (Item K) -----------------------------------
# Field defect: on a Trixie LITE image the bootstrap pulled libgtk-3-dev, dragging the whole
# X11/Wayland dev chain onto a machine with no display. These assert on the EXECUTED apt log, not
# on the script text, so they prove what a real headless run installs.

def test_default_run_installs_no_gui_packages(tmp_path):
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"])
    assert r.returncode == 0, r.stderr
    assert "libgtk-3-dev" not in apt
    assert "python3-tk" not in apt
    assert "GUI dependencies skipped" in r.stdout


def test_with_gui_installs_the_gui_packages(tmp_path):
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs", "--with-gui"])
    assert r.returncode == 0, r.stderr
    assert "libgtk-3-dev" in apt


def test_gui_packages_are_not_in_the_default_apt_block(tmp_path):
    # The GUI section must be a SEPARATE guarded block: the default apt-get install line itself
    # must never mention a GUI package, regardless of flag handling.
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs", "--with-gui"])
    assert r.returncode == 0, r.stderr
    lines = [ln for ln in apt.splitlines() if ln.startswith("apt-get install")]
    assert len(lines) == 2, apt                      # core block + guarded GUI block
    assert "libgtk-3-dev" not in lines[0] and "python3-tk" not in lines[0]
    assert "libgtk-3-dev" in lines[1]


def test_the_installs_wait_for_another_apt_that_holds_the_package_lock(tmp_path):
    # Ubuntu's unattended-upgrades holds dpkg's lock for minutes after a boot; apt-get alone ends at once.
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs", "--with-gui"])
    assert r.returncode == 0, r.stderr
    lines = [ln for ln in apt.splitlines() if ln.startswith("apt-get install")]
    assert len(lines) == 2 and all(" -o DPkg::Lock::Timeout=300 " in ln for ln in lines), apt


# --- --dry-run pre-flight verdicts ------------------------------------------------------------
# The blocker this guards: the real package closure used to be discovered only while installing on
# hardware. These drive the generated script with a FAKE apt-get so the verdicts are deterministic
# and no real package database is consulted.

def _dryrun(tmp_path, *, sim_out, sim_rc=0):
    """Run `--dry-run` against a fake `apt-get -s` that prints `sim_out` and exits `sim_rc`."""
    fb, apt, _um = _fakebin(tmp_path)
    (fb / "apt-get").write_text(
        "#!/usr/bin/env bash\n"
        f'if [ "$2" = "-s" ] || [ "$2" = "-s" ] || printf "%s " "$@" | grep -q " -s "; then\n'
        f'  cat <<\'SIM\'\n{sim_out}\nSIM\n'
        f"  exit {sim_rc}\n"
        "fi\n"
        f'echo "apt-get $*" >> "{apt}"; exit 0\n')
    (fb / "apt-get").chmod(0o755)
    env = {**os.environ, "PATH": f"{fb}:/usr/bin:/bin"}
    r = subprocess.run(["bash", str(_BOOTSTRAP), "--dry-run"], env=env,
                       capture_output=True, text=True, timeout=60)
    return r, (apt.read_text() if apt.exists() else "")


def test_dry_run_clean_closure_exits_zero_and_mutates_nothing(tmp_path):
    r, apt = _dryrun(tmp_path, sim_out="Inst libssl-dev (1 Debian [arm64])\n"
                                       "Inst cmake (2 Debian [arm64])")
    assert r.returncode == 0, r.stderr
    assert "dry run OK" in r.stdout
    assert "would install/upgrade 2 package(s)" in r.stdout
    assert apt == ""                                   # simulation only — no install line ever ran


def test_dry_run_fails_on_a_graphical_package(tmp_path):
    r, apt = _dryrun(tmp_path, sim_out="Inst libssl-dev (1 Debian [arm64])\n"
                                       "Inst libgtk-3-0 (2 Debian [arm64])\n"
                                       "Inst libx11-6 (3 Debian [arm64])")
    assert r.returncode == 6
    assert "would install graphical/audio packages" in r.stderr
    assert "libgtk-3-0" in r.stderr and "libx11-6" in r.stderr
    assert apt == ""


def test_dry_run_accepts_the_alsa_dependency_it_declares(tmp_path):
    # libasound2-dev is part of the DEFAULT transaction — voice's ncurses terminal
    # variant is a first-class headless component — so the headless guard must not reject the
    # very package the script declares. It used to: --dry-run exited 6 naming libasound2-dev,
    # breaking the documented fresh-image procedure. ALSA is a kernel sound API, not a desktop
    # audio server.
    r, apt = _dryrun(tmp_path, sim_out="Inst libcodec2-dev (1 Debian [arm64])\n"
                                       "Inst libasound2-dev (2 Debian [arm64])\n"
                                       "Inst libasound2 (3 Debian [arm64])\n"
                                       "Inst libncurses-dev (4 Debian [arm64])")
    assert r.returncode == 0, r.stderr
    assert "dry run OK" in r.stdout
    assert apt == ""


def test_dry_run_still_rejects_pulseaudio(tmp_path):
    # Permitting ALSA must not weaken the audio-SERVER denial.
    r, _apt = _dryrun(tmp_path, sim_out="Inst libasound2-dev (1 Debian [arm64])\n"
                                        "Inst libpulse0 (2 Debian [arm64])")
    assert r.returncode == 6
    assert "libpulse0" in r.stderr


def test_dry_run_fails_when_apt_cannot_resolve(tmp_path):
    r, _apt = _dryrun(tmp_path, sim_out="E: Unable to locate package nope", sim_rc=100)
    assert r.returncode == 5
    assert "could not resolve" in r.stderr


# --- guarded steps: a CLEAN image has no packaged meshtasticd unit -------------------------------
# Blocker: `sudo systemctl disable --now meshtasticd` was unguarded under `set -euo pipefail`. Since
# lhpc builds its own daemon, that unit does not exist on a fresh image, systemctl exits 1, and the
# bootstrap aborted before its final summary.

_DONE = "[bootstrap-deps] done."


def test_bootstrap_completes_on_a_clean_image_with_no_packaged_unit(tmp_path):
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"])     # no FAKE_SYSTEMCTL_UNITS
    assert r.returncode == 0, r.stderr
    assert _DONE in r.stdout                                           # reached the final summary
    assert "nothing to disable" in r.stdout                            # no scary failure line
    assert "Failed to disable unit" not in r.stdout


def test_bootstrap_disables_a_pre_existing_packaged_unit(tmp_path):
    # The step still does its job on a box carrying the OS-packaged service.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"],
                              systemctl_units="meshtasticd.service")
    assert r.returncode == 0, r.stderr
    assert "disabled the OS-packaged meshtasticd" in r.stdout
    assert _DONE in r.stdout


def test_no_unguarded_command_can_abort_before_the_summary(tmp_path):
    # Structural companion to the runs above: every `systemctl disable` in the rendered script sits
    # inside a unit-existence guard, and the group grant is branched rather than bare — under
    # `set -e` an unguarded one aborts the whole bootstrap.
    text = _BOOTSTRAP.read_text()
    for i, line in enumerate(text.splitlines()):
        s = line.strip()
        if s.startswith("systemctl disable"):
            assert s.endswith("|| true") or line.startswith("\t"), (    # rule-10: a tab-indented continuation line; no value is compared
                f"unguarded systemctl disable at line {i + 1}: {line!r}")
    # Unit presence is tested PIPELINE-FREE. `systemctl list-unit-files | grep -q '^unit'` inverts
    # under `set -o pipefail` (grep -q exits at the match, systemctl dies of SIGPIPE=141, pipefail
    # makes the pipeline non-zero → the guard takes ELSE on a box where the unit EXISTS). So no
    # `systemctl … | grep` may survive, and both guards must call the shared `unit_present` helper.
    assert "unit_present()" in text                                    # the shared helper is defined
    # Both guards go through the tri-state helper, capturing its code without tripping `set -e`.
    assert "unit_present nginx.service || nginx_rc=$?" in text
    assert "unit_present meshtasticd.service || unit_rc=$?" in text
    # FAIL-CLOSED: the helper probes systemd queryability first and returns 2 on inspection failure,
    # and every caller has a `2)` branch that ABORTS — never a fall-through to "nothing to disable".
    assert "|| return 2" in text
    assert text.count("could not inspect systemd unit files") == 2     # one per guard, both abort
    for line in text.splitlines():
        assert not ("systemctl" in line and "| grep" in line), \
            f"pipefail-inverting unit guard: {line!r}"
    assert "if usermod -aG" in text                               # branched, not bare


# --- system nginx: keep the package, disable the ROOT service ------------------------------------
# Installing the nginx package enables and starts Debian's root nginx.service. LHPC wants only
# /usr/sbin/nginx — its frontend is the lhpc-nginx user unit — and a root nginx holds those ports.

def test_installed_nginx_system_service_is_disabled(tmp_path):
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"],
                              systemctl_units="nginx.service")       # as after a fresh apt install
    assert r.returncode == 0, r.stderr
    assert "disabled the system nginx.service" in r.stdout
    assert "the nginx PACKAGE stays installed" in r.stdout           # package kept, service off
    assert _DONE in r.stdout


def test_nginx_disable_failure_is_a_hard_bootstrap_failure(tmp_path):
    # A root nginx we could not stop still owns the web ports: that is a broken frontend, so the
    # run must fail loudly rather than print a reassuring "done".
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"],
                              systemctl_units="nginx.service", systemctl_fail="nginx.service")
    assert r.returncode == 8
    assert "could not stop/disable the system nginx.service" in r.stderr
    assert _DONE not in r.stdout                                     # never a false success


def test_nginx_step_does_not_touch_the_lhpc_user_unit(tmp_path):
    # The section may NAME the user unit in its explanation; what it must never do is act on it, or
    # remove the package. Assert on the COMMANDS, not on the prose.
    text = _BOOTSTRAP.read_text()
    section = text.split("# --- system nginx", 1)[1].split("\n\n", 1)[0]
    acted_on = [ln.strip() for ln in section.splitlines()
                if "systemctl" in ln and "lhpc-nginx" in ln]
    assert acted_on == []
    assert "--user" not in section                                    # never the user manager
    assert "apt-get purge" not in text and "apt-get remove" not in text   # package stays installed


# --- the pipefail + `grep -q` unit-presence inversion ------------------------------------
# Found live in round 4: `systemctl list-unit-files | grep -q '^nginx\.service'` reported the unit
# ABSENT on a box where apt had just installed and started it. grep -q exits at the (early) match,
# systemctl dies of SIGPIPE (141), and `set -o pipefail` makes the pipeline non-zero → the guard
# takes its ELSE branch. The generator now uses a pipeline-free presence test instead.

def test_pipefail_grep_q_inversion_is_real(tmp_path):
    # Documents the bug class independently of the generator: an EARLY match SIGPIPEs the producer.
    early = subprocess.run(["bash", "-c", "set -o pipefail; seq 1 200000 | grep -q '^79$'"])
    late = subprocess.run(["bash", "-c", "set -o pipefail; seq 1 200000 | grep -q '^199999$'"])
    assert early.returncode == 141          # SIGPIPE — the producer was killed mid-write
    assert late.returncode == 0             # match at EOF: producer already finished, no SIGPIPE
    # The pipeline-free form the generator uses is immune regardless of match position.
    ok = subprocess.run(["bash", "-c",
                         "set -o pipefail; [ -n \"$(seq 1 200000 | tail -n +1 | sed -n '79p')\" ]"])
    assert ok.returncode == 0


def test_nginx_disabled_even_with_a_huge_early_matching_unit_list(tmp_path):
    # The fake emits >3000 lines with nginx.service EARLY (real systemctl ordering), so a
    # `| grep -q` guard would SIGPIPE and skip the disable. The pipeline-free guard must still run it.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"],
                              systemctl_units="nginx.service")
    assert r.returncode == 0, r.stderr
    assert "disabled the system nginx.service" in r.stdout          # branch actually taken
    assert "no system nginx.service present" not in r.stdout        # the inverted (wrong) branch


def test_meshtasticd_disabled_when_present_in_a_huge_unit_list(tmp_path):
    # Same class, second call site: a pre-existing packaged meshtasticd is found and disabled.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"],
                              systemctl_units="meshtasticd.service")
    assert r.returncode == 0, r.stderr
    assert "disabled the OS-packaged meshtasticd" in r.stdout
    # scoped to the meshtasticd branch (nginx, absent here, legitimately prints its own line)
    assert "no packaged meshtasticd service present" not in r.stdout


def test_packaged_unit_disable_failure_keeps_the_deferred_verdicts(tmp_path):
    # A packaged meshtasticd that will not stop/disable must not abort before the deferred
    # verdicts: a required-but-failed swap still exits 4 with its message, and the failed
    # disable is reported too.
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swapon_fail=True,
                 systemctl_units="meshtasticd.service", systemctl_fail="meshtasticd")
    assert r.returncode == 4, r.stderr
    assert "REQUIRED on this low-memory host" in r.stderr
    assert "could not stop/disable the OS-packaged meshtasticd" in r.stderr
    # On its own the failed disable is its own nonzero verdict, never a false "done".
    (tmp_path / "alone").mkdir()
    r, *_ = _run(tmp_path / "alone", ["--spi-mode", "soft-cs"],
                 systemctl_units="meshtasticd.service", systemctl_fail="meshtasticd")
    assert r.returncode == 9, r.stderr
    assert "could not stop/disable the OS-packaged meshtasticd" in r.stderr
    assert _DONE not in r.stdout


def test_absent_unit_reads_absent_against_the_huge_list(tmp_path):
    # The "nothing to disable" branch fires ONLY when the unit truly does not exist — the decoy
    # flood must not accidentally match.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"])   # no units present
    assert r.returncode == 0, r.stderr
    assert "no system nginx.service present" in r.stdout
    assert "no packaged meshtasticd service present" in r.stdout


def test_inspection_failure_aborts_up_front_with_nothing_mutated(tmp_path):
    # systemd unqueryable (broken bus). Item P: this must abort in the UP-FRONT pre-flight — before
    # any apt/service/config mutation — never fail OPEN by reading "unqueryable" as "absent" and
    # skipping the disable. exit 8, nothing installed, no false "done".
    r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "soft-cs"],
                            systemctl_units="nginx.service", systemctl_broken=True)
    assert r.returncode == 8
    assert "cannot inspect systemd unit files" in r.stderr
    assert apt == "" and um == ""                         # NOTHING mutated (no apt, no group grant)
    assert "nothing to disable" not in r.stdout           # the fail-open symptom
    assert _DONE not in r.stdout                           # never a false success


def test_no_systemctl_on_path_is_refused_before_any_systemd_call(tmp_path):
    # L56 (self-audit row 29): `command -v systemctl` fails -> the L1 refusal, exit 8, before any service call or mutation.
    r, _cfg, apt, um = _run(tmp_path, ["--spi-mode", "soft-cs"], no_systemctl=True)
    assert r.returncode == 8
    assert "ERROR: cannot inspect systemd unit files (is this a systemd system?)" in r.stderr
    assert "attempt(s)" not in r.stderr and "a systemctl call could not be run" not in r.stderr   # no call was tried
    assert apt == "" and um == ""
    assert _DONE not in r.stdout


def test_swap_stale_fstab_missing_file_recreates_without_a_scary_error(tmp_path):
    # fstab still DECLARES the swapfile but the file was deleted. The old code ran a
    # reactivation `swapon` on the absent file, leaking "swapon: cannot open ... No such file or
    # directory" — which reads like a failure — right before its own "swap: created" line. That
    # doomed probe is now skipped with a clear message, and the file recreated. P1a's unsuppressed
    # swapon errors on REAL activation attempts are untouched.
    swapfile = tmp_path / "swap.lhpc"                                   # NOT created -> absent
    fstab = tmp_path / "fstab"
    fstab.write_text(f"{swapfile} none swap sw,pri=10 0 0\n")           # stale declaration
    r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460),
                 swapfile=swapfile, fstab=fstab)
    assert r.returncode == 0, r.stderr
    assert "fstab entry pointed at a missing file — recreating." in r.stdout
    assert "cannot open" not in r.stdout and "cannot open" not in r.stderr   # the scary line is gone
    assert "swap: created" in r.stdout                                       # and it did recreate


def test_already_disabled_nginx_says_so_instead_of_claiming_a_change(tmp_path):
    # Item P (c): a present-but-already-disabled+inactive nginx.service must not be reported as though
    # we just disabled it.
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"],
                              systemctl_units="nginx.service", systemctl_disabled="nginx.service")
    assert r.returncode == 0, r.stderr
    assert "system nginx.service is already disabled — nothing to change." in r.stdout
    assert "disabled the system nginx.service" not in r.stdout
    assert _DONE in r.stdout


def test_readonly_failclosed_checks_run_before_any_mutation(tmp_path):
    # Item P structural sweep: every read-only fail-closed abort (conflicting SPI = exit 3, systemd
    # not inspectable = exit 8) must be emitted BEFORE the first mutating command (apt-get update),
    # so a refusal never leaves a half-configured system.
    text = _BOOTSTRAP.read_text()
    # The real first mutation is the apt-get update COMMAND (newline-bounded — not the dry-run
    # block's echo that merely mentions "sudo apt-get update").
    first_mutation = text.index("\napt-get update\n")
    for marker in ('exit 3', '_l1=0; svc_read_retry list-unit-files --no-legend || _l1=$?',
                   '\nsvc_plumb() {'):
        idx = text.index(marker)
        assert idx < first_mutation, f"{marker!r} is evaluated mid-mutation (after apt)"
    # and the SPI mutation section no longer carries its own exit-3 conflict abort
    spi_section = text.split("# --- SPI / boot config", 1)[1].split("# ---", 1)[0]
    assert "exit 3" not in spi_section


def test_the_user_bus_package_rides_the_merged_apt_transaction(tmp_path):
    """dbus-user-session gives the user D-Bus (%t/bus) the console's units need; a generic Debian image lacks it."""
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip"])
    assert r.returncode == 0, r.stderr
    merged = [ln for ln in apt.splitlines() if "install -y --no-install-recommends" in ln]
    assert len(merged) == 1 and "dbus-user-session" in merged[0].split()


# --- power controls (polkit rule for the console's Reboot/Shut down) ------------------------------


def test_power_controls_installed_by_default(tmp_path):
    """Default run: polkitd rides the ONE merged apt transaction and the three rule files are
    written via `install -D -m 0644` with the RUNTIME-resolved operator inside — never a
    baked name."""
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip"])
    assert r.returncode == 0, r.stderr
    # polkitd inside the merged default transaction (no separate side apt-get)
    merged = [ln for ln in apt.splitlines() if "install -y --no-install-recommends" in ln]
    assert len(merged) == 1 and "polkitd" in merged[0]
    # the power rule write: one install call, -D -m 0644, the exact path
    power_log = (tmp_path / "power.log").read_text()
    assert power_log.count("install") == 1
    assert "-D -m 0644" in power_log and "/etc/polkit-1/rules.d/49-lhpc-power.rules" in power_log
    # heredoc body: $OP resolved at runtime to the SUDO_USER, all four logind action ids
    body = (tmp_path / "power-rule.out").read_text()
    assert f'subject.user == "{_USER}"' in body
    for act in ("login1.reboot", "login1.reboot-multiple-sessions",
                "login1.power-off", "login1.power-off-multiple-sessions"):
        assert f"org.freedesktop.{act}" in body
    assert "power controls: reboot/shutdown polkit rule installed" in r.stdout
    # the network rule write, same guarantees (both NM actions, runtime $OP)
    net_log = (tmp_path / "network.log").read_text()
    assert net_log.count("install") == 1
    assert "-D -m 0644" in net_log and "/etc/polkit-1/rules.d/49-lhpc-network.rules" in net_log
    nbody = (tmp_path / "network-rule.out").read_text()
    assert f'subject.user == "{_USER}"' in nbody
    for act in ("NetworkManager.network-control", "NetworkManager.settings.modify.system",
                "NetworkManager.wifi.share.open", "NetworkManager.wifi.share.protected"):
        assert f"org.freedesktop.{act}" in nbody
    # the clock rule, same guarantees: the text is the copybox's, for the run's operator
    from lhpc.core import deps as deps_mod
    clock_log = (tmp_path / "clock.log").read_text()
    assert clock_log.count("install") == 1
    assert "-D -m 0644" in clock_log and "/etc/polkit-1/rules.d/49-lhpc-clock.rules" in clock_log
    assert (tmp_path / "clock-rule.out").read_text() == deps_mod.clock_rule_text(_USER)
    # the save unit: written to a temporary name, renamed into place, and only then the rule
    assert _clock_steps(tmp_path) == _CLOCK_STEPS
    assert (tmp_path / "clock-unit.out").read_text() == deps_mod.clock_save_unit_text()


_CLOCK_STEPS = ["install -D -m 0644 /dev/stdin /etc/systemd/system/.lhpc-clock-save.service.new",
                "mv -f /etc/systemd/system/.lhpc-clock-save.service.new /etc/systemd/system/lhpc-clock-save.service",
                "rule -D -m 0644 /dev/stdin /etc/polkit-1/rules.d/49-lhpc-clock.rules"]


def _clock_steps(d):
    log = d / "clock-unit.log"
    return log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize("set_up", [False, True])
def test_a_failed_clock_unit_write_leaves_unit_and_rule_and_stops_the_run(tmp_path, set_up):
    """The unit's temporary write fails part-way: no rename, no rule, no done line, the run fails; on a box that is
    already set up the unit and the rule keep their bytes. A good run over that box replaces both, unit first."""
    unit, rule = tmp_path / "clock-unit.out", tmp_path / "clock-rule.out"
    if set_up:
        unit.write_text("old unit\n")
        rule.write_text("old rule\n")
    r, *_ = _run(tmp_path, ["--spi-mode", "skip"], extra_env={"FAKE_CLOCK_UNIT_FAIL": "1"})
    assert r.returncode != 0
    assert _clock_steps(tmp_path) == _CLOCK_STEPS[:1] and not (tmp_path / "clock.log").exists()
    assert "clock controls: clock polkit rule and save unit installed" not in r.stdout
    if set_up:
        assert (unit.read_text(), rule.read_text()) == ("old unit\n", "old rule\n")
    else:
        assert not unit.exists() and not rule.exists()
    (tmp_path / "clock-unit.log").unlink()
    r, *_ = _run(tmp_path, ["--spi-mode", "skip"])
    from lhpc.core import deps as deps_mod
    assert r.returncode == 0, r.stderr
    assert _clock_steps(tmp_path) == _CLOCK_STEPS
    assert (unit.read_text(), rule.read_text()) == (deps_mod.clock_save_unit_text(), deps_mod.clock_rule_text(_USER))


def test_polkit_package_matrix_of_the_three_flags(tmp_path):
    """AUDIT: polkitd joins the merged transaction when ANY of the three features is enabled — only
    opting out of ALL removes it; each rule follows exactly its own flag."""
    power, net, clock = "--no-power-controls", "--no-network-controls", "--no-clock-controls"
    for i, flags in enumerate(([], [power], [net], [clock], [power, net], [power, clock], [net, clock],
                               [power, net, clock])):
        want_polkitd, want_power, want_net = len(flags) < 3, power not in flags, net not in flags
        d = tmp_path / f"c{i}"
        d.mkdir()
        r, _cfg, apt, _um = _run(d, ["--spi-mode", "skip", *flags])
        assert r.returncode == 0, (flags, r.stderr)
        merged = [ln for ln in apt.splitlines()
                  if "install -y --no-install-recommends" in ln]
        assert ("polkitd" in merged[0]) is want_polkitd, flags
        assert (d / "power.log").exists() is want_power, flags
        assert (d / "network.log").exists() is want_net, flags
        assert (d / "clock.log").exists() is (clock not in flags), flags
        assert (d / "clock-unit.log").exists() is (clock not in flags), flags
        assert ("clock controls: skipped (--no-clock-controls)" in r.stdout) is (clock in flags), flags
        if not want_power:
            assert "power controls: skipped (--no-power-controls)" in r.stdout
        if not want_net:
            assert "network controls: skipped (--no-network-controls)" in r.stdout
    # --with-gui alone is NOT a suppression signal (it means GUI libraries, not desktop)
    g = tmp_path / "gui"
    g.mkdir()
    r, _cfg, _apt, _um = _run(g, ["--spi-mode", "skip", "--with-gui"])
    assert r.returncode == 0, r.stderr
    assert (g / "power.log").exists() and (g / "network.log").exists()


def test_power_dry_run_simulates_the_same_closure(tmp_path):
    """--dry-run resolves the SAME package set a real run installs: polkitd is part of the
    simulated transaction whenever ANY of its three features is enabled, and absent only when ALL
    are opted out (the audit's package matrix, dry-run side)."""
    r, _cfg, apt, _um = _run(tmp_path, ["--dry-run"], nonroot=True)
    assert r.returncode == 0, r.stderr
    assert "polkitd" in apt                       # simulated transaction includes it
    b = tmp_path / "b"
    b.mkdir()
    r2, _cfg2, apt2, _um2 = _run(b, ["--dry-run", "--no-power-controls"], nonroot=True)
    assert r2.returncode == 0, r2.stderr
    assert "polkitd" in apt2                      # the other two still need it
    c = tmp_path / "c"
    c.mkdir()
    r3, _cfg3, apt3, _um3 = _run(c, ["--dry-run", "--no-power-controls",
                                     "--no-network-controls", "--no-clock-controls"], nonroot=True)
    assert r3.returncode == 0, r3.stderr
    assert "polkitd" not in apt3


def test_power_rule_has_exactly_one_install_site(tmp_path):
    """The generated script writes the rule from its dedicated scaffold ONLY — the dependency
    panel's copybox never leaks in as a second generic block (it would defeat the opt-out and
    bake a username into the committed snapshot)."""
    text = _BOOTSTRAP.read_text()
    assert text.count("49-lhpc-power.rules <<POWERRULE") == 1
    assert text.count("POWERRULE") == 2                        # opener + terminator, nothing else
    # runtime-resolved operator, never a literal account name from the generator machine
    assert 'subject.user == "$OP"' in text


def test_power_op_resolution_without_groups_is_gated_on_the_flags():
    """A manifest with NO hardware groups still resolves $OP for the polkit rules and the USB setup's plugdev grant
    — but only when at least one of power/network/clock controls or the USB setup is enabled, so a box run with every
    opt-out and no grants is never refused for an operator it does not need."""
    from lhpc.core import deps as deps_mod
    text = deps_mod.render_bootstrap_script(["sudo apt install -y git"], "test-rev")
    guard = text.index('if [ -z "$NO_POWER" ] || [ -z "$NO_NETWORK" ] || [ -z "$NO_CLOCK" ] || [ -z "$NO_USB" ]; then')
    op = text.index('OP="$OPERATOR_USER"')
    assert guard < op                                          # resolution inside the gate
    assert [ln.strip() for ln in text.splitlines() if "usermod -aG" in ln] == ['if usermod -aG plugdev "$OP"; then']
    assert "49-lhpc-power.rules <<POWERRULE" in text
    assert "49-lhpc-network.rules <<NETWORKRULE" in text
    assert "49-lhpc-clock.rules <<CLOCKRULE" in text


def test_shipped_script_is_what_the_service_renders_now(tmp_path):
    """The committed bootstrap-deps.sh is a snapshot of `lhpc deps --script`; it must equal what
    the service renders now (regenerate it when the declared dependencies change)."""
    from lhpc.core.paths import Paths
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    assert _BOOTSTRAP.exists(), "bootstrap-deps.sh snapshot missing — run `lhpc deps --script > bootstrap-deps.sh`"
    assert _BOOTSTRAP.read_text() == svc.deps_script(), \
        "bootstrap-deps.sh is stale — regenerate with `lhpc deps --script > bootstrap-deps.sh`"


@pytest.mark.parametrize("case", ["ok", "swapon", "nginx", "inherited"])
def test_a_bootstrap_run_leaves_no_temp_file(tmp_path, case):
    """Every temp file the script makes is gone when it ends: a finished run, a run that fails after
    them (swap, nginx), and a run whose environment already names a TS_MARK — that foreign file
    is never removed."""
    tmp = tmp_path / "tmpdir"
    tmp.mkdir()
    env = {"TMPDIR": str(tmp)}
    victim = tmp_path / "victim"
    victim.write_text("keep")
    if case == "ok":
        r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "soft-cs"], extra_env=env)
        assert r.returncode == 0 and "apt-get install" in apt, r.stderr
    elif case == "swapon":
        r, *_ = _run(tmp_path, _swaparg(), meminfo=_meminfo(tmp_path, 460), swapon_fail=True, extra_env=env)
        assert r.returncode == 4 and "swap: FAILED to activate" in r.stderr, r.stderr
    elif case == "nginx":
        r, *_ = _run(tmp_path, ["--spi-mode", "soft-cs"], systemctl_units="nginx.service",
                     systemctl_fail="nginx.service", extra_env=env)
        assert r.returncode == 8 and "could not stop/disable the system nginx.service" in r.stderr, r.stderr
    else:
        r, *_ = _run(tmp_path, ["--spi-mode", "soft-cs", "--no-time-source"],
                     extra_env={**env, "TS_MARK": str(victim)})
        assert r.returncode == 0, r.stderr
    assert victim.read_text() == "keep"
    left = sorted(os.listdir(tmp))
    assert left == [], f"{len(left)} temp file(s) left in TMPDIR: {left}"


@pytest.mark.parametrize("case", ["pc-rtc", "no-time-source", "pi"])
def test_with_gps_note_matches_what_the_run_installs(tmp_path, case):
    """`--with-gps` says gpsd comes with the time source only when this run installs it: a PC with
    a hardware clock and `--no-time-source` skip the time source, so the note says gpsd is not
    installed; the default Pi run installs gpsd and keeps the compatibility note."""
    args = ["--spi-mode", "skip", "--with-gps"]
    if case == "pc-rtc":
        r, _cfg, apt, _um = _run(tmp_path, args, platform_machine="x86_64", rtc=True)
    else:
        r, _cfg, apt, _um = _run(tmp_path, args + (["--no-time-source"] if case == "no-time-source" else []))
    assert r.returncode == 0, r.stderr
    installs_gpsd = any("gpsd" in line.split() for line in apt.splitlines() if "install" in line)
    covered = "--with-gps: nothing extra to install" in r.stdout
    not_installed = ("--with-gps: gpsd is not installed by this run (no time source in this run); "
                     "the flag installs nothing.") in r.stdout
    assert (installs_gpsd, covered, not_installed) == (case == "pi", case == "pi", case != "pi"), r.stdout


# --- time source (chrony + gpsd) ------------------------------------------------------------------
# The privileged half of the GPS time source. These run the REAL generated script: every path is
# a seam pointing into tmp_path, so what is exercised is the shipped shell, not a stand-in.
#
# Why whole-file assertions: the contract of the `prefer` editor is "one word added, everything
# else byte-identical". A line-by-line check would pass on an editor that quietly reformatted,
# dropped a comment or ate a blank line, which is exactly the failure that matters on a file LHPC
# does not own.

_ARGS = ["--spi-mode", "skip", "--operator-user", _USER]


def test_bootstrap_makes_no_persistent_journal_claim(tmp_path):
    """R6: creating /var/log/journal never made the journal persistent on Raspberry Pi OS (its
    40-rpi-volatile-storage.conf drop-in sets Storage=volatile, which beats the directory), yet
    the script said "persistent journal enabled". The step is removed; a box being debugged gets
    a hand-written drop-in instead (docs/maintenance.md). The script must not claim it."""
    r, _cfg, _apt, _um = _run(tmp_path, _ARGS)
    assert r.returncode == 0, r.stderr
    assert "persistent journal" not in (r.stdout + r.stderr).lower()
    assert not (tmp_path / "journal").exists()


def test_time_source_adds_prefer_and_changes_nothing_else(tmp_path):
    r, _cfg, apt, _um = _run(tmp_path, _ARGS)
    assert r.returncode == 0, r.stderr
    got = (r.ts / "chrony.conf").read_text()
    assert got == _STOCK_CHRONY_CONF.replace(
        "pool 2.debian.pool.ntp.org iburst\n", "pool 2.debian.pool.ntp.org iburst prefer\n")
    assert "chrony" in apt and "gpsd" in apt          # they ride the merged transaction
    assert (r.ts / "10-lhpc-gps.conf").read_text().startswith("# Installed by LoRaHAM Pi Control")    # rule-10: the installed file's header line; its body is checked below
    assert "refclock SHM 0 refid GPS" in (r.ts / "10-lhpc-gps.conf").read_text()


def test_time_source_keeps_the_last_known_time_forward_only(tmp_path):
    """F-B1: fake-hwclock rides the time-source transaction, and LHPC's default file makes its
    boot restore forward-only (FORCE=true; fake-hwclock 0.14's default would step a Pi 5's RTC
    time BACK to the last save). Without the tool the setup fails loudly."""
    r, _cfg, apt, _um = _run(tmp_path, _ARGS)
    assert r.returncode == 0, r.stderr
    assert "fake-hwclock" in apt.split()
    lines = (r.ts / "fake-hwclock").read_text().splitlines()
    assert "FORCE=true" in lines


def test_a_missing_fake_hwclock_fails_the_time_source_setup(tmp_path):
    r, _cfg, _apt, _um = _run(tmp_path, _ARGS, fake_hwclock_absent=True)
    assert r.returncode != 0
    assert "fake-hwclock is missing" in r.stderr


def test_time_source_is_idempotent(tmp_path):
    # A re-run is the normal case: the operator reruns bootstrap-deps after an upgrade. It must
    # not append a second `prefer`, and it must not rewrite the file at all.
    first = _run(tmp_path, _ARGS)[0]
    after_first = (first.ts / "chrony.conf").read_text()
    second = _run(tmp_path, _ARGS, chrony_conf=after_first)[0]
    assert second.returncode == 0
    assert (second.ts / "chrony.conf").read_text() == after_first
    assert after_first.count("prefer") == 1


def test_prefer_goes_before_a_trailing_comment_not_after_it(tmp_path):
    # `prefer` is inserted BEFORE a trailing `#`, and the decoy `prefer` inside that comment must
    # not be mistaken for the option already being present.
    #
    # Corrected rationale (2026-09-14): the original claim was that appending after the `#` would
    # make `prefer` comment text that chrony ignores. That is wrong — chrony honours a comment
    # character only at the START of a line (`cmdparse.c`), so such a directive is ALREADY fatal
    # to chronyd before LHPC touches it. Inserting before the `#` preserves the operator's line
    # structure and is the least surprising edit; it does not rescue a line that was already
    # broken, and this test does not claim it does.
    conf = "pool 2.debian.pool.ntp.org iburst   # prefer this pool\n"
    r = _run(tmp_path, _ARGS, chrony_conf=conf)[0]
    assert (r.ts / "chrony.conf").read_text() == \
        "pool 2.debian.pool.ntp.org iburst prefer   # prefer this pool\n"


def test_prefer_editor_survives_a_hostile_config(tmp_path):
    # Brackets, globs, command substitution, backslashes, tabs and CRLF are all just bytes in a
    # chrony config, and none of them may be expanded, glob-matched or eaten. `bash -n` cannot
    # reach any of this; only running the editor can.
    conf = (
        "server bracket[1].example.com iburst\n"
        "server glob*.example.com iburst $(whoami) \\back\n"
        "#pool commented.example.com iburst\n"
        "\tpeer\ttabbed.example.com\tmaxpoll 10\n"
        "server prefer.example.com iburst\n"          # `prefer` as a HOSTNAME, not the option
        "serverjoined.example.com iburst\n"           # no space: not a directive at all
        "sourcedir /run/chrony-dhcp\n"
        "pool crlf.example.com iburst\r\n"
    )
    r = _run(tmp_path, _ARGS, chrony_conf=conf)[0]
    # read_BYTES: read_text() applies universal newlines and would translate CRLF to LF, silently
    # passing a broken editor. (`read_text(newline="")` is Python 3.13+, and this suite runs on
    # 3.11 — bytes are portable and are what the assertion is actually about.)
    assert (r.ts / "chrony.conf").read_bytes().decode() == (
        "server bracket[1].example.com iburst prefer\n"
        "server glob*.example.com iburst $(whoami) \\back prefer\n"
        "#pool commented.example.com iburst\n"
        "\tpeer\ttabbed.example.com\tmaxpoll 10 prefer\n"
        "server prefer.example.com iburst prefer\n"
        "serverjoined.example.com iburst\n"
        "sourcedir /run/chrony-dhcp\n"
        "pool crlf.example.com iburst prefer\r\n"
    )


@pytest.mark.parametrize("seed,expected", [
    ('GPSD_OPTIONS="-G -D 2" \n', ["-G", "-D", "2", "-n"]),      # trailing space: systemd drops it
    ('GPSD_OPTIONS="-G -D 2"\r\n', ["-G", "-D", "2", "-n"]),     # CRLF: the CR is outside the quotes
    ('GPSD_OPTIONS="-P /run/gpsd-node.pid"\n', ["-P", "/run/gpsd-node.pid", "-n"]),  # -n in a filename
    ("GPSD_OPTIONS='-G'\n", ["-G", "-n"]),                       # single-quoted
    ("GPSD_OPTIONS=-G\n", ["-G", "-n"]),                         # bare
    ('GPSD_OPTIONS=""\n', ["-n"]),                               # empty
    ('GPSD_OPTIONS="-G -n"\n', ["-G", "-n"]),                    # already present: unchanged
], ids=["trailing-space", "crlf", "n-inside-a-filename", "single-quoted", "bare", "empty", "already"])
def test_the_gpsd_editor_adds_n_as_a_real_argument(tmp_path, seed, expected):
    """Every one of these is ordinary valid input for a systemd environment file, and the first
    three each broke a different version of this editor:

      - trailing space: the closing quote was not the last character, so an already-quoted value
        got wrapped in a second pair and parsed as one argument;
      - CRLF: same corruption, one round later, because only spaces and tabs were trimmed;
      - `-P /run/gpsd-node.pid`: the LINE contains "-n", the OPTIONS do not — it was skipped and
        reported as success.

    The assertion is on the parsed ARGUMENT LIST after unquoting, which is what gpsd actually
    receives; asserting on the file text is what let two of these through.
    """
    import shlex
    r = _run(tmp_path, _ARGS, gpsd_default=f'DEVICES="/dev/ttyACM0"\nUSBAUTO="true"\n{seed}')[0]
    assert r.returncode == 0, r.stderr
    text = (r.ts / "gpsd").read_bytes().decode()
    line = [ln for ln in text.splitlines() if ln.startswith("GPSD_OPTIONS=")]
    assert len(line) == 1, text
    value = shlex.split(line[0].split("=", 1)[1].rstrip("\r"))[0]
    assert shlex.split(value) == expected
    assert 'DEVICES="/dev/ttyACM0"' in text and 'USBAUTO="true"' in text


def test_time_source_preserves_the_operators_gpsd_options(tmp_path):
    # /etc/default/gpsd is the operator's: DEVICES names their receiver. Only `-n` is added --
    # gpsd otherwise waits for a client, and chrony is not one (it reads SHM), so without it
    # there are never any samples at all.
    r = _run(tmp_path, _ARGS)[0]
    got = (r.ts / "gpsd").read_text()
    assert 'DEVICES="/dev/ttyACM0"' in got and 'USBAUTO="true"' in got
    options = [line for line in got.splitlines() if line.startswith("GPSD_OPTIONS=")]
    assert len(options) == 1 and "-n" in options[0]


def test_time_source_sets_the_boot_floor_from_the_constant(tmp_path):
    # One constant, one rule. NEVER derived from the current clock: assert the emitted mtime is
    # the declared floor, not "today".
    import datetime as _dt

    from lhpc.core import deps
    r = _run(tmp_path, _ARGS)[0]
    stamp = _dt.date.fromtimestamp((r.ts / "clock-epoch").stat().st_mtime)
    assert stamp.isoformat() == deps.CLOCK_EPOCH_FLOOR


def test_no_time_source_installs_nothing_and_touches_nothing(tmp_path):
    r, _cfg, apt, _um = _run(tmp_path, [*_ARGS, "--no-time-source"])
    assert r.returncode == 0, r.stderr
    assert "chrony" not in apt and "gpsd" not in apt   # timesyncd is left in place
    assert (r.ts / "chrony.conf").read_text() == _STOCK_CHRONY_CONF
    assert (r.ts / "gpsd").read_text() == _STOCK_GPSD_DEFAULT
    assert not (r.ts / "10-lhpc-gps.conf").exists()
    assert not (r.ts / "clock-epoch").exists()


def test_nmea_source_skips_the_time_source_before_gpsd_is_installed(tmp_path):
    # gpsd must never claim a receiver an lhpc `nmea` source reads directly -- and gpsd leaves a
    # u-blox in UBX binary mode PERMANENTLY, so this cannot be undone by stopping the daemon.
    # The skip must therefore happen before the package is installed, not merely before it is
    # configured: Debian's USBAUTO means installing is enough to claim the device.
    r, _cfg, apt, _um = _run(tmp_path, _ARGS, lhpc_gps_source="nmea")
    assert r.returncode == 0, r.stderr
    assert "gpsd" not in apt and "chrony" not in apt
    assert (r.ts / "chrony.conf").read_text() == _STOCK_CHRONY_CONF
    assert "source = nmea" in r.stdout and "Switch [gps] source to gpsd" in r.stdout


@pytest.mark.parametrize("source", ["gpsd", None], ids=["configured-gpsd", "fresh-image"])
def test_gpsd_source_and_no_config_both_proceed(tmp_path, source):
    # `gpsd` is the documented majority choice, and a FRESH IMAGE has no config at all -- which
    # is precisely the case the auto-on requirement is about. Neither may be skipped.
    apt = _run(tmp_path, _ARGS, lhpc_gps_source=source)[2]
    assert "chrony" in apt and "gpsd" in apt, "time source was skipped"


@pytest.mark.needs_nonroot   # the premise is a 0o000 config, which root reads anyway
def test_unreadable_lhpc_config_fails_safe(tmp_path):
    # Uncertainty must fail SAFE, and safe here means NOT installing: a skipped box is one re-run
    # away from the feature, a UBX-locked receiver needs an external tool to recover.
    seeded = tmp_path / "seeded"
    seeded.mkdir()
    cfg = _run(seeded, _ARGS, lhpc_gps_source="gpsd")[0].runtime_root / "config" / "local.toml"

    unreadable = tmp_path / "unreadable"
    unreadable.mkdir()
    (unreadable / "runtime" / "config").mkdir(parents=True)
    target = unreadable / "runtime" / "config" / "local.toml"
    target.write_text(cfg.read_text())
    target.chmod(0o000)
    try:
        r, _c, apt, _u = _run(unreadable, _ARGS)
        assert "chrony" not in apt and "gpsd" not in apt
        assert "cannot be read" in r.stdout
    finally:
        target.chmod(0o644)


def test_a_restrictive_sources_file_keeps_its_mode_through_the_edit(tmp_path):
    """The rename replaces the inode, and the temp was created by a shell redirect, so it carries
    the UMASK rather than the original mode. Without an explicit copy a 0600 sources file would be
    silently WIDENED to 0644 on its way through the editor — which reads as a harmless
    best-effort step and is a permission change on a config file."""
    sd = tmp_path / "seedsources"
    sd.mkdir()
    r = _run(tmp_path, _ARGS)[0]
    restricted = r.ts / "sources.d" / "private.sources"
    restricted.write_text("server private.example iburst\n")
    restricted.chmod(0o600)
    r2 = _run(tmp_path, _ARGS)[0]
    assert r2.returncode == 0, r2.stderr
    # the file the harness seeded is edited in place by the SECOND run's loop
    still = r2.ts / "sources.d" / "private.sources"
    assert still.exists(), "the editor lost the sources file"
    assert stat.S_IMODE(still.stat().st_mode) == 0o600, "the editor widened the permissions"


def test_the_prefer_edit_preserves_mode_and_leaves_no_temp_behind(tmp_path):
    # The editor renames a temp over the target, because rename is ATOMIC: an interrupted write
    # then leaves the old file, never a chrony.conf that still parses but has lost its pool and
    # keyfile lines. (Truncate-and-write would be the other way round.) A rename changes the
    # inode, so mode and owner are copied across explicitly -- this pins that.
    # Seed the file the run EDITS at 0640; the harness rewrites its content in place (same inode),
    # so the mode survives into the run.
    conf = tmp_path / "ts" / "chrony.conf"
    conf.parent.mkdir()
    conf.write_text(_STOCK_CHRONY_CONF)
    conf.chmod(0o640)
    r = _run(tmp_path, _ARGS, chrony_conf=_STOCK_CHRONY_CONF)[0]
    assert r.returncode == 0, r.stderr
    edited = r.ts / "chrony.conf"
    assert "prefer" in edited.read_text()
    assert stat.S_IMODE(edited.stat().st_mode) == 0o640, "the edit changed the mode"
    assert not list(r.ts.glob("*.lhpc-new")), "a temp file survived the edit"
    assert not list((r.ts / "sources.d").glob("*.lhpc-new"))


def _simulated_pkgs(apt):
    """The package set of the ONE `apt-get install -s` the dry-run made, read from the fake apt
    log: the script prints no package list of its own (only the `Inst` lines apt returns, and the
    fake returns none), so the argv the simulation was given is the record."""
    sims = [ln.split() for ln in apt.splitlines() if ln.startswith("apt-get install -s ")]
    assert len(sims) == 1, apt
    pkgs, skip = set(), False
    for tok in sims[0][2:]:
        if skip:
            skip = False
        elif tok == "-o":
            skip = True
        elif not tok.startswith("-"):
            pkgs.add(tok)
    assert pkgs, "the dry-run simulated an empty package set"
    return pkgs

def test_the_dry_run_reflects_the_nmea_preflight(tmp_path):
    """The dry-run simulates the transaction a box would ACTUALLY get from the time source,
    because the NMEA pre-flight runs above the dry-run block and has already emptied $TIME_PKGS.

    This is pinned because it was nearly documented backwards: the plan assumed the dry-run ran
    first and therefore always over-reported, and the note written to say so was itself untrue.
    Observed on box E before it was believed (2026-09-14). The dry-run is still not a per-box
    delta — it resolves against an empty package database — but on THIS point it is accurate.
    """
    plain_root = tmp_path / "plain"
    plain_root.mkdir()
    plain = _run(plain_root, _ARGS + ["--dry-run"])
    nmea_root = tmp_path / "nmea"
    nmea_root.mkdir()
    nmea = _run(nmea_root, _ARGS + ["--dry-run"], lhpc_gps_source="nmea")
    assert {"chrony", "gpsd"} <= _simulated_pkgs(plain[2])
    assert "SKIPPED" in nmea[0].stdout and "nmea" in nmea[0].stdout
    # the simulated set must not name them once the pre-flight has spoken
    assert not {"chrony", "gpsd"} & _simulated_pkgs(nmea[2])


def test_the_documented_command_without_operator_user_still_honours_the_nmea_guard(tmp_path):
    """The README's command is `sudo bash bootstrap-deps.sh --spi-mode soft-cs` — NO
    --operator-user. The pre-flight keyed only on that flag, so the ordinary existing-box path
    had no ownership check at all and would install gpsd onto a direct-NMEA u-blox. The image
    build passes the flag explicitly and was safe, which is exactly why every test here missed it:
    they all pass --operator-user too.

    The operator is now resolved the same way the script resolves it further down: explicit flag,
    else SUDO_USER.
    """
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip"], lhpc_gps_source="nmea")
    assert r.returncode == 0, r.stderr
    assert "SKIPPED" in r.stdout and "nmea" in r.stdout
    assert "chrony" not in apt and "gpsd" not in apt


@pytest.mark.parametrize("record", ["web-unit", "path-link"])
def test_nmea_guard_finds_a_non_default_target_without_the_env(tmp_path, record):
    """`sudo` drops LHPC_RUNTIME_ROOT, and a box installed with `install.sh --target <elsewhere>`
    has no config under ~/loraham-pi-control. The pre-flight must still find that root — from the
    operator's web unit, else the `lhpc` link on their PATH — and keep gpsd off a receiver the
    `nmea` source reads directly."""
    from lhpc.core import updater_units
    home, alt = tmp_path / "home", tmp_path / "alt-root"
    (alt / "config").mkdir(parents=True)
    (alt / "config" / "local.toml").write_text('[gps]\nsource = "nmea"\n')
    if record == "web-unit":
        unit = home / ".config" / "systemd" / "user" / "lhpc-web.service"
        unit.parent.mkdir(parents=True)
        unit.write_text(updater_units.render("lhpc-web.service", str(alt),
                                             f"{alt}/src/loraham-pi-control", f"{alt}/venv/lhpc"))
    else:
        (home / ".local" / "bin").mkdir(parents=True)
        (home / ".local" / "bin" / "lhpc").symlink_to(alt / "venv" / "lhpc" / "bin" / "lhpc")
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip"], runtime_root_env=False,
                             operator_home=home)
    assert r.returncode == 0, r.stderr
    assert "SKIPPED" in r.stdout and "nmea" in r.stdout
    assert "chrony" not in apt and "gpsd" not in apt


def test_a_root_login_with_no_sudo_user_installs_nothing_at_all(tmp_path):
    """The other end of the same concern: a true root login (no --operator-user, no SUDO_USER)
    cannot identify an operator, so it cannot locate an lhpc config either and direct NMEA could
    not be ruled out. It turns out the script already refuses the whole run here, before any apt
    transaction — a stronger outcome than the time-source skip, and the reason the pre-flight's
    own "could not determine the operator" branch is a belt-and-braces path rather than the
    primary defence. Asserted as it actually behaves, not as the guard was designed to behave.
    """
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip"], sudo_user=None)
    assert r.returncode != 0
    assert "operator" in r.stderr.lower()
    assert apt == "", "packages were installed despite refusing the run"


def test_the_chrony_dropin_has_no_trailing_comments(tmp_path):
    """chrony honours a comment character ONLY as the first non-space character of a line
    (`cmdparse.c`: `if (first && strchr("!;#%", *p)) break;`). A trailing comment is parsed as
    extra arguments, and chronyd exits:

        Fatal error : Too many arguments for makestep directive

    This shipped. It was caught on box E only because the service was checked after install —
    the drop-in was written, the `prefer` edit was correct, the script reported success, and
    chronyd was dead. With systemd-timesyncd already removed by the same run, the box had NO
    time daemon at all, which is strictly worse than before the feature.

    Asserted on the rendered text rather than on a running chronyd, because the suite cannot
    install chrony — but the shape of the bug is fully determined by this property.
    """
    from lhpc.core import deps
    offenders = [ln for ln in deps.chrony_dropin_text().splitlines()
                 if ln.strip() and not ln.lstrip().startswith("#") and "#" in ln]
    assert not offenders, f"trailing comment on a directive line: {offenders}"
    # and the directives themselves must still be there
    body = [ln for ln in deps.chrony_dropin_text().splitlines()
            if ln.strip() and not ln.lstrip().startswith("#")]
    assert "refclock SHM 0 refid GPS delay 1.0 precision 0.1 poll 2" in body
    assert "makestep 1.0 -1" in body and "rtcsync" in body


def test_a_refused_chrony_start_is_reported_as_an_error_not_an_all_clear(tmp_path):
    """How the fatal drop-in bug survived a complete install on box E.

    The restart was best-effort (correctly — the image build has no running systemd), but its
    message said "no action is needed on a box about to reboot" for BOTH reasons. On a box with a
    live systemd, a refused start means chronyd rejected the configuration, and because the same
    run already removed systemd-timesyncd the box has NO time daemon. Reporting that as benign is
    worse than silence: it is a false all-clear.

    The two cases now diverge on /run/systemd/system, and the real-systemd branch goes to stderr
    and says what was lost and how to see why.
    """
    r = _run(tmp_path, _ARGS, systemctl_fail="chrony")[0]
    combined = r.stdout + r.stderr
    assert "NO time daemon" in combined
    assert "systemctl status chrony" in combined
    assert "no action is needed" not in combined
    # And the CALLER learns it. This assertion used to expect 0 — "best effort" had been taken to
    # mean the whole bootstrap still reports success, so automation running it (including the
    # image build) saw a green run over a box whose timesyncd had been replaced by a chrony that
    # would not start. Exit 11 is distinct from every other refusal this script makes.
    assert r.returncode == 11, r.stderr


def test_a_refused_chrony_start_without_systemd_stays_best_effort(tmp_path):
    """The container/image-build branch: no running systemd, so activation is genuinely not
    possible. It prints a NOTE (stdout) and never fails the setup."""
    r = _run(tmp_path, _ARGS, systemctl_fail="chrony", systemd_running=False)[0]
    assert "NOTE: no running systemd" in r.stdout
    assert "NO time daemon" not in r.stdout + r.stderr
    assert r.returncode == 0, r.stderr


def test_the_unprivileged_dry_run_still_simulates_the_time_source(tmp_path):
    """The documented dry-run shape is a PLAIN USER with no --operator-user and no SUDO_USER.
    The "could not determine the operator" skip then fired and emptied $TIME_PKGS, so the
    closure gate stopped covering the two packages this feature makes default — the exact thing
    it exists to check. A dry run mutates nothing, so there is no receiver to lose: it must not
    suppress. A config that POSITIVELY says nmea still does, so the simulation matches what a
    real run on that box would do.
    """
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip", "--dry-run"],
                             sudo_user=None, runtime_root_env=False)
    assert r.returncode == 0, r.stderr
    assert {"chrony", "gpsd"} <= _simulated_pkgs(apt), \
        "the dry-run suppressed the very packages the closure gate exists to check"


def test_a_dry_run_on_an_nmea_box_still_suppresses_the_time_source(tmp_path):
    r, _cfg, apt, _um = _run(tmp_path, ["--spi-mode", "skip", "--dry-run"],
                             sudo_user=None, lhpc_gps_source="nmea")
    assert r.returncode == 0, r.stderr
    assert "SKIPPED" in r.stdout and "nmea" in r.stdout
    assert not {"chrony", "gpsd"} & _simulated_pkgs(apt)


def test_an_unestablishable_promise_fails_the_time_source_setup(tmp_path):
    """On a box that CAN run daemons, "chrony disciplines the clock" must not be printed over a
    chrony that refused to start. Previously the nested shell swallowed it and the caller
    announced success regardless — the same false all-clear the live matrix caught, one level up.
    The container branch stays best-effort: there, activation is genuinely impossible.
    """
    r = _run(tmp_path, _ARGS, systemctl_fail="chrony")[0]
    combined = r.stdout + r.stderr
    assert "did NOT complete" in combined
    assert "time source: chrony disciplines the clock" not in combined


def test_with_gps_cannot_install_gpsd_onto_an_nmea_box(tmp_path):
    """`--with-gps` used to install gpsd from its own block, independently of the pre-flight that
    asks whether lhpc reads the receiver directly. So a direct-NMEA u-blox could still be taken by
    a historical command line — the documentation said the flag was a no-op while the generated
    script demonstrably still installed the package. One installer means one ownership boundary.
    """
    r, _cfg, apt, _um = _run(tmp_path, [*_ARGS, "--with-gps"], lhpc_gps_source="nmea")
    assert r.returncode == 0, r.stderr
    assert "gpsd" not in apt, "--with-gps installed gpsd onto an NMEA-owned receiver"
    assert "SKIPPED" in r.stdout


def test_no_time_source_with_with_gps_installs_neither(tmp_path):
    """`--no-time-source` promises no chrony and no gpsd. The old `--with-gps` block installed
    gpsd anyway, so the two flags together broke that promise outright."""
    r, _cfg, apt, _um = _run(tmp_path, [*_ARGS, "--no-time-source", "--with-gps"])
    assert r.returncode == 0, r.stderr
    assert "gpsd" not in apt and "chrony" not in apt
    assert "gpsd is not installed by this run" in r.stdout


def test_with_gps_alone_still_yields_gpsd_via_the_default_scope(tmp_path):
    """The flag is a no-op, not a prohibition: an ordinary box passing it still ends up with gpsd,
    because the default-on time-source scope installs it. Old command lines keep working."""
    r, _cfg, apt, _um = _run(tmp_path, [*_ARGS, "--with-gps"])
    assert "gpsd" in apt and "chrony" in apt


def test_a_failed_setup_publishes_no_completion_witness(tmp_path):
    """/usr/lib/clock-epoch doubles as the witness that the setup COMPLETED — the dependency panel
    treats drop-in + clock-epoch as "done" and hides the repair copybox.

    It used to be written beside the other files, i.e. BEFORE the daemons were started and before
    the TS_FAILED verdict. So a run that failed exactly as designed — printing INCOMPLETE and
    exiting nonzero — still left both files behind, and the next page load reported satisfied. The
    witness is now published only after the verdict passes, which makes it mean what the panel
    assumes it means.

    Asserted by EXECUTION, with a real failure injected, because the previous regression only
    proved "drop-in alone is false / both files are true" and never checked that a failing run can
    actually reach the both-files state.
    """
    r = _run(tmp_path, _ARGS, systemctl_fail="chrony")[0]
    combined = r.stdout + r.stderr
    assert "INCOMPLETE" in combined or "did NOT complete" in combined
    assert (r.ts / "10-lhpc-gps.conf").exists(), "the drop-in should still have been written"
    assert not (r.ts / "clock-epoch").exists(), \
        "a failed setup published the completion witness; the panel will hide the repair"


def test_a_successful_setup_does_publish_the_witness(tmp_path):
    # The other half: the witness must actually appear when nothing failed, or the panel would
    # never show the feature as installed.
    r = _run(tmp_path, _ARGS)[0]
    assert r.returncode == 0, r.stderr
    assert (r.ts / "10-lhpc-gps.conf").exists() and (r.ts / "clock-epoch").exists()


# --- W18-1 (W226): the USB setup step (udev rule + plugdev; no module blacklist), opt-out --no-usb-setup ------

_USB_RULE = "usbroot/etc/udev/rules.d/90-lhpc-usb-radio.rules"


def _udevadm(tmp_path):
    log = tmp_path / "udevadm.log"
    return log.read_text().splitlines() if log.exists() else []


def test_usb_setup_writes_the_rule_reloads_udev_and_grants_plugdev(tmp_path):
    from lhpc.core import radio_models, usb_access
    r, _cfg, _apt, um = _run(tmp_path, ["--spi-mode", "skip"])
    assert r.returncode == 0, r.stderr
    assert (tmp_path / _USB_RULE).read_text() == usb_access.udev_rules_text(radio_models.load())
    assert _udevadm(tmp_path) == ["udevadm control --reload-rules", "udevadm trigger --subsystem-match=usb --action=add"]
    assert f"usermod -aG plugdev {_USER}" in um.splitlines()
    assert not list((tmp_path / "usbroot").rglob("*modprobe*"))


def test_usb_setup_opt_out_writes_nothing_and_grants_nothing(tmp_path):
    r, _cfg, _apt, um = _run(tmp_path, ["--spi-mode", "skip", "--no-usb-setup"])
    assert r.returncode == 0, r.stderr
    assert not (tmp_path / _USB_RULE).exists()
    assert _udevadm(tmp_path) == []
    assert f"usermod -aG plugdev {_USER}" not in um.splitlines()
    assert "USB setup: skipped (--no-usb-setup)" in r.stdout


def test_usb_setup_on_an_image_build_writes_the_rule_without_udevadm(tmp_path):
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], systemd_running=False)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / _USB_RULE).is_file()
    assert _udevadm(tmp_path) == []


def test_usb_setup_in_a_booted_image_build_without_udevd_runs_no_udevadm(tmp_path):
    """red-before (96669e2c, image build v0.14.0): the image build boots its chroot (systemd-nspawn --boot), so systemd
    runs but no udevd does; `udevadm control --reload-rules` failed there and the bootstrap exited 13."""
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], udev_running=False,
                              extra_env={"FAKE_UDEVADM_FAIL": "1"})       # as there: udevadm reaches no udevd
    assert r.returncode == 0, r.stderr
    assert (tmp_path / _USB_RULE).is_file()
    assert _udevadm(tmp_path) == []
    assert "[usb-setup] no running udev (an image build): udev reads the rule at the first boot." in r.stdout


def test_usb_setup_a_failing_udevadm_exits_13(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_UDEVADM_FAIL", "1")
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"])
    assert r.returncode == 13
    assert "udevadm control --reload-rules failed" in r.stderr


def test_usb_setup_runs_with_its_seams_unset_and_writes_etc_udev(tmp_path):
    """The real call sets neither LHPC_USB_ROOT nor SYSTEMD_RUNDIR: the outer script must default both (under
    set -u an unset one aborts the run). The fake mktemp/mv catch the /etc/udev/rules.d write into tmp_path."""
    from lhpc.core import radio_models, usb_access
    r, _cfg, _apt, _um = _run(tmp_path, ["--spi-mode", "skip"], usb_seams=False)
    assert r.returncode == 0, r.stderr
    assert "unbound variable" not in r.stderr
    assert (tmp_path / "etc-udev" / "90-lhpc-usb-radio.rules").read_text() == \
        usb_access.udev_rules_text(radio_models.load())
    moved = (tmp_path / "etc-udev.log").read_text().splitlines()
    assert [ln.split()[-1] for ln in moved if ln.split()[0] == "mv"] == ["/etc/udev/rules.d/90-lhpc-usb-radio.rules"]


# --- bounded service calls (BOOTSTRAP-RETRY-TABLES-v5): the helper and L1 ---------------------------
# Fast bounds for every case: one second per pause and read, so a retried call costs seconds, not minutes.
_FAST = {"SVC_RETRY_PAUSE_S": "1", "SVC_READ_BOUND_S": "2", "SVC_CALL_BOUND_S": "2", "SVC_KILL_GRACE_S": "1"}


def _plan(tmp_path, *steps):
    """The fake systemctl's answers to the unfiltered `list-unit-files` calls, in order (ok when exhausted)."""
    p = tmp_path / "systemctl.plan"
    p.write_text("".join(s + "\n" for s in steps))
    return p


def _calls(plan):
    log = plan.with_name(plan.name + ".log")
    return log.read_text().splitlines() if log.exists() else []


@pytest.mark.slow                   # timed wait (CPU share 0.42 of 1.71 s serial)
def test_a_timed_out_unit_file_listing_is_retried_and_the_run_goes_on(tmp_path):
    # Row 10 (L1, T): the listing is idempotent, so a "Connection timed out" is retried after the pause.
    plan = _plan(tmp_path, "timeout")
    r, _, apt, _ = _run(tmp_path, _swaparg(), extra_env={**_FAST, "FAKE_SYSTEMCTL_PLAN": str(plan)})
    assert r.returncode == 0, r.stderr
    assert _calls(plan)[:2] == ["list-unit-files timeout", "list-unit-files ok"]
    assert "Connection timed out" in r.stderr and "apt-get install" in apt


@pytest.mark.slow                   # timed wait (CPU share 0.05 of 2.10 s serial)
def test_a_listing_that_keeps_timing_out_fails_closed_after_the_last_attempt(tmp_path):
    # Row 10 (L1, T, every attempt used): exit 8 as today, the system untouched, the attempts named.
    plan = _plan(tmp_path, "timeout", "timeout", "timeout")
    r, _, apt, _ = _run(tmp_path, _swaparg(), extra_env={**_FAST, "SVC_RETRIES": "3", "FAKE_SYSTEMCTL_PLAN": str(plan)})
    assert r.returncode == 8, r.stderr
    assert "no answer in 3 attempt(s)" in r.stderr and "Connection timed out" in r.stderr
    assert _calls(plan) == ["list-unit-files timeout"] * 3
    assert "apt-get install" not in apt


def test_a_refused_listing_fails_at_once_without_a_retry(tmp_path):
    # Row 11 (L1, O or B): a refusal is not a latency: one attempt, exit 8, untouched.
    plan = _plan(tmp_path, "deny")
    r, _, apt, _ = _run(tmp_path, _swaparg(), extra_env={**_FAST, "FAKE_SYSTEMCTL_PLAN": str(plan)})
    assert r.returncode == 8 and _calls(plan) == ["list-unit-files deny"], r.stderr
    assert "cannot inspect systemd unit files" in r.stderr and "apt-get install" not in apt


@pytest.mark.slow                   # timed wait (CPU share 0.02 of 5.08 s serial)
def test_a_listing_that_never_answers_is_ended_by_the_outer_bound(tmp_path):
    # Row 6 / 23 (H): `timeout` ends each attempt (124), counted as a timed-out attempt; the last one fails closed.
    plan = _plan(tmp_path, "hang", "hang")
    r, _, apt, _ = _run(tmp_path, _swaparg(), extra_env={**_FAST, "SVC_RETRIES": "2", "FAKE_SYSTEMCTL_PLAN": str(plan)})
    assert r.returncode == 8, r.stderr
    assert "no answer in 2 attempt(s)" in r.stderr and "no answer within 2 s" in r.stderr
    assert "apt-get install" not in apt


@pytest.mark.slow                   # timed wait (CPU share 0.03 of 2.06 s serial)
def test_the_run_bound_stops_further_service_calls(tmp_path):
    # Row 24: the per-run bound accumulates measured call durations; reached = fail closed (exit 8 at L1).
    plan = _plan(tmp_path, "hang")
    r, _, apt, _ = _run(tmp_path, _swaparg(), extra_env={**_FAST, "SVC_SCRIPT_BOUND_S": "1",
                                                         "FAKE_SYSTEMCTL_PLAN": str(plan)})
    assert r.returncode == 8, r.stderr
    assert "bound for service calls (1 s) is reached" in r.stderr and _calls(plan) == ["list-unit-files hang"]
    assert "apt-get install" not in apt


@pytest.mark.parametrize("name, value", [("SVC_RETRIES", "0"), ("SVC_RETRIES", "x"), ("SVC_CALL_BOUND_S", ""),
                                         ("SVC_READ_BOUND_S", "1234567"), ("SVC_RETRY_PAUSE_S", "-1"),
                                         ("SVC_SCRIPT_BOUND_S", "１")])
def test_a_bad_bound_override_is_a_usage_error_before_any_change(tmp_path, name, value):
    # Section 2: an override that is not 1 to 6 ASCII digits, at least 1, is exit 2, the system untouched.
    r, _, apt, _ = _run(tmp_path, _swaparg(), extra_env={name: value})
    assert r.returncode == 2, (r.returncode, r.stderr)
    assert f"{name} must be 1 to 6 ASCII digits" in r.stderr and "apt-get" not in apt


def test_a_bad_override_does_not_reach_a_dry_run(tmp_path):
    # Section 2: the checks run after --dry-run has been decided; a dry run never gains exit 2 or 12 from them.
    r, _, _, _ = _run(tmp_path, ["--dry-run"], extra_env={"SVC_RETRIES": "0", "SVC_UPTIME": str(tmp_path / "none")})
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("content", [None, "", "x 1\n", "12.3.4 0\n", ".5 0\n"])
def test_an_unreadable_or_malformed_clock_is_exit_12_before_any_change(tmp_path, content):
    # Rows 23-24: the bounds' clock is checked once at the top; a missing or malformed one is the helper's plumbing.
    up = tmp_path / "uptime"
    if content is not None:
        up.write_text(content)
    r, _, apt, _ = _run(tmp_path, _swaparg(), extra_env={"SVC_UPTIME": str(up)})
    assert r.returncode == 12, (r.returncode, r.stderr)
    assert "systemctl calls cannot run" in r.stderr and "apt-get" not in apt


@pytest.mark.parametrize("status", [125, 126, 127])
def test_timeout_failing_itself_is_exit_12_not_a_refusal(tmp_path, status):
    # Row 23: 125 (timeout failed) and 126/127 (cannot run) after the presence checks are the helper's own plumbing.
    fb = tmp_path / "tbin"; fb.mkdir()
    (fb / "timeout").write_text(f"#!/bin/sh\nexit {status}\n"); (fb / "timeout").chmod(0o755)
    r, _, apt, _ = _run(tmp_path, _swaparg(), extra_env={"PATH": f"{fb}:{tmp_path / 'fb'}:/usr/bin:/bin"})
    assert r.returncode == 12, (r.returncode, r.stderr)
    assert "a systemctl call could not be run" in r.stderr and "apt-get" not in apt



# --- bounded service calls, the unit-state reads (BOOTSTRAP-RETRY-TABLES-v5 rows 1-5, 8, 12-17, 30) ---------------
# The nginx check after the apt install and the packaged-meshtasticd step, on the fake systemctl of box H's measured
# answers, one plan line per scripted call (see _FAKE_SYSTEMCTL_STATE).

def _units_run(tmp_path, plan_lines, units="nginx.service", **env):
    plan = tmp_path / "systemctl.script"
    plan.write_text("".join(x + "\n" for x in plan_lines))
    r, _, apt, _ = _run(tmp_path, ["--spi-mode", "soft-cs"], systemctl_units=units,
                        extra_env={**_FAST, "FAKE_SYSTEMCTL_SCRIPT": str(plan), **env})
    log = plan.with_name(plan.name + ".log")
    return r, (log.read_text().splitlines() if log.exists() else [])


@pytest.mark.slow                   # timed wait (CPU share 0.43 of 1.73 s serial)
def test_row1_a_timed_out_disable_is_called_again_after_the_state_read(tmp_path):
    r, log = _units_run(tmp_path, ["disable timeout"])
    assert r.returncode == 0, r.stderr
    assert log == ["disable timeout"] and "disabled the system nginx.service" in r.stdout


@pytest.mark.slow                   # timed wait (CPU share 0.20 of 1.23 s serial)
def test_row2_a_disable_that_keeps_timing_out_fails_8_naming_the_calls(tmp_path):
    r, _log = _units_run(tmp_path, ["disable timeout"] * 2, SVC_RETRIES="2")
    assert r.returncode == 8
    assert "no answer after 2 call(s)" in r.stderr and "Connection timed out" in r.stderr


def test_row3_a_refused_disable_fails_8_at_once(tmp_path):
    r, log = _units_run(tmp_path, ["disable deny", "disable deny"])
    assert r.returncode == 8 and log == ["disable deny"]
    assert "could not stop/disable the system nginx.service (Failed to disable unit: Access denied)" in r.stderr


@pytest.mark.slow                   # timed wait (CPU share 0.45 of 1.79 s serial)
def test_row4_a_timed_out_disable_that_took_effect_is_confirmed_by_the_read(tmp_path):
    r, log = _units_run(tmp_path, ["disable took"])
    assert r.returncode == 0, r.stderr
    assert log == ["disable took"] and "nginx.service is disabled and stopped" in r.stdout


@pytest.mark.slow                   # timed wait (CPU share 0.44 of 1.76 s serial)
def test_row5_a_half_done_disable_is_called_again(tmp_path):
    r, log = _units_run(tmp_path, ["disable half"])
    assert r.returncode == 0, r.stderr
    assert log == ["disable half"] and "disabled the system nginx.service" in r.stdout


def test_row8_a_unit_that_vanished_is_absent_only_on_a_fresh_listing(tmp_path):
    r, log = _units_run(tmp_path, ["list ok", "show value::inactive", "list absent"])
    assert r.returncode == 0, r.stderr
    assert log == ["list ok", "show value::inactive", "list absent"]
    assert "no system nginx.service present — nothing to disable" in r.stdout


@pytest.mark.parametrize("step", ["deny", "empty", "timeout"])
@pytest.mark.slow                   # timed wait (CPU share 0.11 of 2.24 s serial)
def test_row12_13_a_listing_that_fails_or_answers_nothing_is_not_absent(tmp_path, step):
    r, _log = _units_run(tmp_path, [f"list {step}"] * 3, SVC_RETRIES="3")
    assert r.returncode == 8, r.stdout + r.stderr
    assert "could not inspect systemd unit files" in r.stderr


@pytest.mark.slow                   # timed wait (CPU share 0.48 of 1.89 s serial)
def test_row12_a_timed_out_listing_is_retried(tmp_path):
    r, log = _units_run(tmp_path, ["list timeout"])
    assert r.returncode == 0, r.stderr
    assert log == ["list timeout"] and "disabled the system nginx.service" in r.stdout


def test_row14_an_absent_unit_is_nothing_to_disable(tmp_path):
    r, _log = _units_run(tmp_path, [], units="")
    assert r.returncode == 0, r.stderr
    assert "no system nginx.service present — nothing to disable" in r.stdout


@pytest.mark.parametrize("step", ["timeout", "deny", "empty"])
@pytest.mark.slow                   # timed wait (CPU share 0.11 of 1.26 s serial)
def test_row15_a_state_read_that_fails_is_never_already_disabled(tmp_path, step):
    r, _log = _units_run(tmp_path, [f"show {step}"] * 2, SVC_RETRIES="2")
    assert r.returncode == 8, r.stdout + r.stderr
    assert "cannot confirm the state of nginx.service" in r.stderr and "already disabled" not in r.stdout


@pytest.mark.parametrize("value, rc, said", [
    ("masked:inactive", 0, "already disabled — nothing to change"),
    ("masked-runtime:failed", 0, "already disabled — nothing to change"),
    ("enabled-runtime:inactive", 0, "disabled the system nginx.service"),
    ("linked:active", 0, "disabled the system nginx.service"),
    ("disabled:active", 0, "disabled the system nginx.service"),
    # timed wait (CPU share 0.22 of 1.25-1.26 s serial); the five above: share 1.01-1.02, < 1 s
    pytest.param("static:active", 8, "cannot confirm the state of nginx.service",
                 marks=pytest.mark.slow),
    pytest.param("bad:inactive", 8, "cannot confirm the state of nginx.service",
                 marks=pytest.mark.slow),
    pytest.param("enabled:frobbing", 8, "cannot confirm the state of nginx.service",
                 marks=pytest.mark.slow),
])
def test_row16_each_state_value_decides_by_its_set(tmp_path, value, rc, said):
    r, _log = _units_run(tmp_path, [f"show value:{value}"] * 2, SVC_RETRIES="2")
    assert r.returncode == rc, r.stdout + r.stderr
    assert said in r.stdout + r.stderr


@pytest.mark.parametrize("busy", ["activating", "deactivating"])
@pytest.mark.slow                   # timed wait (CPU share 0.41 of 1.83 s serial)
def test_row16_a_job_in_flight_is_read_again(tmp_path, busy):
    r, log = _units_run(tmp_path, [f"show value:enabled:{busy}"])
    assert r.returncode == 0, r.stderr
    assert log == [f"show value:enabled:{busy}"] and "disabled the system nginx.service" in r.stdout


def test_row17_disabled_and_inactive_is_nothing_to_change(tmp_path):
    r, log = _units_run(tmp_path, ["show value:disabled:inactive"])
    assert r.returncode == 0 and log == ["show value:disabled:inactive"]
    assert "already disabled — nothing to change" in r.stdout


def test_row30_the_helpers_plumbing_on_nginx_is_exit_12_at_once(tmp_path):
    r, _log = _units_run(tmp_path, ["show plumb"])
    assert r.returncode == 12
    assert "systemctl calls cannot run" in r.stderr and "nginx.service" in r.stderr


def test_row30_the_helpers_plumbing_on_meshtasticd_is_deferred_to_exit_12(tmp_path):
    r, _log = _units_run(tmp_path, ["show@meshtasticd.service plumb"], units="nginx.service meshtasticd.service")
    assert r.returncode == 12
    assert "could not run for meshtasticd (exit 12 at the end)" in r.stderr
    assert "systemctl calls could not run (see above)" in r.stderr.rstrip().splitlines()[-1]


@pytest.mark.slow                   # timed wait (CPU share 0.49 of 1.90 s serial)
def test_row9_the_meshtasticd_disable_keeps_its_deferred_exit_9(tmp_path):
    r, log = _units_run(tmp_path, ["disable ok", "disable timeout", "disable timeout"],
                        units="nginx.service meshtasticd.service", SVC_RETRIES="2")
    assert r.returncode == 9, r.stdout + r.stderr
    assert log == ["disable ok", "disable timeout", "disable timeout"]
    assert "could not stop/disable the OS-packaged meshtasticd" in r.stderr


def test_row13_absent_needs_the_unfiltered_listing_in_the_same_step(tmp_path):
    # L1's listing answers, the presence check's own unfiltered listing is refused: the unit's "rc 1, nothing" alone
    # is not absent, the check is UNKNOWN and the run stops (8) before it can skip a disable.
    plan = _plan(tmp_path, "ok", "deny")
    r, _, _apt, _ = _run(tmp_path, ["--spi-mode", "soft-cs"], systemctl_units="",
                         extra_env={**_FAST, "FAKE_SYSTEMCTL_PLAN": str(plan)})
    assert r.returncode == 8, r.stdout + r.stderr
    assert _calls(plan)[:2] == ["list-unit-files ok", "list-unit-files deny"]
    assert "could not inspect systemd unit files" in r.stderr



# --- bounded service calls, the time-source block (rows 18-20, 28): the `sh -s` child, its marker, the parent ------

def _ts_run(tmp_path, plan_lines, **kw):
    env = kw.pop("env", {})
    return _units_run(tmp_path, plan_lines, units="", **env, **kw)


@pytest.mark.slow                   # timed wait (CPU share 0.39 of 1.65 s serial)
def test_row18_a_timed_out_enable_is_called_again(tmp_path):
    r, log = _ts_run(tmp_path, ["enable timeout", "enable ok"])
    assert r.returncode == 0, r.stderr
    assert log == ["enable timeout", "enable ok"] and "NOTE: enable gpsd" not in r.stdout


def test_row18_a_refused_enable_is_a_note_and_the_restart_decides(tmp_path):
    r, log = _ts_run(tmp_path, ["enable deny"])
    assert r.returncode == 0, r.stderr
    assert "NOTE: enable gpsd: Failed to enable unit: Access denied; the restart below decides." in r.stdout


def test_row18_28_the_helpers_plumbing_in_the_child_is_exit_12_at_the_end(tmp_path):
    r, _log = _ts_run(tmp_path, ["enable plumb"])
    assert r.returncode == 12, r.stdout + r.stderr
    assert "cannot run: systemctl enable gpsd" in r.stderr
    assert "could not run in the time-source step (exit 12 at the end)" in r.stderr
    assert "time source setup did NOT complete" not in r.stderr          # 12 never folds into the time source's 11


@pytest.mark.slow                   # timed wait (CPU share 0.41 of 1.69 s serial)
def test_row19_a_timed_out_restart_that_moved_past_the_baseline_is_done(tmp_path):
    r, log = _ts_run(tmp_path, ["show@gpsd.service value:100:active", "restart@gpsd.service timeout",
                                "show@gpsd.service value:200:active", "restart@gpsd.service deny"])
    assert r.returncode == 0, r.stderr
    assert log == ["show@gpsd.service value:100:active", "restart@gpsd.service timeout",
                   "show@gpsd.service value:200:active"]                  # done: no second call (the deny stays)


@pytest.mark.slow                   # timed wait (CPU share 0.42 of 1.71 s serial)
def test_row19_an_unmoved_timestamp_is_called_again(tmp_path):
    r, log = _ts_run(tmp_path, ["show@gpsd.service value:100:active", "restart@gpsd.service timeout",
                                "show@gpsd.service value:100:active", "restart@gpsd.service ok"])
    assert r.returncode == 0, r.stderr
    assert log[-1] == "restart@gpsd.service ok"


@pytest.mark.slow                   # timed wait (CPU share 0.47 of 1.86 s serial)
def test_row19_an_unknown_baseline_never_counts_as_moved(tmp_path):
    # after the timeout an active, "moved" state is on offer: with no accepted baseline it is never read as done; it
    # becomes the baseline, and the unit, not in a transition, is called again
    r, log = _ts_run(tmp_path, ["show@gpsd.service timeout", "restart@gpsd.service timeout",
                                "show@gpsd.service value:200:active", "restart@gpsd.service ok"])
    assert r.returncode == 0, r.stderr
    assert log == ["show@gpsd.service timeout", "restart@gpsd.service timeout", "show@gpsd.service value:200:active",
                   "restart@gpsd.service ok"]


@pytest.mark.slow                   # timed wait (CPU share 0.26 of 2.70 s serial)
def test_r18_b1_a_restart_in_progress_is_never_restarted_again(tmp_path):
    # G2-0.14.0-R18v3 B1: the start outlasts the call bound; the read after the timeout says activating, so no second
    # restart interrupts it (the deny would fail the step); the next read proves it done
    r, log = _ts_run(tmp_path, ["show@gpsd.service value:100:active", "restart@gpsd.service timeout",
                                "show@gpsd.service value:100:activating", "restart@gpsd.service deny",
                                "show@gpsd.service value:200:active"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert log == ["show@gpsd.service value:100:active", "restart@gpsd.service timeout",
                   "show@gpsd.service value:100:activating", "show@gpsd.service value:200:active"]


@pytest.mark.slow                   # timed wait (CPU share 0.21 of 3.77 s serial)
def test_r18_b1_an_unknown_baseline_still_reads_before_a_retry(tmp_path):
    # G2-0.14.0-R18v3 B1: the baseline read failed; the reads after the timeout are still made: an unknown state and a
    # transition withhold the call, the first accepted read becomes the baseline, and the move past it proves done
    r, log = _ts_run(tmp_path, ["show@gpsd.service timeout", "restart@gpsd.service timeout",
                                "show@gpsd.service timeout", "restart@gpsd.service deny",
                                "show@gpsd.service value:100:deactivating", "show@gpsd.service value:200:active"])
    assert r.returncode == 0, r.stdout + r.stderr
    assert log == ["show@gpsd.service timeout", "restart@gpsd.service timeout", "show@gpsd.service timeout",
                   "show@gpsd.service value:100:deactivating", "show@gpsd.service value:200:active"]


def test_r18_note_a_lost_stderr_read_stays_exit_12_never_a_refusal(tmp_path):
    # G2-0.14.0-R18v3 NOTE (deps.py:420): the child's stderr read fails after a "Connection timed out" answer; that is
    # the helper's plumbing (12), never "chrony REFUSED" (11). The fake tail fails only on that answer.
    fb = tmp_path / "tbin"
    fb.mkdir()
    (fb / "tail").write_text('#!/bin/sh\nfor f; do :; done\n'
                             'case "$(cat "$f" 2>/dev/null)" in *"restart unit: Connection timed out"*) exit 1 ;; esac\n'
                             'exec /usr/bin/tail "$@"\n')
    (fb / "tail").chmod(0o755)
    r, _log = _ts_run(tmp_path, ["restart@chrony.service timeout"],
                      env={"PATH": f"{fb}:{tmp_path / 'fb'}:/usr/bin:/bin"})
    assert r.returncode == 12, r.stdout + r.stderr
    assert "could not run in the time-source step (exit 12 at the end)" in r.stderr and "REFUSED" not in r.stderr


@pytest.mark.slow                   # timed wait (CPU share 0.41 of 1.70 s serial)
def test_row19_a_restart_that_keeps_timing_out_fails_the_time_source(tmp_path):
    r, _log = _ts_run(tmp_path, ["show@gpsd.service value:100:active", "restart@gpsd.service timeout"] * 2
                      + ["show@gpsd.service value:100:active"], env={"SVC_RETRIES": "2"})
    assert r.returncode == 11, r.stdout + r.stderr
    assert "systemd gave no answer to restart gpsd after 2 call(s)" in r.stderr


@pytest.mark.slow                   # timed wait (CPU share 0.45 of 1.79 s serial)
def test_row20_a_chrony_timeout_is_no_answer_never_refused(tmp_path):
    r, _log = _ts_run(tmp_path, ["show@chrony.service value:100:active", "restart@chrony.service timeout"] * 2
                      + ["show@chrony.service value:100:active"], env={"SVC_RETRIES": "2"})
    assert r.returncode == 11, r.stdout + r.stderr
    assert "systemd gave no answer to restart chrony after 2 call(s)" in r.stderr and "REFUSED" not in r.stderr


def test_row28_plumbing_and_a_failed_time_source_report_both(tmp_path):
    # the marker says plumb + failed: the parent sets BOOTSTRAP_FAILED too, so 11 (reported first) is not hidden
    r, _log = _ts_run(tmp_path, ["restart@gpsd.service plumb", "restart@chrony.service deny"])
    assert r.returncode == 11, r.stdout + r.stderr
    assert "could not run in the time-source step (exit 12 at the end)" in r.stderr
    assert "chrony REFUSED to start" in r.stderr


# ---- DEC-W55 and G1-C8: a retry never adds load; the run's bound stops every further call; no pause after the last --

@pytest.mark.slow                   # timed wait (CPU share 0.45 of 1.79 s serial)
def test_dec_w55_a_half_done_disable_is_finished_by_a_stop_that_queues_no_reload(tmp_path):
    # lane run 11: each `disable` makes PID 1 reload (~29 s under TCG); the retry of a disable that took effect must not
    # queue another one. The fake counts one reload per disable and none per stop.
    r, _log = _units_run(tmp_path, ["disable half"])
    assert r.returncode == 0, r.stderr
    st = tmp_path / "systemd-state"
    assert (st / "calls").read_text().splitlines() == ["disable nginx.service", "stop nginx.service"]
    assert (st / "reloads").read_text().splitlines() == ["nginx.service"]


@pytest.mark.slow                   # timed wait (CPU share 0.07 of 3.21 s serial)
def test_g1_c8_a_call_after_the_runs_bound_is_never_made(tmp_path):
    # the unit's listing answers but takes 5 s of the helper's clock (the fake advances SVC_UPTIME); with a 3 s run bound
    # no further call starts: the state read is refused, the state stays unknown, exit 8, no disable is called
    up = tmp_path / "uptime"
    up.write_text("100.00 0.00\n")
    r, _log = _units_run(tmp_path, ["list tick"], SVC_UPTIME=str(up), SVC_SCRIPT_BOUND_S="3")
    assert r.returncode == 8, r.stdout + r.stderr
    assert "the run's bound for service calls (3 s) is reached" in r.stderr
    assert not (tmp_path / "systemd-state" / "calls").exists()


def test_g1_c8_no_pause_after_the_last_restart_attempt(tmp_path):
    fb = tmp_path / "sbin"
    fb.mkdir()
    log = tmp_path / "sleeps"
    (fb / "sleep").write_text(f'#!/bin/sh\necho "$*" >> {log}\n')
    (fb / "sleep").chmod(0o755)
    r, _log = _ts_run(tmp_path, ["restart@gpsd.service timeout"] * 2,
                      env={"SVC_RETRIES": "2", "PATH": f"{fb}:{tmp_path / 'fb'}:/usr/bin:/bin"})
    assert r.returncode == 11, r.stdout + r.stderr
    assert log.read_text().splitlines().count("1") == 1          # one pause between the two attempts, none after
