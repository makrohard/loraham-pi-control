"""The parts that LHPC downloads as a release: their Manual Pin is a version number, not a commit sha (manual_pin.py).

A number is looked up before it is saved, at the place its download is checked against: the registry's sha256 of the web
client's files (for a version without a container GitHub's of its archive), Graywolf's own checksums.txt, PyPI's list of
files. A release without a checksum is refused. Known working has Meshtastic's web client and command line tool at a
commit, not at a release. The client's number there names the commit (2.8.3.8-gc78abda7). What is said of the tool's number
here holds for its commit, which `tool_version` reads from pip's record.

The number IN EFFECT is a record of its own (`RECORD`), written once a build on the lane Manual has succeeded and removed by
every other lane: for a downloaded part it is what the checkout is for a repository. `effective` puts it into the build steps, the
recorded inputs and the marker name, so a build follows it; a pin that is only saved changes nothing on the box.
`manifest_stacks` keeps the numbers of Known working."""
from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import json
import os
import re
import secrets

from . import instances, jobresult, reslock, runtime_fs, stable_lane, validators
from .paths import PathContainmentError
from .service_base import (
    TXN_BLOCKED_REMEDY,
    ActionResult,
    AdmissionRefused,
    SourceTxnBlocked,
    admission_refusal,
    busy_remedy,
)

LANE = "manual"
GRAYWOLF, WEB, TOOL, SIDEBAND = "graywolf", "meshtastic-web", "meshtastic-cli", "sideband"
_PYPI = {TOOL: "meshtastic", SIDEBAND: "sbapp"}
NUMBERED = (GRAYWOLF, WEB, TOOL, SIDEBAND)
RECORD = "state/version-pins.json"
_BUILDING = contextvars.ContextVar("lhpc_version_building", default=None)    # {part: entry} of the build that runs here
_CARRIER = {TOOL: "meshtastic"}                # the component whose build installs the part, when it is not the part itself


def is_numbered(cid: str) -> bool:
    """Whether the pin of the component `cid` is a version number."""
    return cid in NUMBERED


def is_downloaded(cid: str | None) -> bool:
    """Whether the component `cid` is a download as a whole. Sideband's program goes into a checkout."""
    return cid in (GRAYWOLF, WEB, TOOL)


def normalize(components, pins: dict) -> tuple[dict, list]:
    """The numbers among the submitted `pins` of `components` → (patch, errors); a blank clears."""
    patch, errors = {}, []
    for c in components:
        if is_numbered(c.id) and c.id in pins:
            try:
                patch[c.id] = validators.version_number(pins[c.id])
            except validators.ValidationError as exc:
                errors.append(f"{c.name}: {exc}")
    return patch, errors


def number_of(config, comp) -> str:
    """The number saved for `comp`, "" without one. A value that is no number (edited by hand) is none."""
    try:
        return validators.version_number(config.pins.get(comp.id, "")) if is_numbered(comp.id) else ""
    except validators.ValidationError:
        return ""


def _get(run, url: str, *flags: str) -> tuple[str, str]:
    """One GET: (HTTP code, "" when the call itself failed; body)."""
    out = stable_lane.api_run(run, url, 10, 12.0, "-sSL", "-w", "\n%{http_code}", *flags)
    body, _, code = (out.stdout or "").rpartition("\n")
    return (code if out.returncode == 0 else ""), body


def _not_asked(where: str, number: str, code: str) -> str:
    return f"{where} could not be asked for version {number}{f' (HTTP {code})' if code else ''}: try again later"


_REGISTRY = "ghcr.io/meshtastic/web"
# The registry refuses a request that does not accept its index formats, and one without a token; it takes any token.
_REGISTRY_FLAGS = ("-H", "Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, "
                         "application/vnd.oci.image.manifest.v1+json, application/vnd.docker.distribution.manifest.v2+json",
                   "-H", "Authorization: Bearer QQ==")


