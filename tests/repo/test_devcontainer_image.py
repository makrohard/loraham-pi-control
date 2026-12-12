"""The Codespace starts from the published lab image (.github/workflows/lab-image.yml builds it from
.devcontainer/lab.Dockerfile): repository invariants (they read .devcontainer/ and the workflow), not behaviour."""
import json
import re
import shlex

import repo_paths
import yaml

DEVCONTAINER = repo_paths.REPO / ".devcontainer"
WORKFLOW = repo_paths.REPO / ".github" / "workflows" / "lab-image.yml"


def _env_of(dockerfile: str) -> dict:
    """KEY=VALUE pairs of every ENV instruction (continuation lines joined)."""
    env = {}
    for instr in dockerfile.replace("\\\n", " ").splitlines():
        if instr.startswith("ENV "):
            env.update(w.split("=", 1) for w in shlex.split(instr)[1:])
    return env


def test_lab_image_bakes_the_codespace_env():
    """The bake (oncreate.sh in lab.Dockerfile) runs with the env a Codespace gets, and finds the lab's commands."""
    container_env = json.loads((DEVCONTAINER / "devcontainer.json").read_text())["containerEnv"]
    env = _env_of((DEVCONTAINER / "lab.Dockerfile").read_text())
    assert {k: env.get(k) for k in container_env} == container_env
    assert "/home/lhpclab/.local/bin" in env["PATH"].split(":")


def test_codespace_uses_the_published_lab_image():
    """The Codespace pulls the image the workflow pushes (its `latest`), and never builds one itself."""
    devcontainer = json.loads((DEVCONTAINER / "devcontainer.json").read_text())
    pushed = yaml.safe_load(WORKFLOW.read_text())["env"]["IMAGE"]
    assert "build" not in devcontainer
    assert devcontainer["image"] == f"{pushed}:latest" == "ghcr.io/makrohard/lhpc-testlab:latest"


def test_docs_run_line_fits_the_lab_image():
    """The docs line that runs the lab image on a PC (docs/testlab.md "Quick start") fits what the image holds: the
    pushed image, the start script and the console port it serves, socat to forward that port, loopback only."""
    docs = (repo_paths.REPO / "docs" / "testlab.md").read_text()
    lines = [ln for ln in docs.splitlines() if ln.startswith("docker run ")]
    assert len(lines) == 1
    argv = shlex.split(lines[0])
    start, forward = argv[-1].split(" && ")
    forwarder = re.fullmatch(r"exec socat TCP-LISTEN:(\d+),fork,reuseaddr TCP:127\.0\.0\.1:(\d+)", forward)
    assert forwarder, forward
    listen, console = forwarder.groups()
    assert yaml.safe_load(WORKFLOW.read_text())["env"]["IMAGE"] in argv
    assert start == "bash .devcontainer/start.sh" and argv[-3:-1] == ["bash", "-c"] and "--rm" in argv
    served = re.search(r"lhpc-testlab web --port (\d+)\b", (DEVCONTAINER / "start.sh").read_text())
    assert served and served.group(1) == console and listen != console
    assert argv[argv.index("-p") + 1] == f"127.0.0.1:{console}:{listen}"   # the forwarder makes every client local
    assert re.search(r"^\s+build-essential .*\bsocat\b", (DEVCONTAINER / "Dockerfile").read_text(), re.M)
