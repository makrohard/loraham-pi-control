"""Everything LHPC keeps of one radio, found by the radio's id, and its delete (`lhpc hardware remove`).

Files go by their names, so the data of a stack that is not installed any more is found too. The purge and the backup
use `instances.instance_rels` instead: it works per stack of the manifest."""
from __future__ import annotations

import re
from dataclasses import dataclass

from . import commands, instances, reticulum_members, runtime_fs, source_fs
from .config import (
    ConfigError,
    _load_runtime_toml,
    _parse_firewall,
    _split_stackweb_key,
    _stack_config_path,
    _stackweb_cleared,
    _write_local_tables,
    update_stack_config,
)
from .model import web_pages
from .paths import PathContainmentError

READ_ERRORS = (OSError, ConfigError, PathContainmentError)

_FOLDERS = (("config", "files"), ("config", "secrets"), ("logs",), ("state",))          # each holds one <rid> entry
_PER_INSTANCE = {("config", "stacks"): "toml", ("state", "restart-required"): "json", ("state", "stop-intent"): "json",
                 ("state", "interactive"): "show"}                                      # files <stack>@<rid>.<this>
_RID = f"({commands.RID_PATTERN})"
_NAME = "[a-z0-9_-]+"                                                             # LHPC's own ids and job names


@dataclass(frozen=True)
class RadioData:
    files: tuple = ()          # files and folders, relative to the runtime directory
    page_keys: tuple = ()      # its web pages' keys in [stackweb] of config/local.toml
    ticks: tuple = ()          # its "Allow direct access" ticks: endpoint ids in [firewall] of config/local.toml
    records: tuple = ()        # its launch records
    joined: tuple = ()         # the other radios whose Reticulum joins this radio's node


def on_disk(paths) -> list:
    """(radio id, path) of every radio's files and folders, the path relative to the runtime directory; a link counts
    as itself and is never followed. Only _FOLDERS may hold a folder; elsewhere one of that name is not LHPC's. A
    folder that cannot be read raises."""
    def names(*parts):
        return runtime_fs.scandir_nofollow(paths, paths.under(*parts))

    def matching(parts, pattern, folders=False):
        return [(m[1], "/".join([*parts, n])) for n, link in names(*parts) if (m := re.fullmatch(pattern, n))
                and (folders or link or not paths.under(*parts, n).is_dir())]

    found = [hit for parts in _FOLDERS for hit in matching(parts, _RID, folders=True)]
    for parts, ext in _PER_INSTANCE.items():
        found += matching(parts, rf"{_NAME}@{_RID}\.{ext}")
    found += matching(("logs",), rf"(?:start|web)-{_NAME}-{_RID}(?:\.prev)?\.log")
    found += matching(("state", "jobresults"), rf"web-{_NAME}-{_RID}\.log\.json")
    found += matching(("state",), rf"daemon-feed-floor-{_NAME}-{_RID}")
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
    for key in local.get("stackweb") or {}:
        page = (_split_stackweb_key(key) or ("",))[0]
        if commands.is_rid(rid := page.partition("@")[2]):
            hits.append((rid, "page_keys", key))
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
    return _parse_firewall(local, []).allow_endpoints


def pages_kept(svc, rid: str, rows) -> list:
    """(id under `rid`, new id, name) of each page that is not the radio's own (a fixed-port stack's) and uses the
    settings saved under `rid`. They replace the page's next entry, else they move to the lowest other radio in `rows`,
    the hardware list. A page with neither is left out."""
    left = sorted((r.id for r in rows if r.id != rid), key=commands.rid_number)
    # from the manifest: with every radio of the stack off, `svc.web_pages` has no page of it
    pages = [p for s in svc.stacks() if instances.fixed_ports_only(s) for p in web_pages(s, instances=(None,))]
    return [(old, to[0], p.name) for p in pages
            if (old := f"{p.page_id}@{rid}") in svc.config().stackweb and svc._page_keys(p)[0] == old
            and (to := [*svc._page_keys(p)[1:], *(f"{p.page_id}@{r}" for r in left)])]


def delete(svc, rid: str, data: RadioData, kept=()) -> list:
    """Delete `data` of radio `rid`, under the config lock the caller holds -> what could not be deleted, each with
    its reason. One failure never stops the rest. `kept` (`pages_kept`): the pages whose settings move."""
    from . import webserver
    failed = []

    def attempt(what, fn, *args, **kw):
        try:
            if fn(*args, **kw) is False:
                failed.append(what)
        except (*READ_ERRORS, ValueError) as exc:
            failed.append(f"{what} ({exc})")

    if data.page_keys or data.ticks:
        attempt("config/local.toml", _forget_local, svc._paths, data, kept)
    attempt("state/webserver.json", webserver.forget_pages, svc._paths, rid, {old: new for old, new, _name in kept})
    waiting = svc._ws_apply_pending_policy()
    if waiting and any(p["stack_id"].endswith(f"@{rid}") for p in webserver.saved_pages(waiting)):
        svc._ws_apply_pending_clear()                   # a deferred Apply names its pages: it needs the button again
    for rec in data.records:
        attempt(f"state/owned/{rec['_path'].rsplit('/', 1)[-1]}", svc._lifecycle()._remove_record, rec)
    for other in data.joined:
        attempt(f"the Reticulum settings of {other}", update_stack_config, svc._paths, reticulum_members.STACK_ID,
                {instances.MEMBER_OF: ""}, inst=commands.Instance(other), hold_lock=False)
    for rel in data.files:
        path = svc._paths.runtime_root / rel
        if commands.is_rid(path.name):                                                # its own folder (_FOLDERS)
            attempt(rel, source_fs.rmtree_at, svc._paths, path, allow_ipc=True)
        else:
            attempt(rel, runtime_fs.unlink, svc._paths, path, allow_link=True)
    svc._invalidate_config()
    return failed


def _forget_local(paths, data: RadioData, kept) -> None:
    """The saved web pages and the firewall ticks, in one write; every other key stays. The settings of the `kept`
    pages are saved under their new ids."""
    local = _load_runtime_toml(paths, _local(paths))
    moved = {new + key.removeprefix(old): local["stackweb"][key]
             for old, new, _name in kept for key in data.page_keys if key.startswith(f"{old}_")}
    gone = {**_stackweb_cleared(new for _old, new, _name in kept), **dict.fromkeys(data.page_keys)}
    tables = {"stackweb": {**gone, **moved}} if data.page_keys else {}
    if data.ticks:
        left = [t for t in _ticks(local) if t not in data.ticks]
        by_hand = isinstance(local["firewall"]["allow_endpoints"], list)                 # an entry in it stays one entry
        tables["firewall"] = {"allow_endpoints": left if by_hand else ",".join(left)}
    _write_local_tables(paths, _local(paths), tables)
