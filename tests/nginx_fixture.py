"""A console that nginx serves, for tests of the Webserver Apply: the fake nginx listens on what its last reload or
restart loaded, so a test sees what is served, not what was written."""
from __future__ import annotations

import os
import re

from lhpc.core import config, runtime_fs, webserver
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import CommandResult, FakeSystem, Listener
from lhpc.core.services import ControllerService

LAN = ("192.168.1.0/24",)
PUBLIC = ("0.0.0.0/0",)
MODES = {LAN: "lan", PUBLIC: "public"}


class NotStarted(FakeSystem):
    """nginx does not run yet: `listeners` are its own, there from the first start of its unit on."""

    def tcp_listeners(self):
        return super().tcp_listeners() if any(c[-1:] == ["lhpc-nginx.service"] for c in self.calls) else []


class Nginx(FakeSystem):
    """`on_reload`: called once, while nginx loads its config. `nginx_t`: the answer of `nginx -t`."""

    def __init__(self, paths):
        super().__init__()
        self.live, self.loaded, self.on_reload = paths.under(*webserver.NGINX_CONF), "", None
        self.nginx_t = CommandResult(0, "", "ok")

    def run(self, argv, timeout, cwd=None, env=None):
        self.calls.append(list(argv))
        if argv[:2] == ["nginx", "-v"]:
            return CommandResult(0, "", "nginx/1.24")
        if argv[:2] == ["nginx", "-t"]:
            return self.nginx_t
        if argv[:3] == ["nginx", "-s", "reload"] or argv[-1:] == ["lhpc-nginx.service"]:
            self.loaded = self.live.read_text()
            hook, self.on_reload = self.on_reload, None
            if hook:
                hook()
            return CommandResult(0, "", "")
        return super().run(argv, timeout, cwd, env)

    def tcp_listeners(self):
        found = sorted(set(re.findall(r"listen (127\.0\.0\.1|0\.0\.0\.0):(\d+)", self.loaded)))
        return [Listener("ipv4", ip, int(port), n) for n, (ip, port) in enumerate(found, 1)]

    def nginx_calls(self):
        return [" ".join(c[:3]) for c in self.calls if c[0] == "nginx" or c[-1:] == ["lhpc-nginx.service"]]


class Box:
    """The runtime root `root` (its hardware list is the caller's) with a running nginx."""

    def __init__(self, root):
        self.root, self.paths = root, Paths(runtime_root=root)
        assert ControllerService(system=FakeSystem().system, paths=self.paths).webserver_init(dns_sans=["pi.local"]).ok
        runtime_fs.mkdir(self.paths, "state", "run")
        runtime_fs.write_marker(self.paths, self.paths.under(*webserver.NGINX_PID), str(os.getpid()))
        self.nginx = Nginx(self.paths)

    def svc(self):
        """A new service: what the next request or process sees."""
        return ControllerService(system=self.nginx.system, paths=self.paths)

    def save(self, page, port, cidrs=LAN):
        """Save a page's settings, without an Apply (port 0 = off)."""
        config.save_stackweb_config(self.paths, page, port=port, mode=MODES[cidrs], scheme="https",
                                    access_mode="auth-everywhere", allowed_cidrs=list(cidrs))

    def apply(self):
        res = self.svc().webserver_apply()
        assert res.ok, res.summary

    def served(self):
        """{port: open to every address} of the web pages nginx serves; the console's port is not in it."""
        blocks = re.split(r"\n(?=\s*server \{)", self.nginx.loaded)
        return {int(m[1]): "allow 0.0.0.0/0;" in b for b in blocks
                if (m := re.search(r"listen [\d.]+:(\d+)", b)) and int(m[1]) != self.record()["console"]["port"]}

    def start(self):
        """nginx starts with the config on disk."""
        self.nginx.loaded = self.nginx.live.read_text()

    def record(self):
        return webserver.read_applied(self.paths)


def runs_saved(svc):
    """nginx was last proven to run the web server settings that are saved now."""
    svc._invalidate_config()
    cfg = svc.config()
    webserver.write_evidence(svc._paths, {"applied_snapshot": svc._ws_policy(svc._stack_web_proxies(cfg), cfg)})


def console_open(svc, *cidrs, **settings):
    """The console is open to these networks, saved and running."""
    config.save_webserver_config(svc._paths, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=list(cidrs), **settings)
    runs_saved(svc)
