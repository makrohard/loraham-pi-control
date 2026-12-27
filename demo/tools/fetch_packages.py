"""Fetch Pyodide packages from its CDN into a folder: usage fetch_packages.py <pyodide-lock.json> <folder> <package>...

The packages they depend on come along, as the lock file of the npm pyodide package names them. A file that is there with
the lock's checksum is kept, so a repeated call fetches only what is missing. Exit 1 when a package is still missing."""
import hashlib
import json
import subprocess
import sys
from pathlib import Path


def main(lock_file: str, folder: str, *names: str) -> int:
    lock = json.loads(Path(lock_file).read_text())
    wanted, todo = {}, list(names)
    while todo:
        package = lock["packages"][todo.pop()]
        if package["file_name"] not in wanted:
            wanted[package["file_name"]] = package["sha256"]
            todo += package["depends"]
    missing = []
    for name, checksum in sorted(wanted.items()):
        path = Path(folder, name)
        if _is(path, checksum):
            continue
        url = f"https://cdn.jsdelivr.net/pyodide/v{lock['info']['version']}/full/{name}"
        subprocess.run(["curl", "-fsSL", "--max-time", "60", "-o", str(path), url], check=False)
        if not _is(path, checksum):
            path.unlink(missing_ok=True)
            missing.append(name)
    print(f"{len(wanted) - len(missing)} of {len(wanted)} packages in {folder}" + "".join(f", missing: {m}" for m in missing))
    return 1 if missing else 0


def _is(path: Path, checksum: str) -> bool:
    return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == checksum


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
