"""A5: the console's "Backup" block on the LHPC row shows its text, the create form and the
upload form, and no copy commands; rendering it reads no secret and runs no command."""
import pytest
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
    assert "/stacks/controller/menu/controller-backup" in [a["href"] for a in doc.find("a")]    # its page ›
    seg = doc.within(block)
    assert [s.text.strip() for s in seg.find("summary")] == ["Backup"]
    assert not seg.find("pre") and "not executed by LHPC" not in seg.text
    text = " ".join(seg.find("p")[0].text.split())       # what it holds, when it refuses, the password
    for part in ("certificates", "secrets", "identities", "settings", "radio logs",
                 "refused while a stack runs", "with a password", "encrypted", ".tar.gpg", "cannot be recovered"):
        assert part in text.lower(), (part, text)
    down, up = seg.find("form")
    assert [(f.attrs["method"], f.attrs["action"], f.attrs.get("enctype")) for f in (down, up)] == [
        ("post", "/backup/download", None), ("post", "/backup/upload", "multipart/form-data")]
    assert [(i.attrs.get("type"), i.attrs["name"]) for i in seg.find("input")] == [
        ("hidden", "_csrf"), ("hidden", "progress"), ("password", "password"), ("password", "password_again"),
        ("hidden", "_csrf"), ("file", "file"), ("password", "password")]
    assert [b.text.strip() for b in seg.within(down).find("button", type="submit")] == ["Create Backup"] and not seg.find("a")
    assert [b.text.strip() for b in seg.within(up).find("button", type="submit")] == ["Show restore plan"]
    assert "(up to 1 GB; bigger: lhpc restore on the box)" in seg.text
    # each password field has its own eye, which waits hidden for the script
    typed = seg.find("input", type="password")
    eyes = [b for b in seg.find("button") if b["data-reveal"]]
    assert len({i["id"] for i in typed}) == 3 and [b["data-reveal"] for b in eyes] == [i["id"] for i in typed]
    assert all(b["type"] == "button" and b.has_attr("hidden") and b["aria-label"] == "Show the password" for b in eyes)


@pytest.mark.parametrize("url", ["/stacks", "/stacks/controller/menu/controller-backup"])
def test_the_progress_banners_are_rendered_hidden_below_the_box(web, url):
    """The create progress sits directly below the box (static/backup.js shows one banner at a time): two banners
    with his texts, info then ok, each in a hidden wrapper with its ✕; on the Apps page and on the level's own page."""
    r = web().get(url)
    assert r.status_code == 200, r.status_code
    doc = parse(r.get_data(as_text=True))
    box, progress = doc.by_id("controller-backup"), doc.by_id("backup-progress")
    assert box is not None and progress is not None
    assert progress.index == box.end + 1 and progress["role"] == "status"
    seg = doc.within(progress)
    notes = seg.find("div", class_="depnote")
    assert [(n.text, n.classes & {"depnote-info", "depnote-ok"}) for n in notes] == [
        ("Creating backup...", {"depnote-info"}), ("Backup successful", {"depnote-ok"})]
    wraps = [w for w in seg.find("div") if w is not progress and "depnote" not in w.classes]
    assert len(wraps) == 2 and all(w.has_attr("hidden") for w in wraps)
    assert [doc.within(w).find("div", class_="depnote") for w in wraps] == [[n] for n in notes]
    assert len(seg.find("button", class_="bnrclose")) == 2
