"""config/local.toml in a state that LHPC cannot read, for tests of what must then stay as it is."""
from __future__ import annotations

import pytest

from lhpc.core import config

LINE = "local.toml: "                       # how each refusal names the file; `syntax` adds the line
HOW = pytest.mark.parametrize("how", ["syntax", "symlink"])


def fail_once(monkeypatch, bad):
    """The `bad`th read of the settings from now on fails, the others do not. The answer grows by one with each read."""
    read, reads = config._load_runtime_toml, []

    def once(paths, path):
        if path.name == "local.toml":
            reads.append(path)
            if len(reads) == bad:
                raise config.ConfigError(f"{path}: [Errno 5] Input/output error")
        return read(paths, path)
    monkeypatch.setattr(config, "_load_runtime_toml", once)
    return reads


def spoil(root, how="syntax"):
    """A slip in the last line, a link in place of the file, or (`table`) `[[firewall]]`, which reads but is no table.
    The answer brings the settings back."""
    local = root / "config" / "local.toml"
    kept = local.read_text()
    if how == "syntax":
        local.write_text(kept + "[operator\n")
    elif how == "table":
        assert "\n[firewall]\n" in f"\n{kept}"
        local.write_text(kept.replace("[firewall]", "[[firewall]]"))
    else:
        local.rename(local.with_name("elsewhere.toml"))
        local.symlink_to("elsewhere.toml")

    def repair():
        local.unlink()
        local.write_text(kept)
    return repair
