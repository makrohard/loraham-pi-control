"""The parts that LHPC downloads as a release: their Manual Pin is a version number, not a commit sha (manual_pin.py).

A number is looked up before it is saved, at the place its download is checked against: GitHub's sha256 of the web
client's archive, Graywolf's own checksums.txt, PyPI's list of files. A release without a checksum is refused."""
from __future__ import annotations

import json

from . import stable_lane, validators

GRAYWOLF, WEB, TOOL, SIDEBAND = "graywolf", "meshtastic-web", "meshtastic-cli", "sideband"
_PYPI = {TOOL: "meshtastic", SIDEBAND: "sbapp"}
NUMBERED = (GRAYWOLF, WEB, TOOL, SIDEBAND)


def is_numbered(cid: str) -> bool:
    """Whether the pin of the component `cid` is a version number."""
    return cid in NUMBERED


def normalize(components, pins: dict) -> tuple[dict, list]:
    """The numbers among the submitted `pins` of `components` → (patch, errors); a blank clears."""
    patch, errors = {}, []
    for c in components:
        if is_numbered(c.id) and c.id in pins:
            try:
                patch[c.id] = validators.version_number(pins[c.id] or "")
            except validators.ValidationError as exc:
                errors.append(f"{c.name}: {exc}")
    return patch, errors


def number_of(config, comp) -> str:
    """The number saved for `comp`, "" without one. A value that is no number (edited by hand) is none."""
    try:
        return validators.version_number(config.pins.get(comp.id, "")) if is_numbered(comp.id) else ""
    except validators.ValidationError:
        return ""


def _get(run, url: str) -> tuple[str, str]:
    """One GET: (HTTP code, "" when the call itself failed; body)."""
    out = stable_lane.api_run(run, url, 10, 12.0, "-sSL", "-w", "\n%{http_code}")
    body, _, code = (out.stdout or "").rpartition("\n")
    return (code if out.returncode == 0 else ""), body


def lookup(run, cid: str, number: str) -> str:
    """Why `number` cannot be pinned for `cid`, "" when that release can be downloaded and checked."""
    if cid in _PYPI:
        where, url = "PyPI", f"https://pypi.org/pypi/{_PYPI[cid]}/{number}/json"
    elif cid == WEB:
        where, url = "github.com/meshtastic/web", f"https://api.github.com/repos/meshtastic/web/releases/tags/v{number}"
    else:
        where = "github.com/chrissnell/graywolf"
        url = f"https://{where}/releases/download/v{number}/checksums.txt"
    code, body = _get(run, url)
    if code == "404":
        return f"{where} has no version {number}"
    if code != "200":
        return f"{where} could not be asked for version {number}" + (f" (HTTP {code})" if code else "") + ": try again later"
    if cid == GRAYWOLF:
        arch = run(["dpkg", "--print-architecture"], timeout=10.0)
        deb = f"graywolf_{number}_{arch.stdout.strip()}.deb"
        names = {ln.split()[1].lstrip("*").removeprefix("./") for ln in body.splitlines() if len(ln.split()) == 2}
        return "" if arch.returncode == 0 and deb in names else f"version {number} has no package for this box"
    try:
        found = json.loads(body)
        if cid in _PYPI:                                    # pip checks each file against PyPI's own sha256
            return "" if found["urls"] else f"version {number} has nothing to download at {where}"
        sums = [str(a.get("digest") or "") for a in found["assets"] if a["name"] == "build.tar"]
    except (ValueError, KeyError, TypeError):
        return f"{where} gave no usable answer for version {number}: try again later"
    return "" if sums and sums[0].startswith("sha256:") else (
        f"{where} states no checksum for version {number}, so its download could not be checked")


def refused(run, config, stacks, patch: dict) -> list:
    """The lines that refuse a save: each number that it sets anew is looked up. `patch`: normalized ("" clears)."""
    return [f"{c.name}: {why}" for st in stacks for c in st.components
            if is_numbered(c.id) and (number := patch.get(c.id)) and number != number_of(config, c)
            and (why := lookup(run, c.id, number))]
