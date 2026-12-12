"""The controller service's wiring outside the test lab: the production runner, no lab extension, no overlay
manifest."""
import pytest
import repo_paths

from lhpc.core.manifest import default_manifest_path
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, RealCommandRunner
from lhpc.core.services import ControllerService


def test_service_off_path_is_production(tmp_path, monkeypatch):
    monkeypatch.delenv("LHPC_TESTLAB", raising=False)
    (tmp_path / "config" / "stacks").mkdir(parents=True)
    svc = ControllerService(paths=Paths(runtime_root=tmp_path))
    # The injection seam has no public accessor for what was wired, so the wiring is read
    # directly: which runner, whether the lab extension and the overlay manifest are attached.
    assert type(svc._system.runner) is RealCommandRunner
    assert svc._ext is None and svc._manifest_path is None


def test_paths_is_the_injected_paths_object(tmp_path):
    paths = Paths(runtime_root=tmp_path)
    assert ControllerService(paths=paths).paths is paths


def test_paths_cannot_be_assigned(tmp_path):
    svc = ControllerService(paths=Paths(runtime_root=tmp_path))
    with pytest.raises(AttributeError):
        svc.paths = Paths(runtime_root=tmp_path / "other")


def test_use_manifest_drops_all_that_was_read_from_the_old_manifest(tmp_path):
    svc = ControllerService(manifest_path=default_manifest_path(), system=FakeSystem().system,
                            paths=Paths(runtime_root=tmp_path))
    # Everything the service caches from a manifest, read once on the packaged one. The GPS sets have no public
    # reader, so their own readers are called.
    assert len(svc.stacks()) > 1 and svc.controller() is not None
    assert svc._gps_stacks() and svc._gps_consumer_ids()
    primed = svc.build_snapshot()
    assert svc.build_snapshot() is primed

    svc.use_manifest(repo_paths.DATA / "scope2_manifest.toml")

    assert [s.id for s in svc.stacks()] == ["ostack2"]
    assert svc.controller() is None
    assert svc._gps_stacks() == frozenset() and svc._gps_consumer_ids() == frozenset()
    assert svc.build_snapshot() is not primed

    svc.use_manifest(default_manifest_path())            # and back, as the lab does: read again, not left blank
    assert len(svc.stacks()) > 1 and svc.controller() is not None
    assert svc._gps_stacks() and svc._gps_consumer_ids()
