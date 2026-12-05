"""The platforms LHPC installs on, held as data: one row per platform, read by the bootstrap script, the USB
doctor and the install steps that differ between a Raspberry Pi and a PC.

A Pi is known by its CPU alone (whatever Debian-based OS it runs, as before). A PC is an x86 machine with one of
the listed distributions; any other machine or distribution is unsupported, which is a warning and never a stop.
"""
from __future__ import annotations

from dataclasses import dataclass

from .doctor_findings import Finding

PI_MACHINES = ("aarch64", "arm64", "armv7l", "armv6l")
X86_MACHINES = ("x86_64", "amd64")


@dataclass(frozen=True)
class Platform:
    id: str
    machines: tuple[str, ...]
    distro: tuple[str, str] | None      # (ID, VERSION_ID) of /etc/os-release; None = any (a Pi)
    pi: bool                            # Pi hardware: SPI/GPIO header, config.txt, the Pi-only packages


PLATFORMS = (
    Platform("pi", PI_MACHINES, None, pi=True),
    Platform("pc-debian13", X86_MACHINES, ("debian", "13"), pi=False),
    Platform("pc-ubuntu2604", X86_MACHINES, ("ubuntu", "26.04"), pi=False),
)

# Packages only a Pi installs: liblgpio-dev is the RadioLib Raspberry Pi HAL's headers, published in the
# Raspberry Pi archive and not in Debian or Ubuntu for x86 (measured 11-28 on Debian 13 amd64).
PI_ONLY_PACKAGES = ("liblgpio-dev",)

SUPPORTED_X86 = tuple(p.distro for p in PLATFORMS if not p.pi)

# The support list: the stack backends a PC cannot run, with the reason. Keyed by stack AND backend, so another
# backend of the same stack (one through the daemon's USB radio) is never on it.
PI_ONLY = (("meshtastic", "spi", "needs SPI"), ("reticulum", "spi", "needs SPI"))
KERNEL_ARCH = "/proc/sys/kernel/arch"
# Per artifact arch, the ELF interpreter every published artifact names (its psABI path; `file` on each published
# executable shows it): present only when the userland is that arch, so a 32-bit OS on a 64-bit kernel has none. A
# static or musl artifact would need another check.
ELF_LOADER = {"aarch64": "/lib/ld-linux-aarch64.so.1", "amd64": "/lib64/ld-linux-x86-64.so.2"}


def kernel_arch(fs) -> str:
    """This machine's CPU (`uname -m`) through the FileSystem seam; "" when unreadable (a fake system)."""
    return fs.read_text(KERNEL_ARCH, 64).strip()


def unsupported(machine, stack: str, backend: str) -> str:
    """'' when the stack's backend runs here, else "unsupported on <machine> (<why>)". Only an x86 machine is held
    to the list; an unknown one is not. A warning, never a refusal."""
    if machine not in X86_MACHINES:
        return ""
    for s, b, why in PI_ONLY:
        if (s, b) == (stack, backend):
            return f"unsupported on {machine} ({why})"
    return ""


def doctor_lines(machine) -> list:
    """The doctor's support-list findings for this machine: one per row that applies here."""
    return [Finding("hardware", "platform-support", "info", f"{s} {b} backend: {why}")
            for s, b, _ in PI_ONLY if (why := unsupported(machine, s, b))]


def os_release_id(text) -> tuple[str, str] | None:
    """(ID, VERSION_ID) from the text of /etc/os-release, quotes removed; None when either key is missing,
    given twice, or the text is not a str."""
    if type(text) is not str:
        return None
    seen = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in ("ID", "VERSION_ID"):
            if key in seen:
                return None
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            seen[key] = value
    if len(seen) != 2:
        return None
    return seen["ID"], seen["VERSION_ID"]


def detect(machine, os_release) -> Platform | None:
    """The platform row for this CPU (`uname -m`) and /etc/os-release text, or None when unsupported."""
    distro = os_release_id(os_release)
    for p in PLATFORMS:
        if machine in p.machines and p.distro in (None, distro):
            return p
    return None


def platform_sh() -> str:
    """The bootstrap script's platform lines: PLATFORM is the row id ('' when unsupported, with a warning;
    the script continues). UNAME_M and OS_RELEASE are test seams (empty = the host's own)."""
    cases = []
    for p in PLATFORMS:
        distro = "*" if p.distro is None else f"{p.distro[0]}:{p.distro[1]}"
        cases.append(f'\t{"|".join(f"{m}:{distro}" for m in p.machines)}) PLATFORM="{p.id}" ;;')
    return "\n".join([
        'UNAME_M="${UNAME_M:-$(uname -m)}"',
        'OS_RELEASE="${OS_RELEASE:-/etc/os-release}"',
        "_OS_ID=\"$( . \"$OS_RELEASE\" 2>/dev/null && printf '%s:%s' \"${ID:-}\" \"${VERSION_ID:-}\" || true)\"",
        'case "$UNAME_M:$_OS_ID" in',
        *cases,
        '\t*) PLATFORM=""',
        '\t   echo "[bootstrap-deps] WARNING: unsupported platform ($UNAME_M, ${_OS_ID:-no /etc/os-release}):'
        f' LHPC supports a Raspberry Pi, or {" or ".join(f"{p.distro[0]} {p.distro[1]}" for p in PLATFORMS if not p.pi)}'
        ' on x86_64. Continuing; some steps may fail." >&2 ;;',
        "esac",
        "",
    ])