def _web_layer(run, number: str) -> tuple[str, str]:
    """(HTTP code, "404" when upstream has no container of this version; the sha256 of its layer with the web client, "" when
    the answers name none or more than one). The container's own history says which layer the client was added with. The files
    are the same for every processor; LHPC's pin is the arm64 container's."""
    host, _, name = _REGISTRY.partition("/")
    code, body = _get(run, f"https://{host}/v2/{name}/manifests/v{number}", *_REGISTRY_FLAGS)
    if code != "200":
        return code, ""
    try:
        arm = [m["digest"] for m in json.loads(body)["manifests"]
               if (m["platform"]["os"], m["platform"]["architecture"]) == ("linux", "arm64")]
        code, body = _get(run, f"https://{host}/v2/{name}/manifests/{arm[0]}", *_REGISTRY_FLAGS)
        image = json.loads(body) if code == "200" else {}
        if image:
            code, body = _get(run, f"https://{host}/v2/{name}/blobs/{image['config']['digest']}", *_REGISTRY_FLAGS)
        if code != "200":
            return "" if code == "404" else code, ""                # half an answer: the version is there
        steps = [h["created_by"] for h in json.loads(body)["history"] if not h.get("empty_layer")]
        found = [layer["digest"].removeprefix("sha256:") for step, layer in zip(steps, image["layers"], strict=True)
                 if re.match(r"ADD \S*/web/dist \.(\s|$)", step)]
    except (ValueError, KeyError, TypeError, IndexError, AttributeError):
        found = []
    return "200", found[0] if len(found) == 1 else ""


def lookup(run, cid: str, number: str) -> tuple[str, str]:
    """(why `number` cannot be installed for `cid`, "" when that release can be downloaded and checked; the sha256 of the
    web client's download, which its fetch script is given)."""
    if cid == WEB:
        code, sha = _web_layer(run, number)
        if code == "200":
            return ("", sha) if validators.is_hex(sha, 64) else (
                f"{_REGISTRY} gave no usable answer for version {number}: try again later", "")
        if code != "404":
            return _not_asked(_REGISTRY, number, code), ""
    if cid in _PYPI:
        where, url = "PyPI", f"https://pypi.org/pypi/{_PYPI[cid]}/{number}/json"
    elif cid == WEB:
        where, url = "github.com/meshtastic/web", f"https://api.github.com/repos/meshtastic/web/releases/tags/v{number}"
    else:
        where = "github.com/chrissnell/graywolf"
        url = f"https://{where}/releases/download/v{number}/checksums.txt"
    code, body = _get(run, url)
    if code == "404":
        return f"{where} has no version {number}", ""
    if code != "200":
        return _not_asked(where, number, code), ""
    if cid == GRAYWOLF:
        arch = run(["dpkg", "--print-architecture"], timeout=10.0)
        deb = f"graywolf_{number}_{arch.stdout.strip()}.deb"
        names = {ln.split()[1].lstrip("*").removeprefix("./") for ln in body.splitlines()
                 if len(ln.split()) == 2 and validators.is_hex(ln.split()[0], 64)}
        return ("" if arch.returncode == 0 and deb in names else f"version {number} has no package for this box, or no checksum for it"), ""
    try:
        found = json.loads(body)
        if cid in _PYPI:                                    # pip checks each file against PyPI's own sha256
            if (name := found["info"]["version"]) != number:                       # it answers for 2.7 with 2.7.0
                return f"{where} names it {name}, not {number}: please enter it like that", ""
            return ("" if found["urls"] else f"version {number} has nothing to download at {where}"), ""
        sums = [str(a.get("digest") or "") for a in found["assets"] if a["name"] == "build.tar"]
    except (ValueError, KeyError, TypeError):
        return f"{where} gave no usable answer for version {number}: try again later", ""
    sha = sums[0].removeprefix("sha256:") if sums and sums[0].startswith("sha256:") else ""
    return ("", sha) if validators.is_hex(sha, 64) else (
        f"{where} states no checksum for version {number}, so its download could not be checked", "")


def refused(run, config, stacks, patch: dict) -> list:
    """The lines that refuse a save: each number that it sets anew is looked up. `patch`: normalized ("" clears)."""
    return [f"{c.name}: {why}" for st in stacks for c in st.components
            if is_numbered(c.id) and (number := patch.get(c.id)) and number != number_of(config, c)
            and (why := lookup(run, c.id, number)[0])]


# ---- the number in effect ----------------------------------------------------------------------

def in_effect(paths) -> dict:
    """{part: {"version", "sha256"}} of the parts on the lane Manual; version "" = without a pin, Known working. A build of
    `build_at` sees its own number here, which is recorded when it has succeeded."""
    return {cid: n for cid, n in {**_recorded(paths), **(_BUILDING.get() or {})}.items() if n is not None}


def _recorded(paths) -> dict:
    """The record; one that cannot be read is none."""
    try:
        return _entries(paths)
    except (OSError, PathContainmentError):
        return {}


