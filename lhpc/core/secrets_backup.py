"""`lhpc backup` / `lhpc restore`: ONE plain tar of the box's certificates, secrets, stack
identities, settings and radio logs, and its restore. The service layer (`service_secrets.py`)
holds the locks and knows the stacks; this module reads and checks the files, writes the backup file
and, on a restore, the targets.

The file: every member but `MANIFEST.json` is a directory or a regular file under a `CONFIG_TARGETS`
entry, a declared `state/<name>/`, a radio's `state/<rid>/<name>/` or a radio log (`rflog_target`),
with its runtime-relative name and mode (no timestamps, no ownership); `MANIFEST.json` is the LAST member and names the file format
(`READERS`) and the LHPC that wrote it, and lists every other member (type, mode, size, sha256) and
the absent targets. The file is written 0600; with a password it is that tar encrypted by `gpg`
(`gpg_run`; the plain tar only ever lives in an unnamed file), else the operator is told to encrypt it
before it leaves the box.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import posixpath
import re
import shutil
import stat
import subprocess
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

from . import rflog as _rflog
from .commands import _RID_RE

FORMAT = "lhpc-backup"
FORMAT_VERSION = 2
_OLD_FORMAT = "lhpc-secrets-backup"         # LHPC 0.15.x and older: refused, never read
MANIFEST = "MANIFEST.json"
TLS, SECRETS, SECRETS_TOML = "config/tls", "config/secrets", "config/secrets.toml"
# The fixed config targets, in the order they are written: (name, kind, category). Every one but
# config/secrets is optional: carried when it exists, else listed absent in the manifest.
CONFIG_TARGETS = ((TLS, "folder", "pki"), (SECRETS, "folder", "secrets"), (SECRETS_TOML, "file", "secrets"),
                  ("config/local.toml", "file", "settings"), ("config/stacks", "folder", "settings"),
                  ("config/radios.toml", "file", "settings"))
_OPTIONAL = tuple(t for t, _k, _c in CONFIG_TARGETS if t != SECRETS)
PKI_ONLY = ("config/tls/server-ca", "config/tls/client-ca")
_INDEX = "config/tls/client-ca/client-index.json"
_MARKER = "config/tls/unverified-clock"
_CHUNK = 1 << 20

CLEAR_TEXT_LINE = ("This file holds the box's secrets, node identities and settings in clear, readable only "
                   "by you. "
                   "Keep it on this box or copy it off with care (or make it with a password: lhpc backup --password).")
ENCRYPTED_LINE = ("This file is encrypted with your password (gpg, AES256); a lost password cannot be recovered. "
                 "Any computer opens it with: gpg -d <file> > backup.tar")
BUNDLE_LINE = ("the bundles' one-time passphrases are not in this file; a device whose passphrase is lost "
                   "gets a new certificate with lhpc webserver cert reissue <label>")
NOT_COMPLETE = "not a complete LHPC backup"
NOT_DECRYPTED = ("Restore refused: the file could not be decrypted (wrong password, a damaged file, or no free "
                 "space). No target was changed.")
PASSWORD_MAX = 1024                    # bytes; far below the pipe buffer, so writing it never blocks
GPG_ENCRYPT = ("--symmetric", "--cipher-algo", "AES256", "--compress-algo", "none")
GPG_DECRYPT = ("--decrypt",)


class SecretsError(Exception):
    """A refusal: nothing was written to a restore target (or the partial backup file was removed)."""


class ApplyFailed(Exception):
    """A restore stopped part-way: the targets before `current` are restored, `current` is partial."""

    def __init__(self, reason: str, done: list, current: str):
        super().__init__(reason)
        self.reason, self.done, self.current = reason, done, current


@dataclass
class Member:
    name: str
    kind: str                       # "dir" | "file"
    mode: int
    size: int = 0
    sha256: str = ""


@dataclass
class Archive:
    """Pass 1's result: the members in archive order (MANIFEST excluded), the manifest itself."""
    infos: list
    manifest: dict
    absent: set = field(default_factory=set)
    bases: set = field(default_factory=set)     # the declared `state/<name>` it was checked against

    @property
    def names(self) -> set:
        return {i.name for i in self.infos}

    def carries(self, target: str) -> bool:
        return target in self.names


# ---- backup ---------------------------------------------------------------------------------

# An openHop plugin's folder: only its settings are taken (openHop's `state.json`, the plugin's own
# `data/`); its program (`releases/`, the `current` link, a venv) and its log are left out: a
# reinstall from the catalogue puts back a program that fits the box and keeps both.
_PLUGIN = re.compile(rf"state/(?:{_RID_RE.pattern}/)?openhop/plugins/[^/]+")
_PLUGIN_KEEP = ("data", "state.json")
_RFLOG_JOBS = frozenset(j for e in _rflog.REGISTRY for _band, j in e.jobs)


