#!/usr/bin/env bash
# wsl-guest.sh [ssh options] <command words> — doc-run.sh's guest seam (DOC_RUN_SSH) for a WSL2 distro on a Windows
# driver (.github/workflows/wsl2-probe.yml). It takes the ssh options doc-run.sh adds (-o pairs) and drops them,
# then runs the command words joined by blanks, as ssh does, in bash as user lhpc in its home, in the distro
# $WSL_GUEST_DISTRO (default Debian). `-e`: wsl.exe starts that bash itself, not through the default shell, so the
# words are parsed once, as by ssh. stdin and the exit status pass through. The MSYS variables keep Git Bash from
# rewriting arguments that look like paths (/proc/..., /etc/...) on their way to wsl.exe.
set -euo pipefail
while [ $# -gt 0 ]; do
  case $1 in
    -o) shift 2 ;;
    *) break ;;
  esac
done
[ $# -gt 0 ] || { echo "usage: wsl-guest.sh [-o option]... <command words>" >&2; exit 2; }
export MSYS_NO_PATHCONV=1 MSYS2_ARG_CONV_EXCL='*'
exec wsl.exe -d "${WSL_GUEST_DISTRO:-Debian}" -u lhpc --cd '~' -e bash -c "$*"