def _entries(paths) -> dict:
    """The entries on the disk, {} without the file. A damaged one is none, and so is a file that is no JSON."""
    out = {}
    try:
        rec = json.loads(runtime_fs.read_text_regular(paths, paths.under(*RECORD.split("/")), max_bytes=4096))
    except (FileNotFoundError, ValueError):
        return out
    for cid in NUMBERED:
        with contextlib.suppress(ValueError, KeyError, TypeError):
            out[cid] = {"version": validators.version_number(rec[cid]["version"]), "sha256": str(rec[cid]["sha256"])}
    return out


def signature(paths):
    """What tells one state of the record from another; None without one. Asked at every `stacks()`, hundreds of times for
    a page: `paths.under`, which resolves links, is left to the read of the record."""
    try:
        st = os.stat(paths.runtime_root / RECORD)
        return st.st_ino, st.st_size, st.st_mtime_ns
    except OSError:
        return None


def leave(paths, cid: str) -> None:
    """Every other lane: `cid` is at the number that the lane names."""
    if cid in NUMBERED and cid in _entries(paths):           # unreadable: raises, the caller says so
        _write(paths, cid, None)


def drop(paths, cids, out: list) -> bool:
    """`leave` for the parts that a purge or an uninstall removed. A record that cannot be written is a line in `out`."""
    try:
        for cid in cids:
            leave(paths, cid)
        return True
    except (OSError, PathContainmentError) as exc:
        out.append(f"  [fail] {RECORD}: {exc}")
        return False


def forget_removed(svc, out: list) -> bool:
    """After an uninstall: a part that went with it is installed again on its usual lane. The web client and Graywolf stay on
    the box, and on their lane; `clean` removes them."""
    on_lane = in_effect(svc._paths)
    gone = [TOOL] if TOOL in on_lane and not tool_version(svc._paths) else []
    if SIDEBAND in on_lane and not svc._source_present(manifest_part(svc, SIDEBAND)):
        gone.append(SIDEBAND)
    return drop(svc._paths, gone, out)


def _write(paths, cid: str, entry) -> None:
    with reslock.operation_lock(paths, "version-pins", "write", cid, blocking=True):
        rec = {**_entries(paths), cid: entry}                # unreadable: refused, the other parts' entries stay
        runtime_fs.atomic_write(paths, paths.under(*RECORD.split("/")),
                                json.dumps({k: v for k, v in rec.items() if v is not None}, indent=1) + "\n")


def stacks_of(svc, base: tuple) -> tuple:
    """`base`, the manifest's stacks of the service `svc`, with the numbers in effect. The record is looked at every time:
    another process may have written it."""
    if (sig := (signature(svc._paths), _BUILDING.get())) == (None, None):
        return base
    kept = getattr(svc, "_stacks_in_effect", None)
    if kept is None or kept[0] != sig or kept[1] is not base:
        kept = svc._stacks_in_effect = (sig, base, effective(base, in_effect(svc._paths)))
    return kept[2]


def manifest_stacks(svc) -> tuple:
    """The stacks as the manifest names them: for a reader that means Known working."""
    svc.stacks()                               # reads the manifest once
    return svc._stacks


def manifest_part(svc, cid: str):
    """The component `cid` as the manifest names it."""
    return next(c for st in manifest_stacks(svc) for c in st.components if c.id == cid)


def effective(stacks: tuple, numbers: dict) -> tuple:
    """`stacks` with the numbers in effect in the components that install them."""
    by_carrier = {_CARRIER.get(cid, cid): (cid, n) for cid, n in numbers.items() if n["version"]}
    if not by_carrier:
        return stacks
    return tuple(dataclasses.replace(st, components=tuple(
        _at(c, *by_carrier[c.id]) if c.id in by_carrier else c for c in st.components))
        if any(c.id in by_carrier for c in st.components) else st for st in stacks)


def _required(cid: str, token: str) -> str:
    """The number, or the commit, at which the pip requirement `token` installs the part `cid`; "" for any other token."""
    found = re.fullmatch(re.escape(_PYPI.get(cid, "")) + r"(?:==|@git\+https://[^@\s]+@)([^@\s]+)", token)
    return found[1] if found and cid in _PYPI else ""


def known_working(comp, cid: str) -> str:
    """The number, or the commit, that the manifest names for the part `cid`, which the build of `comp` installs."""
    for step in comp.build_steps:
        argv = [str(t) for t in step.get("argv", ())]
        if number := next(filter(None, (_required(cid, tok) for tok in argv)), ""):
            return number
        if cid in (GRAYWOLF, WEB) and len(argv) > 3 and argv[1].endswith((f"/{cid}-fetch.sh", f"/{cid}-assets.sh")):
            return argv[3]
    return ""