def _walk(root: Path, rel: str, out: list) -> None:
    """Append `rel` and everything below it (directories first, then their entries, sorted). A socket is left out:
    it holds no data, and one stays behind when its program had no time to remove it. Anything else but a directory
    or a regular file is a refusal. Never follows a symlink."""
    st = os.lstat(root / rel)
    if stat.S_ISDIR(st.st_mode):
        out.append(Member(rel, "dir", stat.S_IMODE(st.st_mode)))
        with os.scandir(root / rel) as it:
            names = sorted(e.name for e in it)
        if _PLUGIN.fullmatch(rel):
            names = [n for n in names if n in _PLUGIN_KEEP]
        for n in names:
            _walk(root, f"{rel}/{n}", out)
    elif stat.S_ISREG(st.st_mode):
        out.append(Member(rel, "file", stat.S_IMODE(st.st_mode), size=st.st_size))
    elif not stat.S_ISSOCK(st.st_mode):
        raise SecretsError(f"{rel} is a symlink or a special file; the backup takes directories "
                           "and regular files only")


def inventory(root: Path, state_roots, rflog_jobs=(), unreadable=()) -> tuple[list, list]:
    """(members, absent targets) of a runtime root, in the order they are written; `rflog_jobs` and
    `unreadable` as the service's `_rflog_all_jobs()` names them (an unreadable radio log folder refuses)."""
    members, absent = [], []
    if unreadable:
        raise SecretsError("; ".join(f"radio log folder {u.replace(' (', ' is not readable (', 1)}" for u in unreadable))

    def _kind(rel, want):            # the restore's type rule for a top-level target (pass 1)
        st = os.lstat(root / rel)
        ok = stat.S_ISDIR(st.st_mode) if want == "folder" else stat.S_ISREG(st.st_mode)
        if not ok:
            raise SecretsError(f"{rel} is not a {want}; a restore would refuse this backup")
    if not os.path.isdir(root / SECRETS) or os.path.islink(root / SECRETS):
        raise SecretsError("the runtime root is not bootstrapped (config/secrets is missing)")
    for t, kind, _cat in CONFIG_TARGETS:
        if os.path.lexists(root / t):
            _kind(t, kind)
            _walk(root, t, members)
        else:
            absent.append(t)                    # e.g. config/tls on a root where `webserver init` never ran
    for r in sorted(state_roots):
        if os.path.lexists(root / r):
            _kind(r, "folder")
            _walk(root, r, members)
        else:
            absent.append(r)
    for r in rflog_files(root, rflog_jobs):
        _kind(r, "file")
        _walk(root, r, members)
    return members, absent


def rflog_target(name: str) -> str | None:
    """A radio log is its own target: `logs/<job>` or its previous segment `logs/<job>.1`, `<job>` a
    registered RF-log job or a radio's own `<rid>/rf-<stack>.log` (rflog.RADIO_JOB); the same rule at
    backup and restore, whatever the box has."""
    job = name.removeprefix("logs/").removesuffix(_rflog.PREVIOUS_SUFFIX)
    return name if name.startswith("logs/") and (job in _RFLOG_JOBS or _rflog.RADIO_JOB.fullmatch(job)) else None


def rflog_files(root: Path, jobs) -> list:
    """The radio-log files of `jobs` on this box: each job's file and its previous segment, when present."""
    return [n for j in jobs for n in (f"logs/{j}", f"logs/{j}{_rflog.PREVIOUS_SUFFIX}")
            if rflog_target(n) and os.path.lexists(root / n)]


