"""`lhpc doctor`'s findings: one record per line doctor reports, with its group, severity and fixes. The CLI text is
`render()` of the findings, the web reads `as_data()`; the
line text lives once, in the finding. No imports from the rest of lhpc."""
from __future__ import annotations

import dataclasses
import re

SEVERITIES = ("ok", "info", "warn", "err")
GROUPS = ("system", "certs", "packages", "hardware", "stacks", "boot", "gps", "maint")
LINKS = ("operator", "gps", "install-stacks", "hardware-usb", "firewall")      # web pages (the web maps them to URLs)
ACTIONS = ("build", "install", "update", "reissue", "repair-integration")     # ops the web maps to its routes
FIX_KINDS = ("run", "copy", "link")
MAX_SCRIPT_LINES = 40      # a longer install script is named in the CLI text, not printed


@dataclasses.dataclass(frozen=True)
class Fix:
    kind: str            # "run" | "copy" | "link"
    target: str          # the command (run/copy: shown and copyable) or one of LINKS (link)
    confirm: bool = False
    action: tuple = ()   # run only: (op, *args), op in ACTIONS, e.g. ("build", "reticulum"); () for copy/link


@dataclasses.dataclass(frozen=True)
class Finding:
    group: str
    key: str             # stable kebab id of the line kind, e.g. "disk", "server-cert", "usb-rule-missing"
    severity: str
    text: str            # the headline as the CLI prints it, without its prefix
    prefix: str = "  "   # exactly what the CLI prints before text: "", "  ", " ", " !", "  ! "
    more: tuple = ()     # continuation lines, exact CLI text
    block: bool = False  # the CLI prints an empty line before it
    fixes: tuple = ()


_RUN = re.compile(r"lhpc (build|install|update) (\S+)")


def run_fix(cmd: str) -> Fix:
    """The one rule: `lhpc build|install|update <stack> [flags]` runs (action (op, stack); the flags stay in the
    command only); anything else (sudo, apt, loginctl ...) is copied."""
    m = _RUN.match(cmd)
    return Fix("run", cmd, action=(m[1], m[2])) if m else Fix("copy", cmd)


def settings_findings(config, unused="") -> list[Finding]:
    """The settings file while it cannot be read, and the operator's callsign, which is not called missing then."""
    op, why = config.operator, config.unreadable
    found = [Finding("system", "settings", "warn", f"settings: cannot be read ({why}); until config/local.toml is repaired, LHPC "
                     "starts, saves and installs nothing; stop, backup, restore, Wi-Fi and its own update go on")] if why else []
    if unused:
        found.append(Finding("system", "settings-entries", "warn", "settings: not used as written in "
                             f"config/local.toml: {unused}"))
    if op.configured:
        found.append(Finding("system", "operator", "ok", f"operator: {op.callsign}"))
    elif not why:
        found.append(Finding("system", "operator", "warn", "operator: not configured (set in runtime config/local.toml)",
                             fixes=(Fix("link", "operator"),)))
    return found


def render(findings, install_cmds) -> list[str]:
    """The CLI lines: each finding's prefix + text and its continuation lines (an empty line before a block),
    then the install block last."""
    def shown(cmd):
        n = len(cmd.splitlines())
        return cmd if n <= MAX_SCRIPT_LINES else (
            f"# a {n}-line script: copy it in the console, Apps › LoRaHAM Pi Control › Install › Dependencies")

    lines = []
    for f in findings:
        if f.block:
            lines.append("")
        lines.append(f.prefix + f.text)
        lines.extend(f.more)
    if install_cmds:
        lines.append("Install the missing dependencies:")
        lines.extend(f"  {shown(cmd)}" for cmd in install_cmds)
    return lines


def as_data(findings, install_cmds) -> dict:
    """The findings as plain data (JSON-safe) for the web."""
    return {"findings": [dataclasses.asdict(f) for f in findings], "install_cmds": list(install_cmds)}
