"""A service wrapper for page loads: any call of a writing service entry fails the test. Writing = the product's
own mark (`@invalidates_snapshot`, lhpc/core/snapshot_memo.py), which tests/core/test_snapshot_memo.py keeps
complete, so this guard cannot go stale."""


class ReadOnlyGuard:
    def __init__(self, service):
        self._service = service

    def __getattr__(self, name):
        if getattr(getattr(type(self._service), name, None), "invalidates_snapshot", False):
            raise AssertionError(f"web invoked mutating method '{name}'")
        return getattr(self._service, name)
