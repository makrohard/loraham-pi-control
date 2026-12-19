"""Everything LHPC keeps of one radio, found by the radio's id, and its delete (`lhpc hardware remove`).

Files go by their names, so the data of a stack that is not installed any more is found too. The purge and the backup
use `instances.instance_rels` instead: it works per installed stack."""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import commands, instances, reticulum_members, runtime_fs, source_fs
from .config import (
    ConfigError,
    _load_runtime_toml,
    _split_csv,
    _split_stackweb_key,
    _stack_config_path,
    _write_local_tables,
)
from .paths import PathContainmentError

READ_ERRORS = (OSError, ConfigError, PathContainmentError)

_FOLDERS = (("config", "files"), ("config", "secrets"), ("logs",), ("state",))          # each holds one <rid> entry
_PER_INSTANCE = (("config", "stacks"), ("state", "restart-required"), ("state", "stop-intent"),
                 ("state", "interactive"))                                              # files <stack>@<rid>.<ext>
_RID = f"({commands.RID_PATTERN})"


@dataclass(frozen=True)
class RadioData:
    files: tuple = ()          # files and folders, relative to the runtime directory
    page_keys: tuple = ()      # its web pages' keys in [stackweb] of config/local.toml
    pages_on: tuple = ()       # those of its web pages that are on
    ticks: tuple = ()          # its "Allow direct access" ticks: endpoint ids in [firewall] of config/local.toml
    records: tuple = ()        # its launch records
    joined: tuple = ()         # the other radios whose Reticulum joins this radio's node


def on_disk(paths) -> list:
    """(radio id, path) of every radio's files and folders, the path relative to the runtime directory; a link counts
    as itself and is never followed. A folder that cannot be read raises."""
    def names(*parts):
        return runtime_fs.scandir_nofollow(paths, paths.under(*parts))

    def matching(parts, pattern):
        return [(m[1], "/".join([*parts, n])) for n, _link in names(*parts) if (m := re.fullmatch(pattern, n))]

    found = [hit for parts in _FOLDERS for hit in matching(parts, _RID)]
    for name, link in names("state"):
        if not link and paths.under("state", name).is_dir():
            found += matching(("state", name), _RID)
    for parts in _PER_INSTANCE:
        found += matching(parts, rf"[^@]+@{_RID}\..+")
    found += matching(("logs",), rf"(?:start|web)-.+-{_RID}(?:\.prev)?\.log")
    found += matching(("state", "jobresults"), rf"web-.+-{_RID}\.log\.json")
    found += matching(("state",), rf"daemon-feed-floor-.+-{_RID}")
    return sorted(found)


def _local(paths):
    return paths.under("config", "local.toml")


def find_all(paths, rows) -> dict:
    """{radio id: its RadioData} for every radio there is something of. `rows`: the radios of the hardware list, whose
    Reticulum settings are read. Raises one of READ_ERRORS when a place cannot be read."""
    from .lifecycle import Lifecycle  # here: lifecycle itself leads to this module
    local = _load_runtime_toml(paths, _local(paths))
    records, _issues, state = Lifecycle(paths, (), None, None).owned_inventory()
    if state == "unsafe":
        raise PathContainmentError("the folder of the launch records (state/owned) cannot be read")
    hits = [(rid, "files", rel) for rid, rel in on_disk(paths)]
    for key, value in (local.get("stackweb") or {}).items():
        page = (_split_stackweb_key(key) or ("",))[0]
        if commands.is_rid(rid := page.partition("@")[2]):
            hits.append((rid, "page_keys", key))
            if key.endswith("_port") and str(value) not in ("", "0"):
                hits.append((rid, "pages_on", page))
    hits += [(m[1], "ticks", t) for t in _ticks(local) if (m := re.search(rf"-{_RID}\.tcp-\d+$", t))]
    hits += [(r["rid"], "records", r) for r in records if commands.is_rid(r.get("rid"))]
    for row in rows:
        saved = _stack_config_path(paths, reticulum_members.STACK_ID, commands.Instance(row.id))
        owner = _load_runtime_toml(paths, saved).get(instances.MEMBER_OF)
        if commands.is_rid(owner) and owner != row.id:
            hits.append((owner, "joined", row.id))
    found: dict = {}
    for rid, kind, what in hits:
        found.setdefault(rid, {}).setdefault(kind, []).append(what)
    return {rid: RadioData(**{kind: tuple(v) for kind, v in kinds.items()}) for rid, kinds in found.items()}


def _ticks(local: dict) -> tuple:
    return tuple(_split_csv((local.get("firewall") or {}).get("allow_endpoints", "")))


def delete(svc, rid: str, data: RadioData) -> list:
    """Delete `data` of radio `rid`, under the config lock the caller holds -> what could not be deleted, each with
    its reason. One failure never stops the rest."""
    failed = []

    def attempt(what, fn, *args, **kw):
        try:
            if fn(*args, **kw) is False:
                failed.append(what)
        except (*READ_ERRORS, ValueError) as exc:
            failed.append(f"{what} ({exc})")

    if data.page_keys or data.ticks:
        attempt("config/local.toml", _forget_local, svc._paths, data)
    for rec in data.records:
        attempt(f"state/owned/{rec['_path'].rsplit('/', 1)[-1]}", svc._lifecycle()._remove_record, rec)
    if data.joined:
        attempt("the Reticulum settings of " + ", ".join(data.joined), reticulum_members.clear_joined, svc, rid,
                hold_lock=False)
    for rel in data.files:
        attempt(rel, source_fs.rmtree_at, svc._paths, svc._paths.runtime_root / rel, allow_ipc=True)
    svc._invalidate_config()
    return failed


def _forget_local(paths, data: RadioData) -> None:
    """The saved web pages and the firewall ticks, in one write; every other key stays."""
    tables = {"stackweb": dict.fromkeys(data.page_keys)} if data.page_keys else {}
    if data.ticks:
        left = [t for t in _ticks(_load_runtime_toml(paths, _local(paths))) if t not in data.ticks]
        tables["firewall"] = {"allow_endpoints": ",".join(left)}
    _write_local_tables(paths, _local(paths), tables)
