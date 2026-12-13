"""The lab web launcher: wraps lhpc's real `create_app()` with the lab blueprint,
banner, and Codespaces link rewriting, then serves it. `lhpc-testlab web` runs this.
Nothing here lives inside lhpc."""
from __future__ import annotations

from lhpc.adapters.web.app import create_app

from .web import install


def build_app():
    return install(create_app())


def serve(port: int = 8770) -> int:
    from waitress import serve as wserve
    wserve(build_app(), host="127.0.0.1", port=port, threads=8)
    return 0
