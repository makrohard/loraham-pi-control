"""`lhpc doctor`'s findings: one record per line doctor reports, with its group, severity and fixes. The CLI text is
`render()` of the findings (exactly the lines doctor printed before this model), the web reads `as_data()`; the
line text lives once, in the finding. No imports from the rest of lhpc."""
from __future__ import annotations

import dataclasses
import re

SEVERITIES = ("ok", "info", "warn", "err")
GROUPS = ("system", "certs", "packages", "hardware", "stacks", "boot", "gps", "maint")
LINKS = ("operator", "gps", "install-stacks", "hardware-usb", "firewall")      # web pages (the web maps them to URLs)
ACTIONS = ("build", "install", "update", "reissue", "repair-integration")     # ops the web maps to its routes
FIX_KINDS = ("run", "copy", "link")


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

    @property
    def name(self) -> str:
        return self.text.split(": ", 1)[0]

    @property
    def value(self) -> str:
        return self.text.split(": ", 1)[1] if ": " in self.text else ""

    @property
    def why(self) -> str:
        return "\n".join(self.more)


_RUN = re.compile(r"lhpc (build|install|update) (\S+)")


def run_fix(cmd: str) -> Fix:
    """The one rule: `lhpc build|install|update <stack> [flags]` runs (action (op, stack); the flags stay in the
    command only); anything else (sudo, apt, loginctl ...) is copied."""
    m = _RUN.match(cmd)
    return Fix("run", cmd, action=(m[1], m[2])) if m else Fix("copy", cmd)


def render(findings, install_cmds) -> list[str]:
    """The CLI lines: each finding's prefix + text and its continuation lines (an empty line before a block),
    then the install block last."""
    lines = []
    for f in findings:
        if f.block:
            lines.append("")
        lines.append(f.prefix + f.text)
        lines.extend(f.more)
    if install_cmds:
        lines.append("Install the missing dependencies:")
        lines.extend(f"  {cmd}" for cmd in install_cmds)
    return lines


def as_data(findings, install_cmds) -> dict:
    """The findings as plain data (JSON-safe) for the web."""
    return {"findings": [dataclasses.asdict(f) for f in findings], "install_cmds": list(install_cmds)}