def _at(comp, cid: str, entry: dict):
    """`comp` with `entry`'s number of `cid` in place of the manifest's."""
    old, new = known_working(comp, cid), entry["version"]
    if not old or old == new:
        return comp
    name = _PYPI.get(cid, "")

    def step_at(step: dict) -> dict:
        argv, env = list(step.get("argv", ())), {}
        if not name:                           # a part that is its own component has one step, the fetch
            argv[3:] = [new, entry["sha256"] if cid == WEB else "--from-upstream"]
            env = {"GRAYWOLF_BASE_URL": ""} if cid == GRAYWOLF else {}     # a local copy would bring its own checksums
        elif any(_required(cid, t) for t in argv):
            argv = [f"{name}=={new}" if _required(cid, t) else t for t in argv]
        else:
            return step
        out = {**step, "argv": argv, **({"env": {**step.get("env", {}), **env}} if env else {})}
        if "announce" in step:
            out["announce"] = step["announce"].replace(old, new).replace("LHPC pin", "your pin")
        return out
    return dataclasses.replace(
        comp, build_steps=tuple(step_at(st) for st in comp.build_steps),
        build_marker=comp.build_marker.replace(f"-built-{old}", f"-built-{new}"),
        # Sideband's. The tool's stays the manifest's: a binary install's receipt holds that file's hash.
        build_inputs=tuple((n, new if n == name else v) for n, v in comp.build_inputs))


# ---- the lane Manual of a part (each function takes the ControllerService) ---------------------

def wanted(svc, cid: str) -> tuple[str, str]:
    """(the number that the lane Manual installs for `cid`, where it is from): the saved pin, else Known working's."""
    if own := number_of(svc.config(), manifest_part(svc, cid)):
        return own, "your pin"
    return known_working(manifest_part(svc, _CARRIER.get(cid, cid)), cid), "no pin set: Known working"


def behind(svc, cid: str, installed: str) -> bool | None:
    """On the lane Manual: whether an update of `cid` changes the `installed` version, or only whose number it is: the user's
    stays when LHPC's moves on. None on another lane."""
    own = in_effect(svc._paths).get(cid)
    return None if own is None else (installed != wanted(svc, cid)[0]
                                     or own["version"] != number_of(svc.config(), manifest_part(svc, cid)))


def state_on_lane(svc, cid: str, state: dict) -> dict:
    """`state`, {installed, pinned, has_update} by LHPC's pin, as it reads for a part on the lane Manual: by the user's pin,
    with `manual`, where that number is from. On another lane it is returned unchanged."""
    if (moved := behind(svc, cid, state["installed"])) is None:
        return state
    number, origin = wanted(svc, cid)
    return {**state, "pinned": number, "has_update": bool(state["installed"]) and moved, "manual": origin}


def lane_list(svc, app: str) -> dict:
    """`manual_pin.lane_list` of an app that is a download as a whole (Graywolf). At Known working already, or newer, it is
    offered Manual alone, and nothing without a pin: there is no update to that number."""
    state, lane = svc.fetched_version_state(app), LANE if app in in_effect(svc._paths) else svc.BINARY_CHANNEL
    there = lane != LANE and state["installed"] and not state["has_update"]
    if there and not number_of(svc.config(), manifest_part(svc, app)):
        return {"choices": (), "start": "", "lanes": [lane]}
    return {"choices": (LANE,) if there else (svc.BINARY_CHANNEL, LANE), "start": LANE if there else lane, "lanes": [lane]}


def build_at(svc, cid: str, entry, build, succeeded=lambda res: res.ok):
    """Run `build` with `entry` in effect for `cid` (None: the manifest's number). It is recorded once the build has
    `succeeded`: until then, after a failure and after a power cut the record names what is installed."""
    token = _BUILDING.set({**(_BUILDING.get() or {}), cid: entry})
    try:
        res = build()
    finally:
        _BUILDING.reset(token)
    if not succeeded(res):
        return res
    try:
        if entry != _entries(svc._paths).get(cid):           # unreadable: said below, also on the way back from Manual
            _write(svc._paths, cid, entry)
        return res
    except (OSError, PathContainmentError) as exc:
        why = f"installed, but its version number was not recorded ({RECORD}: {exc}): please run this again"
        return dataclasses.replace(res, **({"ok": False, "summary": f"{cid}: {why}"} if isinstance(res, ActionResult) else
                                           {"status": "failed", "detail": why}))


