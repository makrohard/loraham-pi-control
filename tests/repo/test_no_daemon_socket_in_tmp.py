"""No shipped file names a daemon socket in `/tmp`: LHPC keeps them in its private folder, and `/run/loraham` is a systemd
daemon's. A whole-tree negative rule over lhpc/, docs/, demo/ and testlab/ (the CHANGELOG tells the upgrade and is not
scanned). Its twin states the positive, that every program gets one folder:
tests/golden/test_golden_argv_r1.py::test_the_daemon_lhpc_starts_and_lhpcs_own_read_use_the_clients_folder."""
import repo_paths

ROOT = repo_paths.REPO
SCANNED = ("lhpc", "docs", "demo", "testlab")


def test_no_shipped_file_names_a_daemon_socket_in_tmp():
    files = {p.relative_to(ROOT).as_posix(): p.read_bytes() for d in SCANNED for p in (ROOT / d).rglob("*")
             if p.is_file() and p.suffix != ".pyc"}
    assert b"LORAHAM_SOCKET_DIR" in files["lhpc/data/manifest.example.toml"]      # the scan reached the folder's source
    assert sorted(name for name, data in files.items() if b"/tmp/lora" in data) == []
