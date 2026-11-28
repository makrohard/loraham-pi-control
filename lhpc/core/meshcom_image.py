"""Which MeshCom firmware image a QEMU command line boots (pure, no I/O)."""

from __future__ import annotations


def boots_extradio(toks) -> bool:
    """Does this QEMU argv boot an EXTERNAL-RADIO MeshCom image?

    Reads the actual `-drive` specification — `-drive file=<path>,if=mtd` (and the `-drive=`
    spelling) — and requires the image to be a PlatformIO `extradio` build:
    `<...>/.pio/build/qemu-headless-extradio*/flash.bin`. The word appearing SOMEWHERE in the
    argv proves nothing: a `--env` label, a log path or an unrelated argument would match, while
    the guest still boots a plain image with no transmitter behind it."""
    import posixpath
    specs = []
    for i, t in enumerate(toks):
        if t == "-drive" and i + 1 < len(toks):
            specs.append(toks[i + 1])
        elif t.startswith("-drive="):
            specs.append(t.split("=", 1)[1])
    for spec in specs:
        for part in str(spec).split(","):
            if not part.startswith("file="):
                continue
            path = part.split("=", 1)[1]
            head, leaf = posixpath.split(path)
            head, env = posixpath.split(head)
            head, build = posixpath.split(head)
            if (leaf == "flash.bin" and build == "build"
                    and posixpath.basename(head) == ".pio"
                    and env.startswith("qemu-headless-extradio")):
                return True
    return False
