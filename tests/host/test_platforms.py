"""The platform table (lhpc/core/platforms.py): which machine + distribution is which platform, and the
bootstrap script's shell lines deciding exactly as the Python lookup does."""
import subprocess

import pytest

from lhpc.core import platforms

DEBIAN13 = 'PRETTY_NAME="Debian GNU/Linux 13 (trixie)"\nID=debian\nVERSION_ID="13"\n'
UBUNTU2604 = 'ID=ubuntu\nID_LIKE=debian\nVERSION_ID="26.04"\nVERSION_CODENAME=resolute\n'
ROWS = [
    ("aarch64", DEBIAN13, "pi"),
    ("armv7l", "ID=raspbian\nVERSION_ID=12\n", "pi"),          # a Pi is known by its CPU alone, as before
    ("arm64", "", "pi"),
    ("x86_64", DEBIAN13, "pc-debian13"),
    ("amd64", DEBIAN13, "pc-debian13"),
    ("x86_64", UBUNTU2604, "pc-ubuntu2604"),
    ("x86_64", "ID=ubuntu\nVERSION_ID='24.04'\n", None),
    ("x86_64", "ID=debian\nVERSION_ID=12\n", None),
    ("x86_64", "ID=fedora\nVERSION_ID=41\n", None),
    ("x86_64", "ID=debian\n", None),
    ("x86_64", "", None),
    ("riscv64", DEBIAN13, None),
    ("X86_64", DEBIAN13, None),
]


@pytest.mark.parametrize("machine, os_release, expected", ROWS)
def test_detect_names_the_platform_row(machine, os_release, expected):
    found = platforms.detect(machine, os_release)
    assert (found.id if found else None) == expected


@pytest.mark.parametrize("machine", [None, 64, b"x86_64"])
def test_detect_of_a_machine_that_is_not_a_str_is_unsupported(machine):
    assert platforms.detect(machine, DEBIAN13) is None


def test_the_x86_set_is_the_table_s_pc_rows():
    assert platforms.SUPPORTED_X86 == (("debian", "13"), ("ubuntu", "26.04"))


@pytest.mark.parametrize("machine, os_release, expected", ROWS)
def test_the_bootstrap_lines_decide_as_detect_does(tmp_path, machine, os_release, expected):
    """The shell case is rendered from the same table; run it with the two seams and compare. Unsupported is a
    warning on stderr and the script goes on."""
    osr = tmp_path / "os-release"
    osr.write_text(os_release)
    script = "set -euo pipefail\n" + platforms.platform_sh() + 'echo "platform=$PLATFORM"\n'
    r = subprocess.run(["bash", "-c", script], env={"PATH": "/usr/bin:/bin", "UNAME_M": machine, "OS_RELEASE": str(osr)},
                       capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    assert r.stdout == f"platform={expected or ''}\n"
    assert ("WARNING: unsupported platform" in r.stderr) is (expected is None)


def test_the_bootstrap_lines_without_an_os_release_say_so(tmp_path):
    script = "set -euo pipefail\n" + platforms.platform_sh() + 'echo "platform=$PLATFORM"\n'
    r = subprocess.run(["bash", "-c", script],
                       env={"PATH": "/usr/bin:/bin", "UNAME_M": "x86_64", "OS_RELEASE": str(tmp_path / "missing")},
                       capture_output=True, text=True, timeout=30)
    assert (r.returncode, r.stdout) == (0, "platform=\n")
    assert "WARNING: unsupported platform (x86_64, no /etc/os-release)" in r.stderr


@pytest.mark.parametrize("machine, stack, backend, expected", [
    ("x86_64", "meshtastic", "spi", "unsupported on x86_64 (needs SPI)"),
    ("amd64", "reticulum", "spi", "unsupported on amd64 (needs SPI)"),
    ("x86_64", "reticulum", "daemon", ""),             # another backend of the same stack is never on the list
    ("x86_64", "meshtastic", "daemon", ""),
    ("x86_64", "kiss", "daemon", ""),
    ("aarch64", "meshtastic", "spi", ""),              # a Pi runs everything
    ("", "meshtastic", "spi", ""),                     # an unknown machine is not held to the list
])
def test_the_support_list_names_what_a_pc_cannot_run(machine, stack, backend, expected):
    assert platforms.unsupported(machine, stack, backend) == expected


def test_the_doctor_lines_are_the_list_rows_that_apply():
    assert platforms.doctor_lines("x86_64") == ["meshtastic spi backend: unsupported on x86_64 (needs SPI)",
                                                "reticulum spi backend: unsupported on x86_64 (needs SPI)"]
    assert platforms.doctor_lines("aarch64") == []


@pytest.mark.parametrize("files, expected", [({"/proc/sys/kernel/arch": "x86_64\n"}, "x86_64"), ({}, "")])
def test_kernel_arch_reads_the_cpu_through_the_fs_seam(files, expected):
    from lhpc.core.probes.backends import FakeSystem
    assert platforms.kernel_arch(FakeSystem(files=files).system.fs) == expected