def sideband_number(svc) -> str:
    """The number of Sideband's program that its next build installs."""
    own = in_effect(svc._paths).get(SIDEBAND, {}).get("version")
    return own or known_working(manifest_part(svc, SIDEBAND), SIDEBAND)


def on_manual(svc, comp) -> str:
    """What a plan of the lane Manual says of Sideband's program, behind the commit of its source; "" for every other part."""
    return "; its program: version {} ({})".format(*wanted(svc, SIDEBAND)) if comp.id == SIDEBAND else ""


def adopt(svc, comp, lane: str, fetch):
    """`fetch`, which brings the source of `comp` to `lane` and answers as `Installer.adopt_source` does. The number of
    Sideband's program goes with its source: one that cannot be installed moves neither, and the build that follows an
    update installs it. A source that stays where it is keeps its number."""
    if comp.id != SIDEBAND:
        return fetch()
    from .install import PlanAction, new_source_active
    own = number_of(svc.config(), comp) if lane == LANE else ""
    if own and (why := lookup(svc._system.runner.run, SIDEBAND, own)[0]):
        return PlanAction("adopt", comp.source.path, "", status="failed", detail=f"nothing changed: {why}")
    return build_at(svc, SIDEBAND, {"version": own, "sha256": ""} if lane == LANE else None, fetch,
                    lambda act: act.status == "done" or new_source_active(act))


def install(svc, cid: str, apply: bool, build, expected: str | None = None) -> ActionResult:
    """`lhpc update <cid> --source manual`: `build` runs with the number of the lane in effect. The number is asked for
    once more, as it was saved some time ago; one that cannot be installed changes nothing, and neither does another one than
    the plan had (`expected`, its `pins`)."""
    from . import manual_pin, update_plan
    from .binary_install import read_journal
    config, comp, (number, origin) = svc.config(), manifest_part(svc, cid), wanted(svc, cid)
    pins = manual_pin.confirmation(config, manifest_stacks(svc), [comp])
    cmd = f"lhpc update {cid} --source {LANE} --yes"
    if not apply:
        return ActionResult(True, f"Plan: install {comp.name} {number} ({origin}).", next_commands=[cmd],
                            data={"changes": 1, "pins": pins})
    if expected not in (None, pins):
        return update_plan.pins_refusal("update", cid, cmd.removesuffix(" --yes"), [f"  {cid}: {number} ({origin})"])
    own = number_of(config, comp)
    why, sha = lookup(svc._system.runner.run, cid, own) if own else ("", "")
    if why and not (cid == TOOL and read_journal(svc._paths)[1] != "absent"):     # a stopped one is undone first, by `build`
        return ActionResult(False, f"{comp.name} was not changed: {why}.", next_commands=[cmd])
    return build_at(svc, cid, {"version": own, "sha256": sha}, build)


def install_manual(svc, cid: str, apply: bool, on_admit, expected: str | None = None) -> ActionResult:
    """`lhpc install <cid> --source manual`: the same as its update. `on_admit` as in `ControllerService.build`."""
    if cid == WEB:
        from . import web_client
        return web_client.install(svc, LANE, apply, on_admit, expected)
    if cid == TOOL:
        return update_tool(svc, LANE, apply, on_admit, expected)
    return update_release(svc, cid, LANE, apply, True, on_admit, expected)


def update_release(svc, target: str, source: str, apply: bool, build: bool, on_admit=None, expected=None) -> ActionResult:
    """`lhpc update` of an app that is a fetched release and has no checkout (Graywolf): `binary` is the pinned release
    its build fetches, `stable` the one that the upstream check found, `manual` the user's. With `build=False` the caller
    builds: a build that fails there leaves the number in effect, and the app reads "not built"."""
    def fetch() -> ActionResult:
        return (svc.build(target, apply=apply, on_admit=on_admit) if build or not apply else
                ActionResult(True, f"'{target}' needs its build.", data={"needs_build": [target]}))
    if source == "stable":
        return svc.graywolf_upstream_update(target, apply=apply)
    if source == LANE:
        return install(svc, target, apply, fetch, expected)
    if source == svc.BINARY_CHANNEL:
        if apply:
            return build_at(svc, target, None, fetch)
        if target not in in_effect(svc._paths):
            return fetch()
        comp = manifest_part(svc, target)
        return ActionResult(True, f"Plan: install {comp.name} {known_working(comp, target)} (Known working).",
                            next_commands=[f"lhpc update {target} --source binary --yes"], data={"changes": 1})
    return ActionResult(
        False, f"'{target}' has no compiled lane — its release is fetched, not built from a checkout.",
        data={"refusal": "no_compiled_lane"},
        details=["  the pinned release: --source binary; the newest upstream release: --source stable; your own pin: "
                 "--source manual"],
        next_commands=[f"lhpc update {target} --source {s} --yes" for s in (svc.BINARY_CHANNEL, "stable")])


