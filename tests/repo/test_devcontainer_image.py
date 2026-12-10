"""The Codespace starts from the published lab image (.github/workflows/lab-image.yml builds it from
.devcontainer/lab.Dockerfile): repository invariants (they read .devcontainer/ and the workflow), not behaviour."""
import json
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
