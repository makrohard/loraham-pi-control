"""Every lhpc.core module imports alone, in a fresh interpreter.

Imports sit at the module top (ruff PLC0415, pyproject.toml). An import moved there can close a load cycle that only
shows when the OTHER module is the first one imported: `import lhpc.core.services` still works, `import
lhpc.core.status` alone fails with "partially initialized module". The suite imports the big modules first, so it
never meets that order; this test starts each module in its own interpreter."""
import pkgutil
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