# ---- an app whose web client and command line tool are downloaded on their own (Meshtastic) ------

def installed(svc, cid: str) -> str:
    """The version of the part that is on the box, "" without one."""
    from . import web_client
    if cid == GRAYWOLF:
        return svc.fetched_version_state(cid)["installed"]
    return tool_version(svc._paths) if cid == TOOL else web_client.read_provenance(svc._paths).get("web_version", "")


def _from_a_channel(svc, cid: str) -> bool:
    """The part is on Latest stable or Development. The same version number of a web client is another build there."""
    from . import web_client
    if cid == GRAYWOLF:
        now = svc.fetched_version_state(cid)                   # newer than LHPC's pin; on Manual another number is an update
        return now["installed"] not in ("", now["pinned"]) and not now["has_update"]
    return cid == WEB and web_client.selector(web_client.read_provenance(svc._paths)) in ("stable", "dev")


def _target(svc, cid: str, lane: str) -> tuple[str, str]:
    return wanted(svc, cid) if lane == LANE else (known_working(manifest_part(svc, _CARRIER.get(cid, cid)), cid), "Known working")


def app_parts(svc, app: str) -> tuple:
    """The parts of `app` that are downloaded at a number of their own beside it, as the manifest has them."""
    return tuple(manifest_part(svc, c.id) for st in svc.stacks() if st.id == app for c in st.components if c.id in (WEB, TOOL))


def follows(svc, app: str) -> bool:
    """A part of `app` that is a version number is on the lane Manual."""
    on_lane = in_effect(svc._paths)
    return any(c.id in on_lane for st in svc.stacks() if st.id == app for c in st.components)


def app_moves(svc, app: str, lane: str, auto: bool = False) -> list:
    """[(part, its lane, its number)]: what an install or update of `app` does with the parts that have a number of their own. `lane`:
    the one asked for, "" = as installed. Manual takes all of them, every other lane brings back the ones on Manual.
    `auto`, Auto-install, moves on its own only what the user pinned: a web client from Latest stable or Development
    without a pin stays, and so does a part on Manual when another lane is chosen, unless it is at Known working already."""
    out, on_lane = [], in_effect(svc._paths)
    for cid in (GRAYWOLF,) if auto and app == GRAYWOLF else (c.id for c in app_parts(svc, app)):
        if lane == LANE or (not lane and cid in on_lane):
            now = installed(svc, cid) or on_lane.get(cid, {}).get("version") or _target(svc, cid, "")[0]
            pinned = number_of(svc.config(), manifest_part(svc, cid))
            if behind(svc, cid, now) is not False and not (
                    auto and not pinned and _from_a_channel(svc, cid)):
                out.append((cid, LANE, _target(svc, cid, LANE)[0]))
        elif lane and cid in on_lane and not (auto and installed(svc, cid) != _target(svc, cid, lane)[0]):
            out.append((cid, svc.BINARY_CHANNEL, _target(svc, cid, lane)[0]))
    return out


def built_moves(svc, app: str, lane: str, fresh: bool, auto: bool = False) -> list:
    """`app_moves` of an app whose sources are installed or updated; without `app`, a run over all of them, of each one that is
    not on its binary and that is installed already (or `fresh`: also one that is not)."""
    return [m for st in svc.stacks() if st.id == app or (not app and not svc.on_binary_channel(st.id) and (
        fresh or svc.is_installed(st.id))) for m in app_moves(svc, st.id, lane, auto)]


def confirmed(svc, config, moves) -> list:
    """What the user confirms for each of `moves` with their app (`manual_pin.confirmation`): its pin as `config` has it, or
    the lane and the number that it goes back to."""
    return [f"{cid} {number_of(config, manifest_part(svc, cid)) if lane == LANE else f'{lane} {number}'}" for cid, lane, number in moves]


