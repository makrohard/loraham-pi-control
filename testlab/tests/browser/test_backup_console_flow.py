"""The console's Backup panel (Apps › LoRaHAM Pi Control › Backup) in a real browser on the lab console's scratch
root: its download form sends a whole-box backup file the browser saves, and its upload form posts that file
(multipart) to the restore plan page, whose Cancel goes back to the panel with nothing changed and nothing staged."""
from __future__ import annotations

import tarfile

PANEL = "#controller-backup"


def test_the_backup_downloads_and_its_upload_shows_the_plan_that_cancel_leaves(page, lab, tmp_path):
    page.goto(page.lab_base + "/stacks" + PANEL)
    page.wait_for_selector(PANEL + "[open]", state="attached")
    download_form = page.locator(PANEL + " form[action$='/backup/download']")
    assert download_form.locator("input[name=password]").count() == 1
    with page.expect_download() as d:
        download_form.locator("button[type=submit]").click()
    saved = tmp_path / d.value.suggested_filename
    d.value.save_as(saved)
    with tarfile.open(saved, mode="r:") as t:
        names = t.getnames()
    assert names[-1] == "MANIFEST.json" and len(names) > 1, names

    page.goto(page.lab_base + "/stacks" + PANEL)
    upload_form = page.locator(PANEL + " form[action$='/backup/upload']")
    upload_form.locator("input[type=file]").set_input_files(str(saved))
    upload_form.locator("button[type=submit]").click()
    page.wait_for_selector("#backup-restore h2")
    assert page.locator("#backup-restore h2").inner_text() == "Restore this backup?"
    assert page.locator("#backup-restore pre.next").first.inner_text().strip()
    assert (lab.root / "state" / "backup-upload").is_file()

    page.locator("#backup-restore button[name=cancel]").click()
    page.wait_for_url("**/stacks**")
    assert "Restore cancelled; nothing was changed." in page.locator(PANEL).inner_text()
    assert not (lab.root / "state" / "backup-upload").exists()


# Records each change of what #backup-progress shows (the texts of its unhidden banners), as it happens.
_WATCH = """() => { const box = document.getElementById('backup-progress'); window.lhpcShown = [];
  new MutationObserver(() => {
    const now = Array.from(box.children).filter(w => !w.hidden).map(w => w.textContent.trim()).join(' | ');
    if (window.lhpcShown[window.lhpcShown.length - 1] !== now) window.lhpcShown.push(now); })
    .observe(box, {attributes: true, attributeFilter: ['hidden'], subtree: true}); }"""


def test_create_backup_shows_creating_then_successful(page, lab):
    page.goto(page.lab_base + "/stacks" + PANEL)
    page.wait_for_selector(PANEL + "[open]", state="attached")
    page.evaluate(_WATCH)
    with page.expect_download():
        page.locator(PANEL + " form[action$='/backup/download'] button[type=submit]").click()
    page.wait_for_selector("#backup-progress >> text=Backup successful", state="visible")
    assert page.evaluate("window.lhpcShown") == ["Creating backup...", "Backup successful"]
    assert not page.locator("#backup-progress >> text=Creating backup...").is_visible()
