"""A5: the console's "Backup" block on the LHPC row shows exactly two copy commands and one
download form; rendering it reads no secret and runs no command."""
from htmlq import parse

from lhpc.core import secrets_backup, service_secrets


def test_the_block_shows_exactly_the_two_commands_the_download_and_the_upload_form(web, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("rendering the block runs no command")))
    for mod, name in ((secrets_backup, "inventory"), (secrets_backup, "read_archive"),
                      (service_secrets.SecretsOpsMixin, "secrets_backup"),
                      (service_secrets.SecretsOpsMixin, "secrets_restore")):
        monkeypatch.setattr(mod, name, lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("rendering the block reads no secret")))
    doc = parse(web().get("/stacks").get_data(as_text=True))
    block = doc.by_id("controller-backup-secrets")
    assert block is not None
    seg = doc.within(block)
    boxes = [p.text.strip() for p in seg.find("pre")]
    assert [s.text.strip() for s in seg.find("summary")] == ["Backup"]
    assert boxes == ["lhpc backup",
                     "lhpc restore $HOME/lhpc-backup-HOSTNAME-YYYYMMDDTHHMMSSZ.tar"]
    assert "not executed by LHPC" in seg.text
    down, up = seg.find("form")
    assert [(f.attrs["method"], f.attrs["action"], f.attrs.get("enctype")) for f in (down, up)] == [
        ("post", "/backup/download", None), ("post", "/backup/upload", "multipart/form-data")]
    assert [(i.attrs.get("type"), i.attrs["name"]) for i in seg.find("input")] == [
        ("hidden", "_csrf"), ("password", "password"), ("password", "password_again"),
        ("hidden", "_csrf"), ("file", "file"), ("password", "password")]
    assert [b.text.strip() for b in seg.within(down).find("button")] == ["Download backup"] and not seg.find("a")
    assert [b.text.strip() for b in seg.within(up).find("button")] == ["Show restore plan"]
    assert "(up to 1 GB; bigger: lhpc restore on the box)" in seg.text