def with_app(svc, moves, apply: bool, res: ActionResult) -> ActionResult:
    """`res`, the plan or the result of the app, with `moves`: the plan names them, and each counts as a change; after the
    app they are carried out."""
    if not res.ok or not moves:
        return res
    return follow_app(svc, moves, res) if apply else dataclasses.replace(
        res, details=[*res.details, *app_plan(svc, moves)], data={**res.data, "changes": int(res.data.get("changes", 0)) + len(moves)})


def app_plan(svc, moves: list) -> list:
    """The lines of `moves` in the plan of their app."""
    out = []
    for cid, lane, _ in moves:
        have, (number, origin) = installed(svc, cid), _target(svc, cid, lane)
        out.append(f"  {cid}: " + (f"at {number} ({origin}), nothing is downloaded" if have == number and not _from_a_channel(svc, cid)
                                   else f"{f'from {have} to' if have else 'installs'} {number} ({origin})"))
    return out


def follow_app(svc, moves: list, res: ActionResult) -> ActionResult:
    """`res`, the result of an app that was installed or updated, with that of `moves` behind it. A part that is not on the box
    yet gets its number put in effect: the build of its app brings it, and beside a binary it is downloaded here. A pin that
    the user changed meanwhile is not the confirmed one: that part stays. `parts_failed` names the ones that failed: the app
    itself is on the box and still gets its build."""
    from . import manual_pin
    failed, retries = [], []
    for cid, lane, number in moves:
        pins = manual_pin.confirmation(svc.config(), manifest_stacks(svc), [manifest_part(svc, cid)])     # before the comparison
        try:
            part = _move(svc, cid, lane, pins) if _target(svc, cid, lane)[0] == number else ActionResult(
                False, f"not changed: its pin changed after the plan ({number} then).",
                next_commands=[f"lhpc update {cid} --source {lane} --yes"])
        except (reslock.ResourceBusy, OSError, PathContainmentError) as exc:
            part = ActionResult(False, f"not changed: {exc}", next_commands=[f"lhpc update {cid} --source {lane} --yes"])
        res = dataclasses.replace(res, details=[
            *res.details, f"  [{'done' if part.ok else 'failed'}] {cid}: {part.summary}", *part.details])
        if not part.ok:
            failed.append(cid)
            retries += part.next_commands
    if not failed:
        return res
    return dataclasses.replace(
        res, ok=False, summary=f"{res.summary.rstrip('.')}, but {' and '.join(failed)} failed." if res.ok else res.summary,
        next_commands=list(dict.fromkeys([*retries, *res.next_commands])), data={**res.data, **({"parts_failed": failed} if res.ok else {})})


def _move(svc, cid: str, lane: str, pins: str) -> ActionResult:
    """`pins`: of the number that was compared with the plan. A pin that is saved from then on is refused by `install`."""
    from . import web_client
    have, number = installed(svc, cid), _target(svc, cid, lane)[0]
    if cid != GRAYWOLF and (have or (cid == WEB and svc.on_binary_channel(_CARRIER[TOOL]))) and (have != number or _from_a_channel(svc, cid)):
        return web_client.install(svc, lane, True, None, pins) if cid == WEB else update_tool(svc, lane, True, None, pins)
    return _put_in_effect(svc, cid, lane, have, number, pins)


def _put_in_effect(svc, cid: str, lane: str, have: str, number: str, pins: str) -> ActionResult:
    from . import web_client

    def record() -> ActionResult:
        if have and cid == WEB:
            with web_client.lock(svc._paths):
                web_client.record_binary(svc)
        return ActionResult(True, f"at {number}, nothing was downloaded." if have == number else f"its build installs {number}.")
    return install(svc, cid, True, record, pins) if lane == LANE else build_at(svc, cid, None, record)


# ---- the Meshtastic command line tool alone -----------------------------------------------------

def tool_version(paths) -> str:
    """The version of the managed command line tool, from its package record, or the commit when pip installed it from one,
    since that carries the number of the release before it; "" when it is not installed. A record of a commit that cannot
    be read gives the number with "(unknown commit)", which equals no pin."""
    site = paths.under("build", "tools", "meshtastic-cli", ".venv", "lib")
    for d in sorted(site.glob("python3*/site-packages/meshtastic-*.dist-info")):
        number, commit = d.name[len("meshtastic-"):-len(".dist-info")], ""
        try:
            commit = json.loads(runtime_fs.read_text_regular(paths, d / "direct_url.json", max_bytes=4096))["vcs_info"]["commit_id"]
        except FileNotFoundError:
            return number                                      # a release from PyPI
        except (OSError, PathContainmentError, ValueError, KeyError, TypeError):
            pass
        return commit if validators.is_hex(commit, 40) else f"{number} (unknown commit)"
    return ""