def estimated_size(members) -> int:
    """The tar's size, bounded from above: a header per member, the data in 512-byte blocks,
    the manifest and the end blocks."""
    data = sum(512 + -(-m.size // 512) * 512 for m in members)
    return data + 512 * (len(members) + 64) + 10240


class _HashingReader(io.RawIOBase):
    def __init__(self, fd: int):
        self.fd, self.h, self.count = fd, hashlib.sha256(), 0

    def readable(self) -> bool:
        return True

    def read(self, n: int = -1) -> bytes:
        b = os.read(self.fd, _CHUNK if n is None or n < 0 else n)
        self.h.update(b)
        self.count += len(b)
        return b


def _tarinfo(name: str, kind: str, mode: int, size: int = 0) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(name)
    ti.type = tarfile.DIRTYPE if kind == "dir" else tarfile.REGTYPE
    ti.mode, ti.size, ti.mtime = mode, size, 0
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    return ti


def create_file(dirfd: int, name: str | None) -> int:
    """The backup file, created in the open folder `dirfd`, read-write, mode 0600: never over an
    existing name or a symlink (O_EXCL, O_NOFOLLOW); `name` None = an UNNAMED file (O_TMPFILE),
    gone when its last fd is closed."""
    if name is None:
        fd = os.open(".", os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600, dir_fd=dirfd)
    else:
        fd = os.open(name, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                     0o600, dir_fd=dirfd)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        discard(fd, dirfd, name)     # the file is ours (O_EXCL): leave nothing behind
        raise
    return fd


def discard(fd: int | None, dirfd: int, name: str | None) -> bool:
    """Close the created file `fd` (None: closed already) and remove its name (an unnamed one is gone with its
    fd); False when the name could not be removed. An error of the close is dropped: the caller has its own."""
    if fd is not None:
        with contextlib.suppress(OSError):
            os.close(fd)
    if name is not None:
        try:
            os.unlink(name, dir_fd=dirfd)
        except OSError as exc:
            return isinstance(exc, FileNotFoundError)
    return True


def refusal(exc: BaseException, gone: bool, out: str) -> str:
    """The text for a backup whose write ended with `exc`, its file `gone` or not. Raises `exc` again when it is no
    refusal: Ctrl-C or a fault of the program."""
    if not isinstance(exc, (SecretsError, OSError)):
        raise exc
    reason = str(exc) if isinstance(exc, SecretsError) else (exc.strerror or str(exc))
    return f"Backup refused: {reason}. " + ("No file was left behind." if gone else
                                            f"{out} could not be removed and is no valid backup: delete it.")


def write_backup(fd: int, dirfd: int, root: Path, members: list, meta: dict, absent: list) -> dict:
    """Stream every member into the created file `fd` (each file as its own regular member, read
    once, size and sha256 recorded), then MANIFEST.json last; fsync it and its folder. Returns
    the manifest. `fd` stays open; the caller closes it, and unlinks the file on any error."""
    with os.fdopen(fd, "wb", closefd=False) as f:
        with tarfile.open(fileobj=f, mode="w|", format=tarfile.PAX_FORMAT) as tar:
            for m in members:
                if m.kind == "dir":
                    tar.addfile(_tarinfo(m.name, "dir", m.mode))
                    continue
                rfd = os.open(root / m.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    st = os.fstat(rfd)
                    if not stat.S_ISREG(st.st_mode):
                        raise SecretsError(f"{m.name} changed type during the backup")
                    m.size, m.mode = st.st_size, stat.S_IMODE(st.st_mode)
                    rd = _HashingReader(rfd)
                    try:
                        tar.addfile(_tarinfo(m.name, "file", m.mode, m.size), rd)
                    except OSError as exc:
                        raise SecretsError(f"{m.name} changed during the backup ({exc})") from None
                    if os.read(rfd, 1):
                        raise SecretsError(f"{m.name} grew during the backup")
                    m.sha256 = rd.h.hexdigest()
                finally:
                    os.close(rfd)
            manifest = {**meta, "format": FORMAT, "version": FORMAT_VERSION,
                        "members": [{"name": m.name, "type": m.kind, "mode": m.mode,
                                     **({"size": m.size, "sha256": m.sha256} if m.kind == "file" else {})}
                                    for m in members],
                        "absent": sorted(absent)}
            raw = json.dumps(manifest, indent=1, sort_keys=True).encode("utf-8")
            tar.addfile(_tarinfo(MANIFEST, "file", 0o600, len(raw)), io.BytesIO(raw))
        f.flush()
        os.fsync(f.fileno())
    os.fsync(dirfd)
    return manifest


def _sha256_of(fd: int) -> tuple[int, str]:
    h, n = hashlib.sha256(), 0
    while True:
        b = os.read(fd, _CHUNK)
        if not b:
            return n, h.hexdigest()
        h.update(b)
        n += len(b)


def recheck(root: Path, members: list) -> None:
    """Defence in depth: every member read again equals what was written (a refusal otherwise)."""
    for m in members:
        p = root / m.name
        try:
            st = os.lstat(p)
            if m.kind == "dir":
                ok = stat.S_ISDIR(st.st_mode) and stat.S_IMODE(st.st_mode) == m.mode
            else:
                fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
                try:
                    ok = (stat.S_IMODE(os.fstat(fd).st_mode) == m.mode
                          and _sha256_of(fd) == (m.size, m.sha256))
                finally:
                    os.close(fd)
        except OSError:
            ok = False
        if not ok:
            raise SecretsError(f"{m.name} changed during the backup")


def file_digest(fd: int) -> tuple[int, str]:
    """(size, sha256) of the whole created file `fd`; leaves it at offset 0 (ready to be sent)."""
    os.lseek(fd, 0, os.SEEK_SET)
    try:
        return _sha256_of(fd)
    finally:
        os.lseek(fd, 0, os.SEEK_SET)


UPLOAD = "backup-upload"     # in state/: the console's ONE staged upload (Restore), removed after use


def stage_upload(state: Path, stream) -> tuple[str, bool]:
    """Write the uploaded `stream` as it is (encrypted stays encrypted) to state/backup-upload, mode
    0600, after removing an older one; returns (its sha256, encrypted). Nothing is left on an error."""
    dirfd = os.open(state, _DIR_FLAGS)
    try:
        drop_upload(state)
        fd = create_file(dirfd, UPLOAD)
        try:
            while b := stream.read(_CHUNK):
                _write_all(fd, b)
            os.fsync(fd)
            staged = (file_digest(fd)[1], is_encrypted(fd))
            done, fd = fd, None                # closed once, also when the close fails
            os.close(done)
        except BaseException:
            discard(fd, dirfd, UPLOAD)
            raise
        return staged
    finally:
        os.close(dirfd)


def upload_digest(state: Path) -> str | None:
    """sha256 of the staged upload; None when there is none."""
    try:
        fd = os.open(state / UPLOAD, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        return file_digest(fd)[1]
    finally:
        os.close(fd)


def drop_upload(state: Path) -> None:
    """Remove the staged upload, if any."""
    try:
        os.unlink(state / UPLOAD)
    except FileNotFoundError:
        pass


def backup_details(out: str, size: int, digest: str, members: list, roots: list, absent: list,
                   encrypted: bool) -> list:
    """The lines a written backup prints: where, how big, what is in it, and how to keep it."""
    def _n(k):
        return f"{k} file" + ("" if k == 1 else "s")

    def _files(t):
        return sum(1 for m in members if m.kind == "file" and m.name.startswith(t + "/"))
    present = [r for r in roots if r not in absent]
    details = [f"  file: {out}", "  mode: 0600", f"  size: {size} bytes", f"  sha256: {digest}",
               "  password: " + ("yes (gpg, AES256)" if encrypted else "none"),
               f"  config/tls: {_n(_files(TLS))}" if TLS not in absent else "  config/tls: absent",
               f"  config/secrets: {_n(_files(SECRETS))}",
               f"  config/secrets.toml: {'1 file' if any(m.name == SECRETS_TOML for m in members) else 'none'}",
               "  settings: " + (", ".join(t for t, _k, c in CONFIG_TARGETS if c == "settings" and t not in absent)
                                 or "none"),
               f"  radio logs: {_n(sum(1 for m in members if rflog_target(m.name)))}",
               f"  stack state folders: {len(present)}"
               + (f" ({', '.join(r.split('/', 1)[1] for r in present)})" if present else "")]
    if absent:
        details.append(f"  absent here (listed as absent in the file): {', '.join(absent)}")
    return [*details, "", ENCRYPTED_LINE if encrypted else CLEAR_TEXT_LINE, f"Note: {BUNDLE_LINE}."]


# ---- password (gpg) ---------------------------------------------------------------------------

def password_problem(password: str) -> str | None:
    """Why `password` cannot be used, or None. Checked before any file or gpg run."""
    if not password:
        return "The password is empty."
    if len(password.encode("utf-8")) > PASSWORD_MAX:
        return f"Password too long (more than {PASSWORD_MAX} bytes)."
    return None


def is_encrypted(fd: int) -> bool:
    """The file starts with an OpenPGP symmetric-key packet (old format 0x8c, as gpg 2.4 writes it,
    or new format 0xc3); a plain tar starts with a member name."""
    return os.pread(fd, 1, 0) in (b"\x8c", b"\xc3")


def gpg_run(args, src_fd: int, dst_fd: int, password: str, root: Path) -> bool:
    """`gpg <args>` from `src_fd` (read from its current offset) into `dst_fd`; True when gpg exits 0.
    The password goes through a pipe (`--passphrase-fd`), never argv or env; the gpg home is
    `<root>/state/gnupg` (the console cannot write ~), and its agent is stopped afterwards."""
    home = root / "state" / "gnupg"
    home.mkdir(mode=0o700, exist_ok=True)
    os.chmod(home, 0o700)
    r, w = os.pipe()
    try:
        _write_all(w, password.encode("utf-8") + b"\n")   # <= PASSWORD_MAX + 1 bytes: fits the pipe
        os.close(w)
        w = -1
        try:
            done = subprocess.run(["gpg", "--homedir", str(home), "--batch", "--quiet", "--pinentry-mode",
                                   "loopback", "--no-symkey-cache", "--passphrase-fd", str(r), *args],
                                  stdin=src_fd, stdout=dst_fd, stderr=subprocess.DEVNULL, pass_fds=(r,), check=False)
        except FileNotFoundError:
            raise SecretsError("gpg is not installed (sudo apt install -y gpg gpg-agent)") from None
        return done.returncode == 0
    finally:
        os.close(r)
        if w >= 0:
            os.close(w)
        try:
            subprocess.run(["gpgconf", "--homedir", str(home), "--kill", "gpg-agent"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        except OSError:
            pass


def write_encrypted(fd: int, dirfd: int, root: Path, members: list, meta: dict, absent: list,
                    password: str) -> None:
    """`write_backup` into an UNNAMED 0600 file in state/, then gpg from it into the created file
    `fd`; fsync it and its folder. `fd` stays open; the caller closes it, and unlinks the file on any error."""
    tmp = os.open(root / "state", os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600)
    try:
        write_backup(tmp, dirfd, root, members, meta, absent)
        os.lseek(tmp, 0, os.SEEK_SET)
        if not gpg_run(GPG_ENCRYPT, tmp, fd, password, root):
            raise SecretsError("gpg could not encrypt the file (needs gpg-agent too: sudo apt install -y gpg gpg-agent)")
        os.fsync(fd)
    finally:
        discard(tmp, dirfd, None)
    os.fsync(dirfd)


# ---- restore: pass 1 ------------------------------------------------------------------------

def _canonical(name: str) -> bool:
    return bool(name) and "\0" not in name and not name.startswith("/") and all(
        c not in ("", ".", "..") for c in name.split("/"))


def state_target(name: str, bases) -> str | None:
    """The state target a member belongs to: `state/<n>`, or a radio's `state/<rid>/<n>`, when
    `state/<n>` is a declared base (`bases`); else None. The same names on every box, whatever
    is on its disk."""
    parts = name.split("/")
    if len(parts) >= 2 and parts[0] == "state" and f"state/{parts[1]}" in bases:
        return f"state/{parts[1]}"
    if len(parts) >= 3 and parts[0] == "state" and _RID_RE.fullmatch(parts[1]) \
            and f"state/{parts[2]}" in bases:
        return f"state/{parts[1]}/{parts[2]}"
    return None


def _top_target(name: str, bases: set) -> str | None:
    """The restore target a member belongs to (`config/tls`, `config/secrets`,
    `config/secrets.toml`, a state target), or None outside them."""
    for t, kind, _cat in CONFIG_TARGETS:
        if name == t or (kind == "folder" and name.startswith(t + "/")):
            return t
    return state_target(name, bases) or rflog_target(name)


def _reader(snapfd: int):
    """The snapshot from its start, through its own descriptor (the offset is shared)."""
    f = os.fdopen(os.dup(snapfd), "rb")
    f.seek(0)
    return f


def _hash_stream(src) -> str:
    h = hashlib.sha256()
    while b := src.read(_CHUNK):
        h.update(b)
    return h.hexdigest()


def read_archive(snapfd: int, bases) -> Archive:
    """Pass 1 on the private snapshot: the archive is the backup's own uncompressed tar and
    complete, or `SecretsError`. The manifest (the last member) is read first and names the file
    format, whose reader in `READERS` checks the rest; every file member is read once to compare
    it with the manifest."""
    head = os.pread(snapfd, 512, 0)
    if len(head) < 512 or head[257:262] != b"ustar":
        raise SecretsError("not an uncompressed LHPC backup")
    with _reader(snapfd) as f:
        try:
            with tarfile.open(fileobj=f, mode="r:") as tar:      # "r:": never decompress
                infos = tar.getmembers()
                if not infos or infos[-1].name != MANIFEST or not infos[-1].isfile():
                    raise SecretsError(f"{NOT_COMPLETE} ({MANIFEST} is not the last member)")
                try:
                    manifest = json.loads(tar.extractfile(infos[-1]).read().decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    raise SecretsError(f"{NOT_COMPLETE} ({MANIFEST} is unreadable)") from None
                fmt, version = (manifest.get("format"), manifest.get("version")) \
                    if isinstance(manifest, dict) else (None, None)
                if fmt == _OLD_FORMAT:
                    raise SecretsError("this backup was made by an older LHPC (0.15.x or older); this LHPC "
                                       "restores only files from LHPC 0.16.0 or newer")
                if fmt == FORMAT and isinstance(version, int) and version > FORMAT_VERSION:
                    raise SecretsError(f"this backup was made by a newer LHPC (file format {version}); "
                                       "update LHPC first")
                reader = READERS.get(version) if fmt == FORMAT and isinstance(version, int) else None
                if reader is None:
                    raise SecretsError(f"{NOT_COMPLETE} ({MANIFEST} is not an LHPC backup manifest)")
                return reader(tar, infos, manifest, set(bases))
        except (tarfile.TarError, OSError, EOFError):
            raise SecretsError(f"{NOT_COMPLETE} (unreadable tar)") from None


def _check_v2(tar, infos: list, manifest: dict, bases: set) -> Archive:
    """Format 2 (LHPC 0.16.0 on): the whole file against its manifest."""
    seen = set()
    for i in infos:
        if i.type not in (tarfile.REGTYPE, tarfile.AREGTYPE, tarfile.DIRTYPE):
            raise SecretsError(f"{NOT_COMPLETE} ({i.name!r} is neither a file nor a directory)")
        if not _canonical(i.name):
            raise SecretsError(f"{NOT_COMPLETE} ({i.name!r} is not a plain relative name)")
        if i.name in seen:
            raise SecretsError(f"{NOT_COMPLETE} ({i.name!r} appears twice)")
        seen.add(i.name)
        if i.name != MANIFEST and _top_target(i.name, bases) is None:
            raise SecretsError(f"{NOT_COMPLETE} ({i.name!r} is outside the backup's folders)")
    members = infos[:-1]
    if not (isinstance(manifest.get("members"), list) and isinstance(manifest.get("absent"), list)
            and isinstance(manifest.get("lhpc_version"), str) and manifest["lhpc_version"]):
        raise SecretsError(f"{NOT_COMPLETE} ({MANIFEST} is not an LHPC backup manifest)")
    absent = manifest["absent"]
    if (not all(isinstance(a, str) for a in absent) or len(set(absent)) != len(absent)
            or any(a not in _OPTIONAL and state_target(a, bases) != a for a in absent)):
        raise SecretsError(f"{NOT_COMPLETE} (an absent target is not one of this box's)")
    absent = set(absent)
    by_name = {i.name: i for i in members}
    sec = by_name.get(SECRETS)
    if sec is None or not sec.isdir():
        raise SecretsError(f"{NOT_COMPLETE} (config/secrets is missing)")
    for t, kind, _cat in CONFIG_TARGETS:
        m = by_name.get(t)
        if t != SECRETS and ((m is None) == (t not in absent)
                             or (m is not None and not (m.isdir() if kind == "folder" else m.isfile()))):
            raise SecretsError(f"{NOT_COMPLETE} ({t} is neither a {kind} nor listed absent)")
    for i in members:
        top = _top_target(i.name, bases)
        if i.name == top:                      # a top-level target: exempt from the parent rule
            if top.startswith("state/") and (not i.isdir() or top in absent):
                raise SecretsError(f"{NOT_COMPLETE} ({top} is not a folder, or is also listed absent)")
            if top.startswith("logs/") and not i.isfile():
                raise SecretsError(f"{NOT_COMPLETE} ({top} is not a file)")
            continue
        parent = by_name.get(posixpath.dirname(i.name))
        if parent is None or not parent.isdir():
            raise SecretsError(f"{NOT_COMPLETE} ({i.name!r} has no folder above it)")
    listed, want = manifest["members"], {}
    for e in listed:
        if not isinstance(e, dict) or e.get("name") not in by_name or e["name"] in want:
            raise SecretsError(f"{NOT_COMPLETE} (the manifest and the members differ)")
        want[e["name"]] = e
    if len(want) != len(members):
        raise SecretsError(f"{NOT_COMPLETE} (the manifest and the members differ)")
    for i in members:
        e = want[i.name]
        kind = "dir" if i.isdir() else "file"
        if not 0 <= i.mode <= 0o7777:
            raise SecretsError(f"{NOT_COMPLETE} ({i.name!r} has an impossible mode {i.mode:o})")
        if e.get("type") != kind or e.get("mode") != i.mode or (kind == "file" and (
                e.get("size") != i.size or e.get("sha256") != _hash_stream(tar.extractfile(i)))):
            raise SecretsError(f"{NOT_COMPLETE} ({i.name!r} differs from the manifest)")
    return Archive(infos=members, manifest=manifest, absent=absent, bases=bases)


READERS = {2: _check_v2}
"""The reader of each file format this LHPC restores. The manifest's `lhpc_version` names the LHPC
that wrote the file. Two kinds of change, and what each needs:
1. The archive's structure changes (a member, target or manifest field is added, moved or read
   differently; also a new optional target an older reader would reject): raise `FORMAT_VERSION`
   and, in the same change, add a reader for the previous version here that turns its file into
   today's `Archive`; a golden file of each version stays in the tests.
2. A settings file's content changes between LHPC versions: nothing here. A restored file is read
   by the same loaders an upgraded box uses; the CHANGELOG's "Upgrading from" steps apply."""


def member_bytes(snapfd: int, name: str) -> bytes | None:
    """One small member's bytes from the snapshot (the client index for the revocation warning)."""
    with _reader(snapfd) as f, tarfile.open(fileobj=f, mode="r:") as tar:
        try:
            src = tar.extractfile(name)
        except KeyError:
            return None
        return src.read() if src is not None else None


# ---- restore: the plan and the apply -------------------------------------------------------

def targets(archive: Archive, only_pki: bool) -> list:
    """The restore targets the archive carries, in the order they are written."""
    if only_pki:
        return [t for t in PKI_ONLY if archive.carries(t)]
    return [t for t, _k, _c in CONFIG_TARGETS if archive.carries(t)] + sorted(
        i.name for i in archive.infos if state_target(i.name, archive.bases) == i.name or rflog_target(i.name))


CATEGORIES = ("pki", "secrets", "identities", "settings", "Radio logs")    # the names the restore plan lists


def category(target: str) -> str:
    """A restore target's category: a config target's own, a radio log, else a stack's state folder."""
    for t, _k, c in CONFIG_TARGETS:
        if target == t or target.startswith(t + "/"):
            return c
    return "Radio logs" if rflog_target(target) else "identities"


def plan_lines(title: str, ts: list) -> list:
    """`title (n):` then one line per category with its targets, in CATEGORIES order."""
    if not ts:
        return [f"  {title} (0): (none)"]
    return [f"  {title} ({len(ts)}):"] + [f"    {c}: {', '.join(t for t in ts if category(t) == c)}"
                                          for c in CATEGORIES if any(category(t) == c for t in ts)]


def classify(root: Path, archive: Archive, declared, only_pki: bool) -> dict:
    """OVERWRITTEN / CREATED / LEFT AS IT IS, from the box as it is now."""
    carried = targets(archive, only_pki)
    over = [t for t in carried if os.path.lexists(root / t)]
    created = [t for t in carried if t not in over]
    left = []
    if not only_pki:
        left = [r for r in sorted(declared) if r not in carried and os.path.lexists(root / r)]
        left += [t for t in _OPTIONAL if t in archive.absent and os.path.lexists(root / t)]
    return {"overwritten": over, "created": created, "left": left}


def plugin_ids(archive: Archive) -> list:
    """The openHop plugins the archive carries (their settings; the program is reinstalled); a dot
    folder (openHop's own `.download`) is none."""
    ids = {i.name.rsplit("/", 1)[1] for i in archive.infos if _PLUGIN.fullmatch(i.name)}
    return sorted(i for i in ids if not i.startswith("."))


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _open_dirs(start: int | Path, rel: str) -> int:
    """A descriptor of the folder `rel` below `start` (a path or a folder descriptor), reached one
    component at a time with O_NOFOLLOW: a symlink anywhere on the way fails (ELOOP/ENOTDIR),
    and a later swap of any of them cannot redirect what is done relative to the result."""
    fd = os.open(start, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC) if isinstance(start, Path) \
        else os.dup(start)
    try:
        for part in (p for p in rel.split("/") if p):
            nfd = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except OSError:
        os.close(fd)
        raise
    return fd


def _remove_at(pfd: int, name: str) -> None:
    """Remove `name` in the folder `pfd`: a folder with its contents (rmtree relative to the
    descriptor, never following a link), anything else (a link included) by unlink."""
    if stat.S_ISDIR(os.stat(name, dir_fd=pfd, follow_symlinks=False).st_mode):
        shutil.rmtree(name, dir_fd=pfd)
    else:
        os.unlink(name, dir_fd=pfd)


def _write_all(fd: int, b: bytes) -> None:
    view = memoryview(b)
    while view:
        n = os.write(fd, view)
        view = view[n:]


def _made_parents(target: str) -> list:
    """The folders a CREATED target may miss above it, which `apply` makes (a new box): `state/<rid>`
    above a radio's `state/<rid>/<n>`; `logs` and `logs/<rid>` above a radio log."""
    parts = target.split("/")
    if len(parts) == 3 and parts[0] == "state" and _RID_RE.fullmatch(parts[1]):
        return [f"state/{parts[1]}"]
    return ["/".join(parts[:i]) for i in range(1, len(parts))] if rflog_target(target) else []


def check_ancestors(root: Path, target: str) -> None:
    """Every folder between the runtime root and `target` is a real folder, not a symlink
    (`lstat`): a restore never removes or writes through a link that leads out of the root. Only
    the folders `_made_parents` names may be missing (a new box): `apply` makes them."""
    parts = target.split("/")
    for i in range(1, len(parts)):
        rel = "/".join(parts[:i])
        try:
            st = os.lstat(root / rel)
        except FileNotFoundError:
            if rel in _made_parents(target):
                continue
            raise SecretsError(f"{rel} is missing") from None
        if not stat.S_ISDIR(st.st_mode):
            raise SecretsError(f"{rel} is a symlink or not a folder; a restore writes only through "
                               "real folders")


@contextlib.contextmanager
def _a_break_says_so():
    """Ctrl-C in the middle of a restore: the note says what the box holds and what to do."""
    try:
        yield
    except KeyboardInterrupt as cut:
        cut.add_note("The restore was broken off: this box can now be MIXED (some targets from the backup, one incomplete, the "
                     "others its own). Run the same restore again with --overwrite before you start anything.")
        raise


@_a_break_says_so()
def apply(root: Path, snapfd: int, archive: Archive, plan: dict, only_pki: bool) -> list:
    """Pass 2: target by target, remove the box's (OVERWRITTEN only) and write the archive's
    members from the same snapshot. Every step runs relative to folder descriptors opened with
    O_NOFOLLOW from the runtime root, so no symlink, even one swapped in meanwhile, can lead it
    out. A CREATED target is made so that its creation FAILS if it exists meanwhile; nothing found
    there is removed. Raises `ApplyFailed` part-way (`current` None: that target was not touched)."""
    sha = {e["name"]: e.get("sha256", "") for e in archive.manifest["members"]}
    done = []
    with _reader(snapfd) as f, tarfile.open(fileobj=f, mode="r:") as tar:
        for t in plan["overwritten"] + plan["created"]:
            parent, _, base = t.rpartition("/")
            mine = [i for i in archive.infos if i.name == t or i.name.startswith(t + "/")]
            try:
                check_ancestors(root, t)             # again, right before the removal
                for d in _made_parents(t) if t in plan["created"] else ():
                    up, _, n = d.rpartition("/")
                    ufd = _open_dirs(root, up)
                    try:
                        os.mkdir(n, 0o700, dir_fd=ufd)
                        nfd = _open_dirs(ufd, n)
                        os.fchmod(nfd, 0o700)        # whatever the umask
                        os.close(nfd)
                    except FileExistsError:          # the box's, or an earlier target made it; checked below
                        pass
                    finally:
                        os.close(ufd)
                pfd = _open_dirs(root, parent)
            except (SecretsError, OSError) as exc:
                raise ApplyFailed(f"{parent} cannot be opened as a real folder ({exc})",
                                  done, None) from None
            try:
                if t in plan["overwritten"]:
                    try:
                        _remove_at(pfd, base)
                    except FileNotFoundError:
                        pass
                dirs = sorted((i for i in mine if i.isdir()), key=lambda i: i.name.count("/"))
                for i in dirs:
                    rel = i.name[len(parent) + 1:]
                    d, _, n = rel.rpartition("/")
                    dfd = _open_dirs(pfd, d)
                    try:
                        os.mkdir(n, 0o700, dir_fd=dfd)
                        nfd = os.open(n, _DIR_FLAGS, dir_fd=dfd)
                        os.fchmod(nfd, 0o700)    # writable whatever the umask; its mode at the end
                        os.close(nfd)
                    finally:
                        os.close(dfd)
                for i in mine:
                    if i.isfile() and _write_member_checked(pfd, i.name[len(parent) + 1:], tar, i) \
                            != sha[i.name]:
                        raise ApplyFailed(f"{i.name} was written differently from the backup",
                                          done, t)
                for i in sorted(dirs, key=lambda i: -i.name.count("/")):
                    dfd = _open_dirs(pfd, i.name[len(parent) + 1:])
                    try:
                        os.fchmod(dfd, i.mode)
                    finally:
                        os.close(dfd)
            except FileExistsError as exc:
                raise ApplyFailed(f"{exc.filename or t} appeared meanwhile; nothing there was "
                                  "removed", done, t) from None
            except OSError as exc:
                raise ApplyFailed(str(exc), done, t) from None
            finally:
                os.close(pfd)
            done.append(t)
    return done


def _write_member_checked(pfd: int, rel: str, tar, info) -> str:
    d, _, n = rel.rpartition("/")
    dfd = _open_dirs(pfd, d)
    try:
        fd = os.open(n, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                     dir_fd=dfd)
    finally:
        os.close(dfd)
    try:
        h = hashlib.sha256()
        src = tar.extractfile(info)
        while b := src.read(_CHUNK):
            h.update(b)
            _write_all(fd, b)
        os.fsync(fd)
        os.fchmod(fd, info.mode)
        return h.hexdigest()
    finally:
        os.close(fd)
