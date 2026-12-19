"""Start Sideband with LHPC's location plugin enabled: sideband-start.py <config-dir> <plugins-dir> <command...>

Sideband creates its identity and full config on its first start and replaces a config it finds without an identity.
So this runs at the start, on the box: Sideband's own code writes the first config, then the plugin folder is set in
it. A folder of the user's own and its switch stay; with LHPC's folder, a switch turned off in Sideband stays off."""
import os
import sys
import tempfile


def enable(config_dir, plugins_dir):
    import RNS.vendor.umsgpack as msgpack
    path = os.path.join(config_dir, "app_storage", "sideband_config")
    if not (os.path.isfile(os.path.join(config_dir, "app_storage", "primary_identity")) and os.path.isfile(path)):
        from sbapp.sideband.core import SidebandCore
        SidebandCore(None, config_path=config_dir, is_daemon=True, load_config_only=True)
    # It can hold passphrases: owner-only, also when nothing below changes it; a stricter mode stays.
    mode = (os.stat(path).st_mode & 0o600) or 0o600
    os.chmod(path, mode)
    with open(path, "rb") as fh:
        config = msgpack.unpackb(fh.read())
    folder = config.get("command_plugins_path")
    if not folder:
        config["service_plugins_enabled"] = True
    elif folder == plugins_dir or not folder.endswith("/state/sideband/plugins"):
        return                                   # set already, or the user's own folder
    config["command_plugins_path"] = plugins_dir  # also replaces the path a backup of another runtime root brought
    # Replaced whole or not at all, no copy left behind.
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix="sideband_config.")
    try:
        with open(fd, "wb") as fh:
            os.fchmod(fd, mode)
            fh.write(msgpack.packb(config))
            fh.flush()
            os.fsync(fd)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    dfd = os.open(os.path.dirname(path), os.O_RDONLY)
    try:
        os.fsync(dfd)                            # the rename itself
    finally:
        os.close(dfd)


try:
    enable(sys.argv[1], sys.argv[2])
    sys.stdout.flush()      # execv drops buffered output: the log lines of the first config
except Exception as exc:
    print(f"location plugin setup failed: {exc}", file=sys.stderr, flush=True)
finally:                    # also when the log cannot be written (disk full)
    os.execv(sys.argv[3], sys.argv[3:])  # noqa: S606 - the command comes from the manifest, no shell wanted
