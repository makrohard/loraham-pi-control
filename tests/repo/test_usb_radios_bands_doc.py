"""docs/usb-radios.md "Which stacks a stick runs" names, per band, exactly the stacks of that band in the shipped
manifest (instances.stack_bands), and every stack without a band as running on every radio."""
import re

import repo_paths

from lhpc.core import instances, known_bands, manifest

DOC = repo_paths.REPO / "docs" / "usb-radios.md"
LINK = re.compile(r"\]\(stacks/([a-z0-9_-]+)\.md\)")


def _section() -> str:
    text = DOC.read_text()
    m = re.search(r"^## Which stacks a stick runs\n(.*?)(?=^## )", text, re.MULTILINE | re.DOTALL)
    assert m, "docs/usb-radios.md has no '## Which stacks a stick runs' section"
    return m.group(1)


def _band_items(section: str) -> dict:
    """band -> the stack ids linked in its list item (an item runs to the next item or a blank line)."""
    items = re.findall(r"^- \*\*(\d+) MHz\*\*(.*?)(?=^- |^\n)", section, re.MULTILINE | re.DOTALL)
    return {band: set(LINK.findall(body)) for band, body in items}


def test_each_band_lists_exactly_its_stacks_from_the_shipped_manifest():
    stacks = manifest.load_manifest()
    want = {band: {s.id for s in stacks if band in instances.stack_bands(s)} for band in known_bands.ALL}
    assert _band_items(_section()) == want


def test_stacks_without_a_band_are_named_as_running_on_every_radio():
    section = _section()
    no_band = {s.id for s in manifest.load_manifest() if not instances.stack_bands(s)}
    assert no_band
    for line in section.split("\n\n"):
        if "every radio" in line:
            assert set(LINK.findall(line)) >= no_band, line
            return
    raise AssertionError("no paragraph says which stacks run on every radio")
