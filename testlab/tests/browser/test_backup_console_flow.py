"""The console's Backup panel (Apps › LoRaHAM Pi Control › Backup) in a real browser on the lab console's scratch
root: its download form sends a whole-box backup file the browser saves, and its upload form posts that file
(multipart) to the restore plan page, whose Cancel goes back to the panel with nothing changed and nothing staged."""
from __future__ import annotations

import re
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
_WATCH = """() => { const box = document.getElementById('backup-progress'); window.backupSeen = [];
  new MutationObserver(() => {
    const now = Array.from(box.children).filter(w => !w.hidden).map(w => w.textContent.trim()).join(' | ');
    if (window.backupSeen[window.backupSeen.length - 1] !== now) window.backupSeen.push(now); })
    .observe(box, {attributes: true, attributeFilter: ['hidden'], subtree: true}); }"""


def test_create_backup_shows_creating_then_successful(page, lab):
    page.goto(page.lab_base + "/stacks" + PANEL)
    page.wait_for_selector(PANEL + "[open]", state="attached")
    page.evaluate(_WATCH)
    with page.expect_download():
        page.locator(PANEL + " form[action$='/backup/download'] button[type=submit]").click()
    page.wait_for_selector("#backup-progress >> text=Backup successful", state="visible")
    assert page.evaluate("window.backupSeen") == ["Creating backup...", "Backup successful"]
    assert not page.locator("#backup-progress >> text=Creating backup...").is_visible()


def test_only_this_clicks_done_cookie_shows_successful(page, lab):
    """Another click's done cookie (another tab's backup) leaves "Creating backup..."; this click's own one (its
    `progress` marker) shows "Backup successful". The download is answered 204 (no file, no cookie) and the page's
    clock is paused: its poll runs only in clock.run_for."""
    now = page.evaluate("() => Date.now()") / 1000      # the real time, in seconds
    page.clock.install(time=now - 60)
    page.clock.pause_at(now + 1)
    page.goto(page.lab_base + "/stacks" + PANEL)
    page.wait_for_selector(PANEL + "[open]", state="attached")
    page.evaluate(_WATCH)
    page.route("**/backup/download", lambda route: route.fulfill(status=204, body=""))
    form = page.locator(PANEL + " form[action$='/backup/download']")
    with page.expect_response("**/backup/download"):
        form.locator("button[type=submit]").click()
    mark = form.locator("input[name=progress]").input_value()
    assert re.fullmatch(r"[0-9a-f]{16}", mark), mark
    other = "0123456789abcdef" if mark != "0123456789abcdef" else "fedcba9876543210"

    def done(marker):
        page.context.add_cookies([{"name": "lhpc_backup_" + marker, "value": "done", "url": page.lab_base}])
        page.clock.run_for(1000)

    done(other)
    assert page.evaluate("window.backupSeen") == ["Creating backup..."]
    assert page.locator("#backup-progress >> text=Creating backup...").is_visible()
    done(mark)
    assert page.evaluate("window.backupSeen") == ["Creating backup...", "Backup successful"]
