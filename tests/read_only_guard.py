"""A service wrapper for page loads: any call of a writing service entry fails the test. Writing = the product's
own mark (`@invalidates_snapshot`, lhpc/core/snapshot_memo.py), which tests/core/test_snapshot_memo.py keeps
complete, so this guard cannot go stale. The refusal is `pytest.fail` at the call, not an exception at the lookup:
pytest's outcome is no `Exception`, so a product `except Exception` cannot swallow it, and a mere lookup passes."""
import pytest


class ReadOnlyGuard:
    def __init__(self, service):
        self._service = service

    def __getattr__(self, name):
        if getattr(getattr(type(self._service), name, None), "invalidates_snapshot", False):
            def refuse(*args, **kwargs):
                pytest.fail(f"web invoked mutating method '{name}'")
            return refuse
        return getattr(self._service, name)
