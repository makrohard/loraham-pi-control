"""Every lhpc.core module imports alone, in a fresh interpreter.

Imports sit at the module top (ruff PLC0415, pyproject.toml). An import moved there can close a load cycle that only
shows when the OTHER module is the first one imported: `import lhpc.core.services` still works, `import
lhpc.core.status` alone fails with "partially initialized module". The suite imports the big modules first, so it
never meets that order; this test starts each module in its own interpreter. The OS image's first-boot copy of the
firewall renderer imports alone too, from its two files only."""
import pkgutil
import shutil
import subprocess
import sys

import pytest
import repo_paths

import lhpc.core

MODULES = sorted(m.name for m in pkgutil.walk_packages(lhpc.core.__path__, "lhpc.core."))


def test_the_module_list_is_not_empty():
    assert "lhpc.core.services" in MODULES and "lhpc.core.radio_detect.run" in MODULES


@pytest.mark.parametrize("module", MODULES)
def test_core_module_imports_alone(module):
    # cwd = the checkout: `-c` puts the cwd first on sys.path, so the child imports this tree's lhpc
    run = subprocess.run([sys.executable, "-c", f"import {module}"], cwd=repo_paths.REPO, capture_output=True,
                         text=True, check=False, timeout=60)
    assert run.returncode == 0 and "Traceback" not in run.stderr, run.stderr[-2000:]


# The OS image copies these two files, and only these, into the root-owned package `lhpc_fw` that first boot's
# fw-render.py imports (loraham-images builder/provision.sh, step 7a). So firewall.py's module-level imports stay
# inside this set; other LHPC code is imported in the function that uses it.
IMAGE_FIREWALL_COPY = ("firewall.py", "firewall_helper.py")


def test_the_image_firewall_copy_imports_and_renders_alone(tmp_path):
    pkg = tmp_path / "lhpc_fw"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    for name in IMAGE_FIREWALL_COPY:
        shutil.copyfile(repo_paths.REPO / "lhpc" / "core" / name, pkg / name)
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from lhpc_fw import firewall as fw; "
            "assert callable(fw.validate_candidate); print(bool(fw.render_apply_script('{\"schema\":1}')))")
    # -I -S: isolated, no site-packages, so the child sees no lhpc checkout, only the copy (fw-render runs -I -B)
    run = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", code, str(tmp_path)], cwd=tmp_path,
                         capture_output=True, text=True, check=False, timeout=60)
    assert (run.returncode, run.stdout.strip()) == (0, "True"), run.stderr[-2000:]