def update_tool(svc, source: str, apply: bool, on_admit=None, expected=None) -> ActionResult:
    """`lhpc update meshtastic-cli`: the tool goes to the user's pin on `manual`, else to Known working. Meshtastic itself,
    installed from Binary or built, stays as it is."""
    from .binary_install import read_journal
    source = source or (LANE if TOOL in in_effect(svc._paths) else "pinned")
    cmd = f"lhpc update {TOOL} --source {source} --yes"
    comp = manifest_part(svc, TOOL)
    if source not in (LANE, "pinned", svc.BINARY_CHANNEL):
        return ActionResult(False, f"{comp.name} has no '{source}' version: it is Known working (pinned) or your own pin "
                                   "(manual).", next_commands=[f"lhpc update {TOOL} --source {s} --yes" for s in ("pinned", LANE)])
    if not svc.is_installed(_CARRIER[TOOL]) and read_journal(svc._paths)[1] == "absent":     # else: undone first, below
        return _no_meshtastic(comp)
    if source == LANE:
        return install(svc, TOOL, apply, lambda: _reinstall_tool(svc, cmd, on_admit), expected)
    if not apply:
        carrier = manifest_part(svc, _CARRIER[TOOL])
        return ActionResult(True, f"Plan: install {comp.name} {known_working(carrier, TOOL)} (Known working).",
                            next_commands=[cmd], data={"changes": 1})
    return build_at(svc, TOOL, None, lambda: _reinstall_tool(svc, cmd))


def _no_meshtastic(comp) -> ActionResult:
    return ActionResult(False, f"{comp.name} comes with Meshtastic, which is not installed.",
                        next_commands=[f"lhpc install {_CARRIER[TOOL]} --yes"])


def _reinstall_tool(svc, cmd: str, on_admit=None) -> ActionResult:
    """The tool's own build steps, inside the transaction of a binary install (binary_install.py): the previous folder is
    put back when a step fails, and by the next run after a stop in the middle."""
    from . import binary_install as bi
    stack, name = _CARRIER[TOOL], manifest_part(svc, TOOL).name
    sources = sorted({manifest_part(svc, stack).source.path, *svc._binary_source_paths(stack)})
    try:
        with (svc._admission_guard("update", TOOL), svc._config_stable(exclusive=True),
              svc._source_operation_guard(sources, op="update")):
            if on_admit is not None and not on_admit():
                return jobresult.superseded(f"{name} was not changed: this job was superseded before it started.")
            if running := svc._binary_running_components(stack):
                return ActionResult(False, f"{name} was not changed: Meshtastic is running and uses it.",
                                    details=[f"  running: {', '.join(running)} — stop them first"],
                                    next_commands=[f"lhpc stack stop {k} --yes" for k in instances.stop_keys(svc, stack)])
            ok, why = svc.binary_recover(sources_locked=True)
            receipt, unread = svc._receipt_backup(stack) if ok else (None, "")
            if why := unread or ("" if ok else why):
                return svc._binary_blocked(stack, why)
            if not svc.is_installed(stack):
                return _no_meshtastic(manifest_part(svc, TOOL))
            txn = secrets.token_hex(8)
            bi.open_txn(svc._paths, stack, txn, old_receipt=receipt)
            try:
                svc._binary_provision(stack, None, (), txn)
                if not bi.commit(svc._paths):
                    raise bi.BinaryInstallError("could not finish the install — check state/binary/install.journal.json")
            except BaseException as exc:
                undone, why = svc.binary_recover(sources_locked=True)
                if undone or not isinstance(exc, Exception):
                    raise
                return ActionResult(False, f"{name} is not installed now: {exc}", next_commands=[cmd],
                                    details=[f"  the previous one could NOT be put back: {why}; the next run tries it again"])
    except AdmissionRefused as refused_:
        return admission_refusal(refused_)
    except (reslock.ResourceBusy, SourceTxnBlocked) as busy:
        return ActionResult(False, f"{name} was not changed: {busy}", next_commands=[cmd],
                            details=[TXN_BLOCKED_REMEDY if isinstance(busy, SourceTxnBlocked) else busy_remedy(busy)])
    except (bi.BinaryInstallError, OSError, PathContainmentError) as exc:
        return ActionResult(False, f"{name} was not changed: {exc}", next_commands=[cmd])
    return ActionResult(True, f"Installed {name} {tool_version(svc._paths)}.", next_commands=[f"lhpc status {stack}"])
