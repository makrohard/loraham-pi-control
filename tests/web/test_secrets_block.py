"""A5: the console's "Backup" block on the LHPC row shows its text, the create form and the
upload form, and no copy commands; rendering it reads no secret and runs no command."""
from htmlq import parse

from lhpc.core import secrets_backup, service_secrets


def test_the_block_shows_the_text_the_create_form_and_the_upload_form(web, monkeypatch):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("rendering the block runs no command")))
    for mod, name in ((secrets_backup, "inventory"), (secrets_backup, "read_archive"),
                      (service_secrets.SecretsOpsMixin, "secrets_backup"),
                      (service_secrets.SecretsOpsMixin, "secrets_restore")):
        monkeypatch.setattr(mod, name, lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("rendering the block reads no secret")))
    doc = parse(web().get("/stacks").get_data(as_text=True))
    block = doc.by_id("controller-backup")
    assert block is not None
    seg = doc.within(block)
    assert [s.text.strip() for s in seg.find("summary")] == ["Backup"]
    assert not seg.find("pre") and "not executed by LHPC" not in seg.text
    assert " ".join(seg.find("p")[0].text.split()) == (
        "Backup all stack settings, logs and secrets of this box (refused while a stack runs). "
        "With a password it is encrypted (.tar.gpg); a lost password cannot be recovered.")
    down, up = seg.find("form")
    assert [(f.attrs["method"], f.attrs["action"], f.attrs.get("enctype")) for f in (down, up)] == [
        ("post", "/backup/download", None), ("post", "/backup/upload", "multipart/form-data")]
    assert [(i.attrs.get("type"), i.attrs["name"]) for i in seg.find("input")] == [
        ("hidden", "_csrf"), ("password", "password"), ("password", "password_again"),
        ("hidden", "_csrf"), ("file", "file"), ("password", "password")]
    assert [b.text.strip() for b in seg.within(down).find("button")] == ["Create Backup"] and not seg.find("a")
    assert [b.text.strip() for b in seg.within(up).find("button")] == ["Show restore plan"]
    assert "(up to 1 GB; bigger: lhpc restore on the box)" in seg.text
