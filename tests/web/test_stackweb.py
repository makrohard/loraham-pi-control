"""Per-stack web-UI reverse proxies (MeshCom, Meshtastic) behind the console's nginx.

Three properties carry the whole feature:
  * a deployment that proxies nothing renders BYTE-IDENTICALLY to the pre-feature config;
  * the LISTENER scheme and the UPSTREAM scheme are independent (a cleartext upstream must never
    disable outside TLS);
  * `http` cannot authenticate anyone, and the code says so instead of pretending."""


from __future__ import annotations

import errno
import os
import pathlib
import re

import pytest
from lhpc.core import webserver, config as cfgmod
from lhpc.core.config import StackWebConfig, WebserverConfig, ConfigError, load_config, save_stackweb_config
from lhpc.core.validators import ValidationError
from lhpc.core.paths import Paths
from lhpc.core.probes.backends import FakeSystem, Listener, CommandResult as CR
from lhpc.core.services import ControllerService

import nginx_fixture
import radios_fixture
from lhpc.core import radios
import repo_paths
from htmlq import parse


FIXTURES = repo_paths.FIXTURES


GOLDEN_ROOT = pathlib.Path("/GOLDEN")        # stable absolute paths; never touched

def _web_upstream(svc, page_id):
    p = svc.web_page(page_id)
    return (p.address, p.scheme) if p is not None else None


def _web_deny(svc, page_id):
    p = svc.web_page(page_id)
    return tuple(p.deny_paths) if p is not None else ()


def _paths():
    return Paths(runtime_root=GOLDEN_ROOT)


def _proxy(sid, upstream="127.0.0.1:18083", upstream_scheme="http", **kw):
    return webserver.StackWebProxy(StackWebConfig(stack_id=sid, **kw), upstream, upstream_scheme)


@pytest.mark.parametrize("name,cfg", [
    ("local-open-remote-auth", WebserverConfig()),
    ("auth-everywhere", WebserverConfig(access_mode="auth-everywhere")),
    ("no-auth", WebserverConfig(access_mode="no-auth")),
    ("exposed", WebserverConfig(bind="0.0.0.0", remote_exposed=True, port=8443,
                                allowed_cidrs=("192.168.0.0/24",))),
])
def test_default_render_is_byte_identical_to_the_pre_feature_config(name, cfg):
    want = (FIXTURES / f"nginx-{name}.conf").read_text()
    assert webserver.render_nginx_config(_paths(), cfg) == want
    assert webserver.render_nginx_config(_paths(), cfg, stack_webs=()) == want


def test_no_proxy_tokens_leak_into_the_default_render():
    # The websocket map in particular must be conditional, or the byte-identity above is a lie.
    conf = webserver.render_nginx_config(_paths(), WebserverConfig())
    for token in ("lhpc_ui_", "$http_upgrade", "lhpc_conn_upgrade", "proxy_ssl_verify"):
        assert token not in conf, token


def test_a_disabled_stack_emits_nothing():
    conf = webserver.render_nginx_config(_paths(), WebserverConfig(),
                                         [_proxy("meshcom", port=0, mode="lan")])
    assert conf == (FIXTURES / "nginx-local-open-remote-auth.conf").read_text()


def test_lan_proxy_reuses_the_console_client_ca():
    # The whole point: ONE client certificate authenticates the console and every stack UI.
    conf = webserver.render_nginx_config(
        _paths(), WebserverConfig(),
        [_proxy("meshcom", mode="lan", port=8444, allowed_cidrs=("192.168.178.0/24",))])
    assert "upstream lhpc_ui_meshcom { server 127.0.0.1:18083; }" in conf
    assert "listen 0.0.0.0:8444 ssl;" in conf
    assert "proxy_pass http://lhpc_ui_meshcom;" in conf
    assert "allow 192.168.178.0/24;" in conf and "deny all;" in conf
    assert conf.count("/GOLDEN/config/tls/client-ca/ca.crt") == 2      # console + stack
    assert conf.count("/GOLDEN/config/tls/client-ca/crl.pem") == 2


def _mapped(conf, target, **variables):
    """Evaluate the rendered map of `$target` the way nginx does: its source string, then an exact key, then the regex
    entries in order (the first match wins), else the default. A result's variables are filled in, a group without a
    match as ""."""
    def filled(text, values):
        return re.sub(r"\$(\w+)", lambda m: values[m[1]] or "", text)
    head, body = conf.split(f" ${target} {{")[0], conf.split(f" ${target} {{")[1].split("}")[0]
    value = filled(head.rsplit("map ", 1)[1].strip().strip('"'), variables)
    entries = {key.strip('"'): result.strip('"') for key, result in (
        line.strip().rstrip(";").rsplit(None, 1) for line in body.strip().splitlines())}
    default = entries.pop("default")
    if value in entries:
        return entries[value]
    for key, result in entries.items():
        if key.startswith("~") and (m := re.search(key[1:], value)):
            return filled(result, variables | m.groupdict())
    return filled(default, variables)


def _access_line(request, referer):
    """The request and the referer as the rendered log format writes them."""
    conf = webserver.render_nginx_config(_paths(), WebserverConfig())
    client = {"remote_addr": "A", "ssl_client_s_dn": "D", "time_local": "T", "status": "404", "body_bytes_sent": "0",
              "http_user_agent": "U", "request": request, "http_referer": referer}
    fmt = "".join(re.findall(r"'([^']*)'", conf.split("log_format lhpc ")[1].split(";")[0]))
    line = re.sub(r"\$(\w+)", lambda m: _mapped(conf, m[1], **client) if f" {m[0]} {{" in conf else client[m[1]] or "-", fmt)
    assert line.startswith("A - D [T] ") and line.endswith(' "U"')
    return line.removeprefix("A - D [T] ").removesuffix(' "U"').replace(" 404 0 ", " ")


def _loggable(conf, status, verify, reused, nreq):
    return _mapped(conf, "lhpc_loggable", status=status, ssl_client_verify=verify, ssl_session_reused=reused,
                   connection_requests=nreq)


def test_the_access_log_keeps_failures_and_one_line_per_cert_login():
    """The goldens are regenerated whenever this render changes, so they cannot be this change's
    proof — a wrong output would simply be blessed. Assert the mechanism directly.

    Polarity matters and is easy to invert: nginx SKIPS a request when the condition is "0" or
    empty. A console page polls continuously, so routine success stays out; a failure is logged;
    a client-certificate login (the first request after a full TLS handshake with a verified cert) is
    logged once, with the certificate's subject in the user field."""
    conf = webserver.render_nginx_config(_paths(), WebserverConfig())
    assert _loggable(conf, "200", "SUCCESS", ".", "1") == "1"     # a login: full handshake, verified
    assert _loggable(conf, "302", "SUCCESS", ".", "1") == "1"
    assert _loggable(conf, "200", "SUCCESS", "r", "1") == "0"     # a resumed handshake: no new login
    assert _loggable(conf, "200", "SUCCESS", ".", "2") == "0"     # the same connection's next request
    assert _loggable(conf, "200", "NONE", ".", "1") == "0"        # loopback without a cert
    assert _loggable(conf, "200", "", "", "1") == "0"             # plain http
    assert _loggable(conf, "403", "FAILED:certificate revoked", ".", "1") == "1"
    assert _loggable(conf, "404", "SUCCESS", "r", "7") == "1"
    fmt = conf.split("log_format lhpc ")[1].split(";")[0]
    assert "$ssl_client_s_dn" in fmt and "$remote_user" not in fmt
    assert "access_log /GOLDEN/logs/nginx-access.log lhpc if=$lhpc_loggable;" in conf
    # exactly one access_log: a nested one would cancel this inherited directive outright
    assert conf.count("access_log ") == 1


@pytest.mark.parametrize("request_line, logged", [
    ("GET /ws/packets?token=S3CRET HTTP/1.1", "GET /ws/packets?... HTTP/1.1"),
    ("GET /a?b=1?token=S3CRET HTTP/1.0", "GET /a?... HTTP/1.0"),
    ("GET /a?token=S3CRET", "GET /a?..."),                          # cut off or malformed: no version
    ("GET /a?token=S3 CRET HTTP/1.1", "GET /a?... HTTP/1.1"),
    ("GET /a/b.js HTTP/1.1", "GET /a/b.js HTTP/1.1")])
def test_the_access_log_leaves_out_the_query_of_an_address(request_line, logged):
    """openHop's dashboard sends its login token there."""
    assert _access_line(request_line, "https://box:8444/x") == f'"{logged}" "https://box:8444/x"'


@pytest.mark.parametrize("referer, logged", [
    ("https://box:8444/x?token=S3CRET", "https://box:8444/x?..."), ("https://box:8444/x", "https://box:8444/x"), ("", "-")])
def test_the_access_log_leaves_out_the_query_of_a_referer(referer, logged):
    assert _access_line("GET / HTTP/1.1", referer) == f'"GET / HTTP/1.1" "{logged}"'


def test_the_error_log_gets_no_line_for_a_failed_request_to_a_stack_page():
    """Such a line quotes the whole address, a login token in it too, and nginx has no format for it. The console's own
    lines stay."""
    conf = webserver.render_nginx_config(
        _paths(), WebserverConfig(), [_proxy(f"s{i}", mode="local", port=8444 + i) for i in range(2)])
    console, *pages = conf.split("\n    server {\n")[1:]
    assert "error_log" not in console and len(pages) == 2
    for page in pages:
        location = page.split("        location / {\n")[1].split("\n        }")[0]
        assert "            error_log /GOLDEN/logs/nginx-error.log crit;" in location.splitlines()
    assert "\nerror_log /GOLDEN/logs/nginx-error.log warn;\n" in conf


def test_the_fallback_page_says_nothing_console_specific(tmp_path):
    """The page nginx serves on 502/503/504 is ONE file shared by the console block and every
    stack block, so its wording must be true in both. It used to say "The console is restarting"
    with a "Return to the console" link — shown on a stack UI that is wrong twice over: the
    console is fine, and on a stack port `/` returns to the stack page, not the console. Found by
    serving it from a real stack block on the box, which no unit test could have shown.

    It is also entirely standalone: nginx serves it from disk with no upstream, so it must not
    reference the console's CSS or any script. Read as `stage_and_validate` writes it."""
    paths = Paths(runtime_root=tmp_path)
    staged = paths.under(*webserver.NGINX_CONF_STAGED)
    fake = FakeSystem(commands={("nginx", "-t", "-c", str(staged)): CR(0, "", "ok")})
    webserver.stage_and_validate(fake.system, paths, WebserverConfig())
    doc = parse((tmp_path / "config" / "nginx" / "_lhpc_updating.html").read_text())
    lowered = doc.text.lower()
    for phrase in ("the console is restarting", "return to the console", "console restarting"):
        assert phrase not in lowered, phrase
    # No EXTERNAL references: a stylesheet or script would simply fail without the upstream.
    assert not doc.find("script") and not doc.find("link")
    refs = [v for tag in ("a", "img", "iframe", "source") for el in doc.find(tag)
            for v in (el["href"], el["src"]) if v]
    assert refs and not any(r.startswith(("/static/", "http:", "https:", "//")) for r in refs)  # rule-10: a URL is judged by its scheme or root


def test_every_stack_block_serves_the_branded_page_instead_of_a_raw_502():
    """A stack UI whose upstream is down must answer with the console's branded fallback, not
    nginx's raw "502 Bad Gateway". The four golden fixtures cannot catch this: they are the
    NO-STACK render, where `_stack_blocks` emits nothing, so byte-identity stays green whether
    this directive is present or absent. This asserts the intent directly, per block."""
    conf = webserver.render_nginx_config(_paths(), WebserverConfig(), [
        _proxy("meshcom", mode="lan", port=8444, allowed_cidrs=("10.0.0.0/8",)),
        _proxy("meshtastic", "127.0.0.1:9443", "https", mode="local", port=8445),
    ])
    # console + both stack blocks
    assert conf.count("error_page 502 503 504 /_lhpc_updating.html;") == 3
    assert conf.count("location = /_lhpc_updating.html {") == 3
    assert conf.count("alias /GOLDEN/config/nginx/_lhpc_updating.html;") == 3


def test_the_branded_page_is_internal_in_every_block_that_references_it():
    """`internal` is what stops the fallback being fetchable as an ordinary URL; a block that
    referenced the page without it would expose a route the console deliberately does not."""
    conf = webserver.render_nginx_config(_paths(), WebserverConfig(),
                                         [_proxy("meshcom", mode="lan", port=8444,
                                                 allowed_cidrs=("10.0.0.0/8",))])
    blocks = conf.split("location = /_lhpc_updating.html {")
    assert len(blocks) == 3, "console + one stack block"
    for tail in blocks[1:]:
        assert tail.split("}")[0].split() == ["internal;", "alias",
                                             "/GOLDEN/config/nginx/_lhpc_updating.html;"]


def test_websocket_map_appears_exactly_once_for_many_blocks():
    conf = webserver.render_nginx_config(_paths(), WebserverConfig(), [
        _proxy("meshcom", mode="lan", port=8444, allowed_cidrs=("10.0.0.0/8",)),
        _proxy("meshtastic", "127.0.0.1:9443", "https", mode="local", port=8445),
    ])
    assert conf.count("map $http_upgrade $lhpc_conn_upgrade") == 1
    assert conf.count("upstream lhpc_ui_") == 2


def test_a_stack_page_takes_an_upload_of_any_size_and_nginx_keeps_no_copy_of_it():
    """nginx's own limit of 1 MiB refused a MeshChat message with a photo, which the app itself takes. With the limit
    off the body must go straight to the app, or nginx writes an upload of any size to the box's disk first."""
    conf = webserver.render_nginx_config(_paths(), WebserverConfig(), [
        _proxy("meshcom", mode="lan", port=8444, allowed_cidrs=("10.0.0.0/8",)),
        _proxy("meshtastic", "127.0.0.1:9443", "https", mode="local", port=8445),
    ])
    pages = conf.split(" web UI -> ")[1:]
    assert len(pages) == 2
    for page in pages:
        words = [ln.split() for ln in page.split("        location / {\n", 1)[1].split("\n        }\n", 1)[0].splitlines()]
        assert any(w[:1] == ["proxy_pass"] for w in words)                  # the page's own location
        assert [w for w in words if w[:1] == ["client_max_body_size"]] == [["client_max_body_size", "0;"]]
        assert ["proxy_request_buffering", "off;"] in words


def test_local_mode_listens_on_loopback_only():
    conf = webserver.render_nginx_config(_paths(), WebserverConfig(),
                                         [_proxy("meshcom", mode="local", port=8444)])
    assert "listen 127.0.0.1:8444 ssl;" in conf
    assert "0.0.0.0" not in conf


def test_stack_listener_does_not_follow_the_console_bind():
    # Separately-confirmed policies: resetting the console to loopback must not relocate a mesh UI
    # the operator deliberately exposed, and a remote console must not expose a `local` mesh UI.
    loopback_console = WebserverConfig()                            # bind 127.0.0.1, not exposed
    conf = webserver.render_nginx_config(
        _paths(), loopback_console,
        [_proxy("meshcom", mode="lan", port=8444, allowed_cidrs=("10.0.0.0/8",))])
    assert "listen 0.0.0.0:8444 ssl;" in conf                       # stack keeps its own policy
    assert "listen 127.0.0.1:8443 ssl;" in conf                     # console keeps its own

    exposed_console = WebserverConfig(bind="0.0.0.0", remote_exposed=True,
                                      allowed_cidrs=("10.0.0.0/8",))
    conf2 = webserver.render_nginx_config(_paths(), exposed_console,
                                          [_proxy("meshcom", mode="local", port=8444)])
    assert "listen 127.0.0.1:8444 ssl;" in conf2
    assert "listen 0.0.0.0:8443 ssl;" in conf2


def test_https_upstream_gets_proxy_ssl_verify_off():
    # meshtasticd's cert is self-signed and the hop is loopback; verification is impossible and moot.
    conf = webserver.render_nginx_config(
        _paths(), WebserverConfig(),
        [_proxy("meshtastic", "127.0.0.1:9443", "https", mode="local", port=8445)])
    assert "proxy_pass https://lhpc_ui_meshtastic;" in conf
    assert "proxy_ssl_verify off;" in conf


def test_cleartext_upstream_never_disables_the_public_tls_listener():
    # THE confusion this guards: MeshCom's upstream is plain http on loopback.
    conf = webserver.render_nginx_config(
        _paths(), WebserverConfig(),
        [_proxy("meshcom", "127.0.0.1:18083", "http", mode="lan", port=8444,
                scheme="https", allowed_cidrs=("10.0.0.0/8",))])
    assert "listen 0.0.0.0:8444 ssl;" in conf                       # listener_scheme = https
    assert "proxy_pass http://lhpc_ui_meshcom;" in conf             # upstream_scheme = http
    assert "proxy_ssl_verify" not in conf


def test_http_listener_has_no_tls_and_no_mtls():
    conf = webserver.render_nginx_config(
        _paths(), WebserverConfig(),
        [_proxy("meshcom", mode="local", port=8444, scheme="http", access_mode="no-auth")])
    assert "listen 127.0.0.1:8444;" in conf                         # no ` ssl`
    block = conf[conf.index("# meshcom web UI"):]
    assert "ssl_certificate" not in block and "ssl_client_certificate" not in block
    assert "ssl_verify_client" not in block


@pytest.mark.parametrize("console, page", [("https", "https"), ("https", "http"), ("http", "https"), ("http", "http")])
def test_plain_http_to_a_tls_listener_is_sent_to_https_at_the_address_that_the_browser_typed(console, page):
    """nginx answers it with code 497, a bare error page. `$http_host` keeps the port of an SSH tunnel; a redirect of the
    default kind (302) is not kept by a browser, which could not open a listener that is set to plain http later."""
    conf = webserver.render_nginx_config(
        _paths(), WebserverConfig(scheme=console),
        [_proxy("meshcom", mode="local", port=8444, scheme=page, access_mode="no-auth")])
    blocks = conf.split("\n    server {\n")[1:]
    assert [("listen 127.0.0.1:8443" in b, "listen 127.0.0.1:8444" in b) for b in blocks] == [(True, False), (False, True)]
    for block, scheme in zip(blocks, (console, page), strict=True):
        redirects = [line.strip() for line in block.splitlines() if " 497 " in line]
        assert redirects == (["error_page 497 https://$http_host$request_uri;"] if scheme == "https" else [])


def test_a_stack_page_gets_the_address_with_its_port_and_the_console_without():
    """An app that compares `Host` with the page's own address refuses one without the port. The console's app expects none
    (its lifecycle links add the console's port)."""
    conf = webserver.render_nginx_config(
        _paths(), WebserverConfig(),
        [_proxy("meshcom", mode="local", port=8444), _proxy("graywolf", mode="local", port=8445, scheme="http")])
    console, *pages = conf.split("\n    server {\n")[1:]
    hosts = [{line.strip() for line in block.splitlines() if "proxy_set_header Host " in line} for block in (console, *pages)]
    assert hosts == [{"proxy_set_header Host $host;"}] + [{"proxy_set_header Host $http_host;"}] * 2


OWN, TYPED = "127.0.0.1:9443", "box.lan:8447"      # the server's address, and the one in the browser


@pytest.mark.parametrize("scheme, origin, host, passed", [
    ("https", f"https://{TYPED}", OWN, f"https://{OWN}"),
    ("http", f"http://{TYPED}", "$http_host", f"https://{TYPED}"),
    ("https", "", OWN, ""),                                        # a page load names no sender
    *((scheme, sender, OWN if scheme == "https" else "$http_host", sender) for scheme, sender in (
        ("https", "https://evil.example"), ("http", "https://evil.example"),
        ("https", f"http://{TYPED}"), ("http", f"https://{TYPED}"),
        ("https", "https://box.lan:81"), ("http", "http://box.lan"),
        ("https", f"https://{TYPED}.evil.example"), ("http", f"http://evil.example/{TYPED}"), ("https", "null"))),
])
def test_a_server_that_knows_only_its_own_addresses_is_told_its_page_and_no_other_sender(tmp_path, scheme, origin, host, passed):
    """meshtasticd 2.8.4 answers 403 to a page opened by a router's name, and to one on plain http. On plain http the typed
    name still goes on: a foreign name that points at this box is refused by that check alone."""
    radios_fixture.write(tmp_path, (radios_fixture.R1,))
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    save_stackweb_config(svc._paths, "meshtastic@r1", port=8447, scheme=scheme, access_mode="no-auth")
    conf = webserver.render_nginx_config(svc._paths, WebserverConfig(), svc._stack_web_proxies())
    sent = dict(re.findall(r"proxy_set_header (Host|Origin) (\S+);", conf.split("# meshtastic@r1 web UI")[1]))
    assert sent["Host"] == host
    got = _mapped(conf, sent["Origin"][1:], http_origin=origin, scheme=scheme, http_host=TYPED) if "Origin" in sent else origin
    assert got == passed


# HSTS covers every port of the host name, also the plain-http pages of programs LHPC does not manage. So no listener
# sets a policy: each TLS one sends max-age=0, which a browser obeys on its next https visit by dropping a policy it
# kept (RFC 6797 6.1.1).
@pytest.mark.parametrize("console, schemes, cleared", [
    ("https", ("https",), 2),               # every listener of LHPC on TLS: still no policy
    ("https", ("http",), 1),
    ("https", ("https", "http"), 2),
    ("http", ("https",), 1),
    ("http", ("http",), 0),                 # no TLS listener: no HSTS header at all
])
def test_no_listener_sets_an_hsts_policy_and_each_tls_one_clears_a_kept_one(console, schemes, cleared):
    conf = webserver.render_nginx_config(
        _paths(), WebserverConfig(scheme=console),
        [_proxy(f"s{i}", mode="lan", port=8444 + i, scheme=s, allowed_cidrs=("10.0.0.0/8",))
         for i, s in enumerate(schemes)])
    headers = [line.strip() for line in conf.splitlines() if "Strict-Transport-Security" in line]
    assert headers == ['add_header Strict-Transport-Security "max-age=0" always;'] * cleared


def test_nginx_token_sanitizes_ids_unusable_as_nginx_variables():
    assert webserver.nginx_token("mesh-com") == "mesh_com"
    assert webserver.nginx_token("a.b@c") == "a_b_c"
    assert webserver.nginx_token("meshcom") == "meshcom"


@pytest.mark.parametrize("mode, key", [("local-open-remote-auth", "$lhpc_peer:$ssl_client_verify"),
                                       ("auth-everywhere", "$ssl_client_verify")])
def test_a_visitor_no_line_of_the_login_map_names_is_refused(mode, key):
    """1 = refused is the default of the console's map and of a page's: no other line names a remote visitor without a
    certificate ("remote:NONE") or with a revoked one ("remote:FAILED:...")."""
    page = _proxy("graywolf", mode="lan", port=8451, access_mode=mode, allowed_cidrs=("10.0.0.0/8",))
    conf = webserver.render_nginx_config(_paths(), WebserverConfig(access_mode=mode), [page])
    assert re.findall(r'map "([^"]+)" \$lhpc_need_auth\S* \{\s+default (\d);', conf) == [(key, "1")] * 2


def test_hyphenated_stack_id_never_reaches_a_variable_name():
    conf = webserver.render_nginx_config(_paths(), WebserverConfig(),
                                         [_proxy("mesh-com", mode="local", port=8444)])
    assert "upstream lhpc_ui_mesh_com {" in conf
    assert "$lhpc_need_auth_mesh_com" in conf
    assert "lhpc_ui_mesh-com" not in conf and "$lhpc_need_auth_mesh-com" not in conf
    # the raw id survives only inside a comment
    assert "# mesh-com web UI" in conf


def test_colliding_tokens_refuse_to_render_rather_than_merge_blocks():
    with pytest.raises(ValueError, match="both map to the nginx identifier"):
        webserver.render_nginx_config(_paths(), WebserverConfig(), [
            _proxy("mesh-com", mode="local", port=8444),
            _proxy("mesh_com", mode="local", port=8445),
        ])


def _plan(**kw):
    return webserver.plan_stack_exposure(StackWebConfig(stack_id="meshcom", **kw), 8443, ())


def test_disabled_stack_needs_no_confirmation():
    assert _plan(port=0)["danger"] == "none"


def test_local_needs_no_confirmation():
    assert _plan(port=8444, mode="local")["danger"] == "none"


def test_lan_with_auth_is_a_normal_confirmation():
    p = _plan(port=8444, mode="lan", allowed_cidrs=("192.168.0.0/24",))
    assert p["remote"] and p["danger"] == "normal" and not p["problems"]


@pytest.mark.parametrize("kw,flag", [
    (dict(mode="public", allowed_cidrs=("0.0.0.0/0",)), "public"),
    (dict(mode="lan", allowed_cidrs=("192.168.0.0/24",), access_mode="no-auth"), "no_auth"),
    (dict(mode="lan", allowed_cidrs=("192.168.0.0/24",), scheme="http",
          access_mode="no-auth"), "cleartext"),
])
def test_remote_public_noauth_or_cleartext_each_demand_the_strong_phrase(kw, flag):
    p = _plan(port=8444, **kw)
    assert p["danger"] == "elevated" and p[flag] is True


def test_remote_without_a_cidr_is_refused():
    assert "at least one allowed source CIDR" in " ".join(_plan(port=8444, mode="lan")["problems"])


def test_http_with_certificate_auth_is_refused_as_impossible():
    p = _plan(port=8444, mode="local", scheme="http", access_mode="auth-everywhere")
    assert any("cannot do client-certificate authentication" in x for x in p["problems"])


@pytest.mark.parametrize("port,needle", [
    (80, "out of range"),
    (70000, "out of range"),
    (8443, "already the console's port"),
])
def test_port_validation(port, needle):
    p = webserver.plan_stack_exposure(StackWebConfig("meshcom", port=port), 8443, ())
    assert any(needle in x for x in p["problems"])


def test_port_collision_between_two_stacks_is_refused():
    p = webserver.plan_stack_exposure(StackWebConfig("meshcom", port=8444), 8443, (8444,))
    assert any("used by another stack" in x for x in p["problems"])


def _sys_with(listeners):
    from lhpc.core.probes.backends import FakeSystem, Listener
    return FakeSystem(listeners=[Listener(**l) for l in listeners]).system


@pytest.mark.parametrize("binds,port,expected", [
    pytest.param([{"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 1}], 9443, "exposed",
                 id="wildcard-bind-exposed"),
    pytest.param([{"family": "ipv4", "ip": "192.168.178.95", "port": 9443, "inode": 1}], 9443, "exposed",
                 id="concrete-lan-ip-exposed"),
    pytest.param([{"family": "ipv4", "ip": "127.0.0.1", "port": 18083, "inode": 2}], 18083, "loopback",
                 id="ipv4-loopback"),
    pytest.param([{"family": "ipv6", "ip": "::1", "port": 18083, "inode": 2}], 18083, "loopback",
                 id="ipv6-loopback"),
    pytest.param([], 9443, "absent", id="absent-nothing-listens"),
])
def test_listener_scope_reports(binds, port, expected):
    assert webserver.listener_scope(_sys_with(binds), port) == expected


def test_listener_scope_prefers_exposed_when_a_port_has_both_binds():
    # A process listening on 127.0.0.1 AND 0.0.0.0 is reachable remotely; say so.
    s = _sys_with([{"family": "ipv4", "ip": "127.0.0.1", "port": 9443, "inode": 1},
                   {"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 2}])
    assert webserver.listener_scope(s, 9443) == "exposed"


def test_stack_ui_urls_local_is_loopback_only(monkeypatch):
    monkeypatch.setattr(webserver, "local_ip", lambda: "192.168.178.95")
    swc = StackWebConfig("meshcom", mode="local", port=8444)
    assert webserver.stack_ui_urls(swc) == ["https://127.0.0.1:8444/"]


def test_stack_ui_urls_lan_puts_the_reachable_address_first(monkeypatch):
    monkeypatch.setattr(webserver, "local_ip", lambda: "192.168.178.95")
    swc = StackWebConfig("meshcom", mode="lan", port=8444, allowed_cidrs=("10.0.0.0/8",))
    assert webserver.stack_ui_urls(swc) == ["https://192.168.178.95:8444/", "https://127.0.0.1:8444/"]


def test_stack_ui_urls_degrade_when_local_ip_is_unknown(monkeypatch):
    monkeypatch.setattr(webserver, "local_ip", lambda: "")
    swc = StackWebConfig("meshcom", mode="lan", port=8444)
    assert webserver.stack_ui_urls(swc) == ["https://127.0.0.1:8444/"]   # never "https://:8444/"


def test_stack_ui_urls_empty_when_not_proxied():
    assert webserver.stack_ui_urls(StackWebConfig("meshcom")) == []


def _paths_stackweb_config(tmp_path):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    return Paths(runtime_root=tmp_path)


def _write_local(tmp_path, text):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "local.toml").write_text(text)


@pytest.mark.parametrize("key,expect", [
    ("meshcom_access_mode", ("meshcom", "access_mode")),       # NOT ("meshcom", "access")
    ("meshcom_allowed_cidrs", ("meshcom", "allowed_cidrs")),   # NOT ("meshcom_allowed", "cidrs")
    ("meshcom_mode", ("meshcom", "mode")),
    ("meshcom_port", ("meshcom", "port")),
    ("meshcom_scheme", ("meshcom", "scheme")),
    ("my_stack_port", ("my_stack", "port")),                   # stack ids may contain underscores
    ("meshcom_bogus", None),
    ("_port", None),
    ("port", None),
])
def test_key_split_is_suffix_driven(key, expect):
    assert cfgmod._split_stackweb_key(key) == expect


def test_access_mode_survives_a_round_trip_through_the_parser(tmp_path):
    # The regression this file exists for: a first-underscore split loses this value entirely.
    _write_local(tmp_path, '[stackweb]\nmeshcom_access_mode = "auth-everywhere"\nmeshcom_port = 8444\n')
    sw = load_config(_paths_stackweb_config(tmp_path)).stackweb["meshcom"]
    assert sw.access_mode == "auth-everywhere"


@pytest.mark.parametrize("cidrs", ['"192.168.178.0/24,10.0.0.0/8"', '["192.168.178.0/24", "10.0.0.0/8"]'],
                         ids=["text", "TOML list"])
def test_full_entry_parses(tmp_path, cidrs):
    _write_local(tmp_path, '[stackweb]\n'
                           'meshcom_mode = "lan"\n'
                           'meshcom_port = 8444\n'
                           'meshcom_scheme = "https"\n'
                           'meshcom_access_mode = "local-open-remote-auth"\n'
                           f'meshcom_allowed_cidrs = {cidrs}\n')
    sw = load_config(_paths_stackweb_config(tmp_path)).stackweb["meshcom"]
    assert (sw.mode, sw.port, sw.scheme) == ("lan", 8444, "https")
    assert sw.allowed_cidrs == ("192.168.178.0/24", "10.0.0.0/8")
    assert sw.enabled and sw.remote


def test_an_instance_page_key_round_trips_through_the_parser(tmp_path):
    # K4b: a page is `<page>@<rid>`; its keys are quoted in local.toml and split on the suffix like any other.
    _write_local(tmp_path, '[stackweb]\n"meshcom@r1_port" = 8444\n"meshcom@r1_access_mode" = "auth-everywhere"\n')
    sw = load_config(_paths_stackweb_config(tmp_path)).stackweb
    assert list(sw) == ["meshcom@r1"] and sw["meshcom@r1"].port == 8444
    assert sw["meshcom@r1"].access_mode == "auth-everywhere"


def test_absent_table_yields_no_entries(tmp_path):
    _write_local(tmp_path, "")
    assert load_config(_paths_stackweb_config(tmp_path)).stackweb == {}


def test_default_is_not_proxied(tmp_path):
    _write_local(tmp_path, '[stackweb]\nmeshcom_mode = "lan"\n')
    sw = load_config(_paths_stackweb_config(tmp_path)).stackweb["meshcom"]
    assert sw.port == 0 and not sw.enabled       # no port -> renders no nginx block at all


@pytest.mark.parametrize("line,diag", [
    ('meshcom_mode = "sideways"', "unknown stackweb.meshcom_mode"),
    ('meshcom_port = 80', "invalid stackweb.meshcom_port"),
    ('meshcom_port = true', "invalid stackweb.meshcom_port"),
    ('meshcom_scheme = "gopher"', "unknown stackweb.meshcom_scheme"),
    ('meshcom_access_mode = "root"', "unknown stackweb.meshcom_access_mode"),
    ('meshcom_allowed_cidrs = "not-a-cidr"', "dropped invalid stackweb.meshcom_allowed_cidrs"),
    ('meshcom_allowed_cidrs = [true]', "dropped invalid stackweb.meshcom_allowed_cidrs"),
    ('meshcom_allowed_cidrs = 5', "dropped invalid stackweb.meshcom_allowed_cidrs"),
    ('meshcom_bogus = "x"', "dropped unknown stackweb key"),
])
def test_malformed_values_degrade_with_a_diagnostic(tmp_path, line, diag):
    _write_local(tmp_path, f"[stackweb]\n{line}\n")
    cfg = load_config(_paths_stackweb_config(tmp_path))
    assert any(diag in d for d in cfg.diagnostics), cfg.diagnostics


def test_a_bad_sibling_does_not_take_the_others_down(tmp_path):
    _write_local(tmp_path, '[stackweb]\nmeshcom_port = 8444\nmeshtastic_bogus = "x"\n')
    cfg = load_config(_paths_stackweb_config(tmp_path))
    assert cfg.stackweb["meshcom"].port == 8444


def test_non_table_stackweb_is_a_diagnostic(tmp_path):
    _write_local(tmp_path, 'stackweb = "nope"\n')
    cfg = load_config(_paths_stackweb_config(tmp_path))
    assert cfg.stackweb == {} and any("non-table [stackweb]" in d for d in cfg.diagnostics)


def test_parser_downgrades_a_hand_edited_http_plus_cert_auth(tmp_path):
    # Fail-soft: parsing never crashes. It must not silently keep a mode nginx would ignore either.
    _write_local(tmp_path, '[stackweb]\nmeshcom_port = 8444\nmeshcom_scheme = "http"\n'
                           'meshcom_access_mode = "auth-everywhere"\n')
    cfg = load_config(_paths_stackweb_config(tmp_path))
    assert cfg.stackweb["meshcom"].access_mode == "no-auth"
    assert any("cannot do client-certificate auth" in d for d in cfg.diagnostics)


def test_console_parser_downgrades_http_plus_cert_auth(tmp_path):
    _write_local(tmp_path, '[webserver]\nscheme = "http"\naccess_mode = "auth-everywhere"\n')
    cfg = load_config(_paths_stackweb_config(tmp_path))
    assert cfg.webserver.access_mode == "no-auth"
    assert any("cannot do client-certificate auth" in d for d in cfg.diagnostics)


def test_saving_http_with_cert_auth_is_refused(tmp_path):
    p = _paths_stackweb_config(tmp_path)
    with pytest.raises(ConfigError, match="cannot do client-certificate"):
        save_stackweb_config(p, "meshcom@r1", port=8444, scheme="http", access_mode="auth-everywhere")


def test_saving_http_alone_is_refused_against_the_stored_cert_mode(tmp_path):
    # Neither half may sneak in alone: the check resolves patch-over-stored.
    p = _paths_stackweb_config(tmp_path)
    save_stackweb_config(p, "meshcom@r1", port=8444, scheme="https", access_mode="auth-everywhere")
    with pytest.raises(ConfigError, match="cannot do client-certificate"):
        save_stackweb_config(p, "meshcom@r1", scheme="http")


@pytest.mark.parametrize("target", ["console", "stackweb"])
def test_http_cert_check_reads_the_config_under_the_lock(tmp_path, monkeypatch, target):
    """Two writers: a web Apply sets a certificate mode while a CLI save sets scheme=http. The
    second must judge the combination against what the first COMMITTED — the check runs on the
    config read under the lock, so http plus a cert mode can never land on disk. The interleave
    is driven at the lock seam: the other writer commits just before ours acquires the lock."""
    import contextlib
    p = _paths_stackweb_config(tmp_path)
    if target == "console":
        cfgmod.save_webserver_config(p, access_mode="no-auth")
        other = lambda: cfgmod.save_webserver_config(p, access_mode="auth-everywhere")  # noqa: E731
        ours = lambda: cfgmod.save_webserver_config(p, scheme="http")                   # noqa: E731
        stored = lambda: load_config(p).webserver                                        # noqa: E731
    else:
        save_stackweb_config(p, "meshcom@r1", port=8444, scheme="https", access_mode="no-auth")
        other = lambda: save_stackweb_config(p, "meshcom@r1", access_mode="auth-everywhere")  # noqa: E731
        ours = lambda: save_stackweb_config(p, "meshcom@r1", scheme="http")                   # noqa: E731
        stored = lambda: load_config(p).stackweb["meshcom@r1"]                                # noqa: E731
    real_lock, fired = cfgmod.config_lock, []

    @contextlib.contextmanager
    def racing_lock(paths, *a, **k):
        if not fired:
            fired.append(True)
            other()                                  # commits under the real lock first
        with real_lock(paths, *a, **k):
            yield
    monkeypatch.setattr(cfgmod, "config_lock", racing_lock)
    with pytest.raises(ConfigError, match="cannot do client-certificate"):
        ours()
    assert fired
    st = stored()
    assert (st.scheme, st.access_mode) == ("https", "auth-everywhere")


def test_saving_http_with_no_auth_is_allowed(tmp_path):
    p = _paths_stackweb_config(tmp_path)
    save_stackweb_config(p, "meshcom@r1", port=8444, scheme="http", access_mode="no-auth")
    sw = load_config(p).stackweb["meshcom@r1"]
    assert sw.scheme == "http" and sw.access_mode == "no-auth"


def test_console_saving_http_with_cert_auth_is_refused(tmp_path):
    p = _paths_stackweb_config(tmp_path)
    with pytest.raises(ConfigError, match="cannot do client-certificate"):
        cfgmod.save_webserver_config(p, scheme="http", access_mode="auth-everywhere")


def test_save_roundtrip_and_partial_update(tmp_path):
    p = _paths_stackweb_config(tmp_path)
    save_stackweb_config(p, "meshcom@r1", mode="lan", port=8444,
                         allowed_cidrs=["192.168.178.0/24"])
    sw = load_config(p).stackweb["meshcom@r1"]
    assert (sw.mode, sw.port, sw.allowed_cidrs) == ("lan", 8444, ("192.168.178.0/24",))
    save_stackweb_config(p, "meshcom@r1", port=8500)          # None = leave unchanged
    sw = load_config(p).stackweb["meshcom@r1"]
    assert sw.port == 8500 and sw.mode == "lan" and sw.allowed_cidrs == ("192.168.178.0/24",)


def test_two_stacks_do_not_clobber_each_other(tmp_path):
    p = _paths_stackweb_config(tmp_path)
    save_stackweb_config(p, "meshcom@r1", port=8444)
    save_stackweb_config(p, "meshtastic@r1", port=8445)
    sw = load_config(p).stackweb
    assert sw["meshcom@r1"].port == 8444 and sw["meshtastic@r1"].port == 8445


@pytest.mark.parametrize("kw", [
    dict(port=80), dict(port=70000), dict(mode="sideways"),
    dict(scheme="gopher"), dict(access_mode="root"), dict(allowed_cidrs=["nope"]),
])
def test_save_validates_before_writing(tmp_path, kw):
    p = _paths_stackweb_config(tmp_path)
    with pytest.raises((ConfigError, ValidationError)):
        save_stackweb_config(p, "meshcom@r1", **kw)
    assert load_config(p).stackweb == {}                   # nothing written


def test_port_zero_disables_and_is_savable(tmp_path):
    p = _paths_stackweb_config(tmp_path)
    save_stackweb_config(p, "meshcom@r1", port=8444)
    assert load_config(p).stackweb["meshcom@r1"].enabled
    save_stackweb_config(p, "meshcom@r1", port=0)
    assert not load_config(p).stackweb["meshcom@r1"].enabled


def _svc(tmp_path, listeners=()):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    fake = FakeSystem(listeners=[Listener(**l) for l in listeners])
    return ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))


def test_eligible_stacks_are_derived_from_client_web_endpoints(tmp_path):
    svc = _svc(tmp_path)
    eligible = svc.stack_web_eligible()
    assert "meshcom@r1" in eligible and "meshtastic@r1" in eligible and "meshtastic@r2" in eligible
    assert "daemon" not in eligible and "chat" not in eligible    # no client http endpoint


@pytest.mark.no_default_hardware
def test_a_box_without_a_hardware_list_has_no_pages_and_configures_none(tmp_path):
    # K4b: pages are instances' and instances come from the hardware list; without one there is nothing to proxy.
    svc = _svc(tmp_path)
    assert svc.web_pages() == [] and svc.stack_web_eligible() == []
    r = svc.stack_web_configure("meshcom@r1", mode="local", port=8444)
    assert not r.ok and "names no web UI to proxy" in r.summary
    assert load_config(Paths(runtime_root=tmp_path)).stackweb == {}


def test_upstream_is_read_from_the_manifest_endpoint(tmp_path):
    svc = _svc(tmp_path)
    assert _web_upstream(svc, "meshcom@r1") == ("127.0.0.1:18083", "http")
    assert _web_upstream(svc, "meshtastic@r1") == ("127.0.0.1:9443", "https")
    assert _web_upstream(svc, "daemon") is None


def test_view_is_empty_for_a_stack_without_a_web_ui(tmp_path):
    assert _svc(tmp_path).stack_web_view("daemon") == {}


@pytest.mark.parametrize("stack,binds,scope,bypassable", [
    # an exposed upstream (binds all interfaces, no bind knob) means our proxy is NOT the only door
    pytest.param("meshtastic@r1", [{"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 1}],
                 "exposed", True, id="exposed-upstream-bypassable"),
    pytest.param("meshcom@r1", [{"family": "ipv4", "ip": "127.0.0.1", "port": 18083, "inode": 2}],
                 "loopback", False, id="loopback-upstream-not-bypassable"),
])
def test_upstream_bypassability(tmp_path, stack, binds, scope, bypassable):
    svc = _svc(tmp_path, binds)
    view = svc.stack_web_view(stack)
    assert view["upstream_scope"] == scope and view["bypassable"] is bypassable


def test_bypass_warning_fires_even_in_local_mode(tmp_path):
    # The raw port is exposed regardless of what we put in front of it, and the operator who chose
    # "local only" is exactly the person most likely to believe they are safe.
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_stackweb_config(p, "meshtastic@r1", mode="local", port=8445)
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 1}])
    assert svc.stack_web_view("meshtastic@r1")["bypassable"] is True


def test_configure_discloses_the_bypass_in_its_details(tmp_path):
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 1}])
    res = svc.stack_web_configure("meshtastic@r1", mode="local", port=8445)
    assert res.ok
    assert any("bypassing this proxy" in d for d in res.details)
    assert any("managed firewall can close" in d for d in res.details)
    assert "Apps -> LoRaHAM Pi Control -> Firewall" in "".join(res.details)         # a path the menu has


def test_local_needs_no_confirmation_via_configure(tmp_path):
    svc = _svc(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok


def test_lan_needs_the_phrase(tmp_path):
    svc = _svc(tmp_path)
    r = svc.stack_web_configure("meshcom@r1", mode="lan", port=8444, cidrs=["192.168.0.0/24"])
    combined = r.summary + " ".join(r.details)                     # aggregated refusal: reasons in details
    assert not r.ok and "confirmation required" in combined
    assert "--confirm-phrase enable-remote" in combined            # the exact flag is named
    assert svc.config().stackweb.get("meshcom@r1") is None            # nothing written

    r = svc.stack_web_configure("meshcom@r1", mode="lan", port=8444, cidrs=["192.168.0.0/24"],
                                confirm=True)
    assert r.ok and svc.config().stackweb["meshcom@r1"].mode == "lan"


@pytest.mark.parametrize("kw", [
    dict(mode="public", cidrs=["0.0.0.0/0"]),
    dict(mode="lan", cidrs=["192.168.0.0/24"], access_mode="no-auth"),
    dict(mode="lan", cidrs=["192.168.0.0/24"], scheme="http", access_mode="no-auth"),
])
def test_elevated_cases_reject_the_weak_phrase(tmp_path, kw):
    svc = _svc(tmp_path)
    r = svc.stack_web_configure("meshcom@r1", port=8444, confirm=True, **kw)
    combined = r.summary + " ".join(r.details)                     # aggregated refusal: reasons in details
    assert not r.ok and "elevated confirmation" in combined
    assert "--confirm-phrase enable-remote-danger" in combined     # the exact strong phrase is named
    assert svc.config().stackweb.get("meshcom@r1") is None

    r = svc.stack_web_configure("meshcom@r1", port=8444, confirm=True, confirm_public=True, **kw)
    assert r.ok


def test_remote_without_cidr_is_refused(tmp_path):
    r = _svc(tmp_path).stack_web_configure("meshcom@r1", mode="lan", port=8444, confirm=True)
    assert not r.ok and any("allowed source CIDR" in d for d in r.details)


def test_http_with_certificate_auth_is_refused(tmp_path):
    r = _svc(tmp_path).stack_web_configure("meshcom@r1", mode="local", port=8444,
                                           scheme="http", access_mode="auth-everywhere")
    assert not r.ok
    assert any("cannot do client-certificate authentication" in d for d in r.details)


def test_port_collision_with_the_console_is_refused(tmp_path):
    r = _svc(tmp_path).stack_web_configure("meshcom@r1", mode="local", port=8443)
    assert not r.ok and any("console's port" in d for d in r.details)


def test_port_collision_between_stacks_is_refused(tmp_path):
    svc = _svc(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    r = svc.stack_web_configure("meshtastic@r1", mode="local", port=8444)
    assert not r.ok and any("another stack" in d for d in r.details)


def test_configure_refuses_a_stack_without_a_web_ui(tmp_path):
    r = _svc(tmp_path).stack_web_configure("daemon", port=8444)
    assert not r.ok and "names no web UI to proxy" in r.summary, r.summary


def test_default_ports_are_stable_per_stack_and_never_collide(tmp_path):
    # The default is deterministic per page, NOT "first free above the console" — which handed
    # every not-yet-enabled stack 8444, so accepting two suggestions collided on 8444.
    # B1b: 8444 + its kind's index + 133 x (n - 1) on rN (the default list: r1 433, r2 868; meshcore is 868-only,
    # so it is r2's), no longer the position in a radio-by-radio list.
    svc = _svc(tmp_path)
    want = {"graywolf@r1": 8444, "meshcom@r1": 8445, "meshtastic@r1": 8447,      # Reticulum runs on 868 only: r2's
            "graywolf@r2": 8577, "meshcore@r2": 8579, "meshtastic@r2": 8580, "reticulum@r2": 8581,
            "meshcore-meshcore-node@r2": 8582}
    assert {p: svc.stack_web_view(p)["suggested_port"] for p in svc._page_positions()} == want
    # stable after one is enabled
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8445).ok
    svc._invalidate_config()
    assert {p: svc.stack_web_view(p)["suggested_port"] for p in want} == want


def test_an_added_radio_never_shifts_an_earlier_radios_suggestions(tmp_path):
    before = {p: _svc(tmp_path).stack_web_view(p)["suggested_port"] for p in _svc(tmp_path)._page_positions()}
    radios_fixture.write(tmp_path, radios_fixture.RADIOS + (radios_fixture.R3,))     # + a stick r3 on 868
    svc = _svc(tmp_path)
    after = {p: svc.stack_web_view(p)["suggested_port"] for p in svc._page_positions()}
    assert {p: after[p] for p in before} == before                       # r1's and r2's unchanged
    assert {p: v for p, v in after.items() if p.endswith("@r3")} == {
        "graywolf@r3": 8710, "meshcore@r3": 8712, "meshtastic@r3": 8713, "meshcore-meshcore-node@r3": 8715}


def test_default_port_skips_a_port_another_stack_already_saved(tmp_path):
    # Positional defaults are only stable while the eligible SET is stable: adding a stack whose
    # id sorts earlier shifts everyone after it, and on an upgraded box that shift can land on a
    # port another stack has ALREADY saved. A suggestion Apply would refuse ("already used by
    # another stack's web UI") is a dead prefill, so a taken port is skipped.
    svc = _svc(tmp_path)
    assert svc.stack_web_view("graywolf@r1")["suggested_port"] == 8444
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok      # the pre-upgrade choice
    assert svc.stack_web_view("graywolf@r1")["suggested_port"] == 8445   # not the taken 8444
    assert svc.stack_web_view("meshcom@r1")["suggested_port"] == 8444    # its own saved port stands


def test_default_port_prefills_the_form_so_saving_enables_the_proxy(tmp_path, web):
    # A blank port silently saves as 0 (disabled). The form pre-fills the default value, so it is
    # submitted and the proxy actually listens.
    svc = _svc(tmp_path)
    doc = parse(web(service_factory=lambda: svc).get("/stacks?open=meshcom").get_data(as_text=True))
    assert doc.within(doc.by_id("stack-webserver-meshcom@r1")).field_default("port") == "8445"


def test_enabled_stack_reaches_the_rendered_nginx_config(tmp_path):
    svc = _svc(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    proxies = svc._stack_web_proxies()
    assert len(proxies) == 1
    assert proxies[0].upstream_address == "127.0.0.1:18083"
    assert proxies[0].upstream_scheme == "http"
    from lhpc.core import webserver as _ws
    conf = _ws.render_nginx_config(Paths(runtime_root=tmp_path), svc.config().webserver, proxies)
    assert "upstream lhpc_ui_meshcom" in conf and "listen 127.0.0.1:8444 ssl;" in conf


def test_disabled_stack_contributes_no_proxy(tmp_path):
    svc = _svc(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=0).ok
    assert svc._stack_web_proxies() == []


class _Obs:
    def __init__(self, spec):
        self.spec, self.present = spec, True


class _Spec:
    client = True
    def __init__(self, address, scheme, description=""):
        self.address, self.scheme, self.description = address, scheme, description


class _Status:
    def __init__(self, eps, component_id=""):
        self.component_id, self.endpoints = component_id, eps


def _ifaces(svc, sid):
    # A status is per component: name the component behind the stack's web page, as the real
    # snapshot does.
    cid = svc.stack_web_pages(sid)[0].component_id
    st = _Status([_Obs(_Spec("127.0.0.1:18083", "http", "MeshCom web UI"))], cid)
    return svc._client_interfaces(st, sid)


def test_unproxied_web_ui_keeps_its_honest_loopback_literal(tmp_path):
    itf = _ifaces(_svc(tmp_path), "meshcom")[0]
    assert itf["link"] == "http://127.0.0.1:18083"          # it really IS loopback-only


def test_applied_remote_proxy_links_the_reachable_address(tmp_path):
    # An APPLIED lan/public proxy: nginx is live on 0.0.0.0:8444, so the interface is truthfully
    # remote (proxy_remote), in sync with the saved mode (not pending). The dashboard fills the host
    # from request.host; the CLI/no-request fallback link is loopback.
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 8444, "inode": 1}])
    assert svc.stack_web_configure("meshcom@r1", mode="lan", port=8444, cidrs=["192.168.178.0/24"],
                            confirm=True).ok
    itf = _ifaces(svc, "meshcom")[0]
    assert itf["proxy_remote"] and itf["proxy_port"] == 8444 and itf["proxy_scheme"] == "https"
    assert "local only" not in itf["label"] and itf["pending"] is False
    assert itf["link"] == "https://127.0.0.1:8444/"          # loopback fallback (dash uses request.host)


def test_dashboard_link_uses_the_host_the_browser_reached_the_console_at(tmp_path, web):
    """Reached at a hostname, the dashboard links the mesh UI at THAT host — not at the loopback
    fallback the typed interface carries (the sibling test above pins that fallback).

    Driven to the rendered anchor: the anchor renders only for a RUNNING proxied component, so
    MeshCom runs (bridge + QEMU processes), nginx holds 0.0.0.0:8444, and the radio is configured
    so the band cards render at all. History: the first version wrapped its assertion in
    `if "MeshCom" in body and "iface-web" in body` and the trusted-host guard answered 400, so it
    asserted nothing; the second spied on the template context (`req_host`) instead of the page.
    """
    fake = FakeSystem(cmdlines_data={300: ["meshcom-loraham-bridge"], 301: ["qemu-system-xtensa"]},
                      listeners=[Listener(family="ipv4", ip="0.0.0.0", port=8444, inode=1),
                                 Listener(family="ipv4", ip="127.0.0.1", port=18083, inode=2)])
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    cfgmod.save_hardware_setup(svc._paths, "loraham")
    assert svc.stack_web_configure("meshcom@r1", mode="lan", port=8444, cidrs=["0.0.0.0/0"],
                                   confirm=True, confirm_public=True).ok
    assert [s["id"] for r in svc.radio_overview() for s in r["running"]] == ["meshcom"]
    # `localhost` is trusted (so the page renders) and is NOT 127.0.0.1 (so it is distinguishable
    # from the loopback fallback).
    r = web(service_factory=lambda: svc).get("/", headers={"Host": "localhost:8443"})
    assert r.status_code == 200
    links = parse(r.get_data(as_text=True)).find("a", class_="webpill")         # F22: the box header's Web UI pill
    assert [a["href"] for a in links] == ["https://localhost:8444/"]


def test_drift_local_mode_but_exposed_listener_is_truthfully_remote(tmp_path):
    # THE REPORTED BUG: config says `local`, but the running nginx still holds 0.0.0.0:8444 (mode was
    # changed to local without an Apply). The link must reflect REALITY — remotely reachable, flagged
    # `pending` — never a misleading "local only".
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 8444, "inode": 1}])
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    itf = _ifaces(svc, "meshcom")[0]
    assert itf["proxy_remote"] and itf["proxy_port"] == 8444
    assert "local only" not in itf["label"] and itf["pending"] is True


def test_drift_remote_mode_not_yet_applied_is_loopback_and_pending(tmp_path):
    # Saved `public` but Apply not run: the live listener is still 127.0.0.1 -> honestly loopback, and
    # flagged pending so the operator knows to Apply.
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 8445, "inode": 1}])
    assert svc.stack_web_configure("meshtastic@r1", mode="public", port=8445, cidrs=["0.0.0.0/0"],
                            confirm=True, confirm_public=True).ok
    itf = _ifaces(svc, "meshtastic")[0]
    assert not itf["proxy_remote"] and "local only" in itf["label"] and itf["pending"] is True


def test_enabled_proxy_with_no_listener_is_marked_not_active(tmp_path):
    # Enabled in config but nothing listening on the port (nginx down / never applied): honest
    # "not active", pending an Apply — not a dead remote link.
    svc = _svc(tmp_path)                                      # no listeners
    assert svc.stack_web_configure("meshcom@r1", mode="lan", port=8444, cidrs=["0.0.0.0/0"],
                            confirm=True, confirm_public=True).ok
    itf = _ifaces(svc, "meshcom")[0]
    assert not itf["proxy_remote"] and "Apply" in itf["label"] and itf["pending"] is True


def test_url_host_helper_is_ipv6_safe():
    from lhpc.adapters.web.app import _url_host
    assert _url_host("192.168.1.5:8443") == "192.168.1.5"
    assert _url_host("pi.local:8443") == "pi.local"
    assert _url_host("[::1]:8443") == "[::1]"           # re-bracketed for a URL
    assert _url_host("::1") == "[::1]"


def test_applied_local_proxy_is_labelled_local_only(tmp_path):
    # Applied local proxy: nginx is live on 127.0.0.1:8444 -> loopback, honestly labelled, not pending.
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 8444, "inode": 1}])
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    itf = _ifaces(svc, "meshcom")[0]
    assert itf["link"] == "https://127.0.0.1:8444/"
    assert "local only" in itf["label"] and itf["pending"] is False   # honest for a remote reader


def test_view_reports_live_listen_scope_and_pending_drift(tmp_path):
    # stack_web_view carries the EFFECTIVE listen scope + a pending flag for the stacks-page header.
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 8444, "inode": 1}])
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok   # desired local, live exposed -> drift
    v = svc.stack_web_view("meshcom@r1")
    assert v["listen_scope"] == "exposed" and v["pending"] is True


def test_view_in_sync_public_is_not_pending(tmp_path):
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 8445, "inode": 1}])
    assert svc.stack_web_configure("meshtastic@r1", mode="public", port=8445, cidrs=["0.0.0.0/0"],
                            confirm=True, confirm_public=True).ok
    v = svc.stack_web_view("meshtastic@r1")
    assert v["listen_scope"] == "exposed" and v["pending"] is False


def test_view_disabled_proxy_is_absent_and_not_pending(tmp_path):
    v = _svc(tmp_path).stack_web_view("meshcom@r1")             # never configured
    assert v["listen_scope"] == "absent" and v["pending"] is False


def test_stacks_panel_shows_running_state(tmp_path, web):
    # The stacks-page Webserver header states the running pill: with the stack's web-UI upstream (18083)
    # AND the nginx proxy port (8444) both listening, it reads "proxied" (green).
    c, svc = _app(web, tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 18083, "inode": 1},
                               {"family": "ipv4", "ip": "0.0.0.0", "port": 8444, "inode": 2}])
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    body = c.get("/stacks?open=meshcom").get_data(as_text=True)   # webserver panel is deferred
    assert 'id="stack-webserver-meshcom@r1"' in body
    assert ">proxied</span>" in body


def test_stack_running_pill_offline_localonly_proxied(tmp_path):
    UP = {"family": "ipv4", "ip": "127.0.0.1", "port": 18083, "inode": 1}   # stack's web-UI upstream
    PROXY = {"family": "ipv4", "ip": "0.0.0.0", "port": 8444, "inode": 2}   # nginx proxy port
    # (i) stack not started -> upstream absent -> grey "offline"
    svc = _svc(tmp_path); assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    p = svc.stack_web_view("meshcom@r1")["posture"]
    assert p["run"] == "offline" and p["run_level"] == "off"
    # (ii) stack started, nginx not proxying -> upstream up, proxy port absent -> yellow "local-only"
    svc = _svc(tmp_path, [UP]); assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    p = svc.stack_web_view("meshcom@r1")["posture"]
    assert p["run"] == "local-only" and p["run_level"] == "warn"
    # (iii) stack started AND nginx proxying -> both listening -> green "proxied"
    svc = _svc(tmp_path, [UP, PROXY]); assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    p = svc.stack_web_view("meshcom@r1")["posture"]
    assert p["run"] == "proxied" and p["run_level"] == "ok"


def test_dashboard_webservers_always_has_lhpc_console_and_hides_stopped_stacks(tmp_path):
    # The dashboard Webserver box always leads with the LHPC console row (with its posture pills); a stack
    # row appears only when that stack is running — nothing is running here, so only the console row.
    rows = _svc(tmp_path).dashboard_webservers()
    assert rows and rows[0]["kind"] == "console" and rows[0]["name"] == "LHPC"
    assert rows[0]["posture"] and rows[0]["posture"]["run"] in ("nginx", "lhpc-web")
    assert all(r["kind"] == "console" for r in rows)          # no running web-UI stacks -> no stack rows


def test_dashboard_port_row_excludes_non_network_serial_pty(tmp_path):
    # KISS has TWO client endpoints: the TCP interface (127.0.0.1:8001, scheme "kiss") and the optional
    # socat PTY (address "state/loraham_kiss", scheme "serial" — a local device path, not a network port).
    # The network-exposure box must advertise ONLY the TCP interface: one line for KISS, not two.
    fake = FakeSystem(cmdlines_data={42: ["./loraham-kiss-tnc", "--config",
                                          "loraham_kiss_tnc.conf.example", "--kiss-port", "8001",
                                          "--kiss-host", "127.0.0.1"]},
                      listeners=[Listener(family="ipv4", ip="127.0.0.1", port=8001, inode=1)])
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    kiss = [r for r in svc.dashboard_webservers() if r.get("sid") == "kiss" and r["kind"] == "port"]
    assert len(kiss) == 1                                      # one interface, not two
    assert kiss[0]["port"] == "8001"                           # the TCP port, NOT "state/loraham_kiss"


def test_dashboard_not_proxied_web_ui_shows_direct_address_and_name_link(tmp_path, monkeypatch, web):
    # A running but NOT-proxied web UI shows its DIRECT address (reached host + endpoint port) BEFORE
    # "not proxied", and each name links to the respective webserver config on the Apps page.
    from lhpc.core.services import ControllerService
    rows = [{"kind": "console", "name": "LHPC", "port": "8770", "logs_component": None,
             "posture": {"auth": "open", "iface": "loopback", "sec_level": "ok", "scheme": "https",
                         "auth_level": "ok", "iface_level": "ok", "scheme_level": "ok",
                         "run": "lhpc-web", "run_level": "ok"}},
            {"kind": "stack", "name": "MeshCom (QEMU)", "sid": "meshcom", "pid": "meshcom@r1",
             "rid": "", "anchor": "#stack-webserver-meshcom@r1", "enabled": False,
             "posture": None, "port": None, "direct_port": "18083", "direct_scheme": "http", "direct_level": "warn",
             "logs_component": None}]
    monkeypatch.setattr(ControllerService, "dashboard_webservers", lambda self, **k: rows)
    c, _ = _app(web, tmp_path)
    body = c.get("/").get_data(as_text=True)
    doc = parse(body)
    text = doc.text
    assert ":18083" in text and "not proxied" in text               # direct address IS shown
    assert text.index(":18083") < text.index("not proxied")         # …BEFORE "not proxied"
    assert doc.find("a", href="/stacks?open=meshcom#stack-webserver-meshcom@r1")   # stack name -> its ws config
    assert doc.find("a", href="/stacks#webserver-row")                          # console name -> console ws config
    # A link to the http address, NESTED in the warning-coloured pill. Asserted as nesting, not
    # as adjacent bytes: an added attribute or a Jinja newline between the tags changes nothing.
    assert re.search(r'class="[^"]*pill-warn[^"]*"[^>]*>\s*<a\b[^>]*href="http://', body)
    # console address is a clickable https:// URL pill
    assert any((a["href"] or "").startswith("https://") for a in doc.find("a", class_="wsurl"))  # rule-10: a URL is judged by its scheme


def test_stack_info_carries_the_same_exposure_warnings_as_the_console(tmp_path):
    from lhpc.core import webserver as _ws
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 8770, "inode": 1}])     # the listeners were read
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    v = svc.stack_web_view("meshcom@r1")
    # Identical wording/values to the console Monitor — driven by the SINGLE shared source.
    assert v["warnings"] == _ws.exposure_warnings(
        remote=False, access_mode="local-open-remote-auth", allowed_cidrs=(),
        bind="127.0.0.1", port=8444, live_scope=v["listen_scope"])
    assert [(w["level"], "nothing listens" in w["text"], "8444" in w["text"]) for w in v["warnings"]] == [("info", True, True)]


def _app(web, tmp_path, listeners=()):
    """(client, service) over `_svc`."""
    svc = _svc(tmp_path, listeners)
    return web(service_factory=lambda: svc), svc


def test_route_requires_csrf(tmp_path, web):
    c, _ = _app(web, tmp_path)
    assert c.post("/stacks/meshcom/webserver").status_code == 400


def test_route_404s_for_unknown_and_non_web_stacks(tmp_path, web, csrf):
    c, _ = _app(web, tmp_path)
    tok = csrf(c)
    assert c.post("/stacks/nope/webserver", data={"_csrf": tok}).status_code == 404
    assert c.post("/stacks/daemon/webserver", data={"_csrf": tok}).status_code == 404


def test_route_saves_and_redirects_to_the_panel(tmp_path, web, csrf):
    c, svc = _app(web, tmp_path)
    r = c.post("/stacks/meshcom/webserver",
               data={"page": "meshcom@r1", "_csrf": csrf(c), "mode": "local", "port": "8444"})
    assert r.status_code == 302 and r.headers["Location"].endswith("#stack-webserver-meshcom@r1")
    # anchors the webserver panel, NOT ?cfg (which would wrongly open Settings)
    assert "cfg=" not in r.headers["Location"]
    assert svc.config().stackweb["meshcom@r1"].port == 8444


def test_route_refuses_a_non_numeric_port_typed(tmp_path, web, csrf):
    c, svc = _app(web, tmp_path)
    r = c.post("/stacks/meshcom/webserver", data={"page": "meshcom@r1", "_csrf": csrf(c), "mode": "local", "port": "84x3"})
    assert r.status_code == 302                                   # a typed refusal, not a 500
    assert svc.config().stackweb.get("meshcom@r1") is None


def test_route_maps_the_typed_phrase_like_webserver_configure(tmp_path, web, csrf):
    c, svc = _app(web, tmp_path)
    base = {"_csrf": csrf(c), "mode": "public", "port": "8444", "cidrs": "0.0.0.0/0"}
    c.post("/stacks/meshcom/webserver", data={"page": "meshcom@r1", **base, "confirm_phrase": "enable-remote"})
    assert svc.config().stackweb.get("meshcom@r1") is None           # weak phrase: nothing written
    c.post("/stacks/meshcom/webserver", data={"page": "meshcom@r1", **base, "confirm_phrase": "enable-remote-danger"})
    assert svc.config().stackweb["meshcom@r1"].mode == "public"


def test_panel_renders_with_the_bypass_warning(tmp_path, web):
    c, _ = _app(web, tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 1}])
    body = c.get("/stacks?open=meshtastic").get_data(as_text=True)   # panel is in the deferred body
    assert 'id="stack-webserver-meshtastic@r1"' in body
    assert "listening on all interfaces" in body and "depnote-bad" in body
    assert "bypassing this proxy" in body


def test_panel_absent_for_a_stack_without_a_web_ui(tmp_path, web):
    c, _ = _app(web, tmp_path)
    doc = parse(c.get("/stacks?open=daemon").get_data(as_text=True))       # the panel would be in the deferred body
    assert doc.present("stack-settings-daemon")
    assert not [d["id"] for d in doc.find("details") if "stack-webserver-daemon" in (d["id"] or "")]


def _fake(tmp_path, listeners=(), nginx_ok=True):
    staged = str(Paths(runtime_root=tmp_path).under(*webserver.NGINX_CONF_STAGED))
    cmds = {("nginx", "-v"): CR(0, "", "nginx version: 1.0")}
    cmds[("nginx", "-t", "-c", staged)] = (CR(0, "", "ok") if nginx_ok
                                           else CR(1, "", "nginx: [emerg] bad"))
    return FakeSystem(commands=cmds, listeners=[Listener(**l) for l in listeners])


def _svc_stackweb_verify(tmp_path, listeners=(), nginx_ok=True):
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    return ControllerService(system=_fake(tmp_path, listeners, nginx_ok).system,
                             paths=Paths(runtime_root=tmp_path))


def _staged_text(tmp_path):
    return (tmp_path / "config" / "nginx" / "lhpc.conf.staged").read_text()


def _proxy_stackweb_verify(sid, upstream="127.0.0.1:18083", uscheme="http", **kw):
    return webserver.StackWebProxy(StackWebConfig(stack_id=sid, **kw), upstream, uscheme)


def test_verify_validates_the_stack_proxy_blocks_not_a_console_only_config(tmp_path):
    svc = _svc_stackweb_verify(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    res = svc.webserver_verify()
    # The staged config `verify` ran `nginx -t` against must contain the proxy block.
    text = _staged_text(tmp_path)
    assert "upstream lhpc_ui_meshcom" in text and "listen 127.0.0.1:8444" in text
    assert res.data["checks"]["nginx_config_valid"] == "ok"


def test_verify_surfaces_the_stack_proxies_as_evidence(tmp_path):
    svc = _svc_stackweb_verify(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    ev = svc.webserver_verify().data
    assert [p["stack_id"] for p in ev["stack_proxies"]] == ["meshcom@r1"]
    assert ev["stack_proxies"][0]["upstream"] == "127.0.0.1:18083"


def test_verify_reports_a_stack_config_problem_as_a_config_failure(tmp_path):
    # A proxy whose policy is invalid makes the DESIRED config invalid; verify must say so.
    Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    # Hand-write a remote proxy with no CIDR (the writer would refuse; the parser keeps it).
    (tmp_path / "config" / "local.toml").write_text(
        '[stackweb]\n"meshcom@r1_port" = 8444\n"meshcom@r1_mode" = "lan"\n')
    svc = _svc_stackweb_verify(tmp_path)
    res = svc.webserver_verify()
    assert not res.ok
    assert any("meshcom@r1: remote exposure requires at least one allowed source CIDR" in x
               for x in res.data["checks"]["config_problems"])


def test_verify_warns_about_a_bypassable_upstream_without_failing(tmp_path):
    # LHPC cannot close meshtasticd's port, so this is a standing WARNING, never a config failure.
    # (An https console with no PKI on disk fails server_cert here — that is a DIFFERENT, real
    # failure; what must not happen is the bypass itself entering the failed set.)
    svc = _svc_stackweb_verify(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 1}])
    assert svc.stack_web_configure("meshtastic@r1", mode="local", port=8445).ok
    res = svc.webserver_verify()
    checks = res.data["checks"]
    assert checks["upstream_bypass"] == "warn"
    assert checks["upstream_bypass_stacks"] == ["meshtastic@r1"]
    failed = [k for k, v in checks.items() if v == "failed"]
    assert "upstream_bypass" not in failed
    assert any("bypassing this proxy" in d for d in res.details)


def test_a_bypassable_upstream_alone_still_verifies_ok(tmp_path):
    # All-http desired config -> no PKI needed -> the ONLY finding is the (non-failing) warning.
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_webserver_config(p, scheme="http", access_mode="no-auth")
    # A RUNNING deployment: console + proxy listeners bound loopback (exact-scope matching now
    # fails an absent listener — a dead front-end is not a successful local bind).
    svc = _svc_stackweb_verify(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 1},
                          {"family": "ipv4", "ip": "127.0.0.1", "port": 8443, "inode": 2},
                          {"family": "ipv4", "ip": "127.0.0.1", "port": 8445, "inode": 3}])
    assert svc.stack_web_configure("meshtastic@r1", mode="local", port=8445,
                            scheme="http", access_mode="no-auth").ok
    res = svc.webserver_verify()
    assert res.ok and res.data["checks"]["upstream_bypass"] == "warn"


def test_verify_of_a_loopback_upstream_raises_no_warning(tmp_path):
    svc = _svc_stackweb_verify(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 18083, "inode": 1}])
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    ev = svc.webserver_verify().data
    assert "upstream_bypass" not in ev["checks"]
    assert ev["stack_proxies"][0]["bypassable"] is False


def test_tls_required_follows_every_public_listener():
    https_console = WebserverConfig()
    http_console = WebserverConfig(scheme="http", access_mode="no-auth")
    assert webserver.tls_required(https_console, ()) is True
    assert webserver.tls_required(http_console, ()) is False
    # an http console with an https proxy still needs a server certificate
    assert webserver.tls_required(
        http_console, [_proxy_stackweb_verify("meshcom", mode="local", port=8444, scheme="https")]) is True
    # a disabled proxy contributes nothing
    assert webserver.tls_required(
        http_console, [_proxy_stackweb_verify("meshcom", port=0, scheme="https")]) is False
    assert webserver.tls_required(
        http_console, [_proxy_stackweb_verify("meshcom", mode="local", port=8444, scheme="http",
                              access_mode="no-auth")]) is False


def test_client_auth_required_is_not_decided_by_the_console_alone():
    # A no-auth console with a cert-auth stack proxy still makes nginx load the client CA + CRL.
    no_auth_console = WebserverConfig(access_mode="no-auth")
    assert webserver.client_auth_required(no_auth_console, ()) is False
    assert webserver.client_auth_required(
        no_auth_console,
        [_proxy_stackweb_verify("meshcom", mode="local", port=8444, access_mode="auth-everywhere")]) is True
    # and an http proxy can never verify a client cert, so it never demands one
    assert webserver.client_auth_required(
        no_auth_console,
        [_proxy_stackweb_verify("meshcom", mode="local", port=8444, scheme="http",
                access_mode="no-auth")]) is False


def test_all_http_config_verifies_without_any_pki(tmp_path):
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_webserver_config(p, scheme="http", access_mode="no-auth")
    # console listener bound loopback (exact-scope matching fails an absent listener)
    svc = _svc_stackweb_verify(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 8443, "inode": 1}])
    res = svc.webserver_verify()
    checks = res.data["checks"]
    assert checks["tls_required"] == "no"
    assert "server_cert" not in checks and "server_ca" not in checks
    assert "client_ca" not in checks and "crl" not in checks
    assert res.ok                                              # no certificate, and nothing failed


def test_https_config_still_demands_the_server_certificate(tmp_path):
    svc = _svc_stackweb_verify(tmp_path)                                       # default https console, no PKI on disk
    checks = svc.webserver_verify().data["checks"]
    assert checks["tls_required"] == "yes"
    assert checks["server_cert"] == "failed" and checks["server_ca"] == "failed"


def test_http_console_with_an_https_proxy_still_demands_the_certificate(tmp_path):
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_webserver_config(p, scheme="http", access_mode="no-auth")
    svc = _svc_stackweb_verify(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444, scheme="https").ok
    checks = svc.webserver_verify().data["checks"]
    assert checks["tls_required"] == "yes" and checks["server_cert"] == "failed"


def test_no_auth_console_with_a_cert_auth_proxy_checks_the_client_ca(tmp_path):
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_webserver_config(p, access_mode="no-auth")
    svc = _svc_stackweb_verify(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444, access_mode="auth-everywhere").ok
    checks = svc.webserver_verify().data["checks"]
    assert checks["client_ca"] == "failed" and checks["crl"] == "failed"


_LOOPBACK_8443 = ({"family": "ipv4", "ip": "127.0.0.1", "port": 8443, "inode": 1},)
_EXPOSED_8443 = ({"family": "ipv4", "ip": "0.0.0.0", "port": 8443, "inode": 1},)


def _start_svc(tmp_path, monkeypatch, listeners=_LOOPBACK_8443, fake_out=None):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    staged = str(Paths(runtime_root=tmp_path).under(*webserver.NGINX_CONF_STAGED))
    cmds = {("nginx", "-v"): CR(0, "", "1.0"),
            ("nginx", "-t", "-c", staged): CR(0, "", "ok"),
            ("systemctl", "--user", "enable", "--now", "lhpc-nginx.service"): CR(0, "", ""),
            ("systemctl", "--user", "restart", "lhpc-nginx.service"): CR(0, "", "")}
    fake = nginx_fixture.NotStarted(commands=cmds, listeners=[Listener(**l) for l in listeners])
    if fake_out is not None:
        fake_out.append(fake)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    return ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))


def test_start_service_refuses_without_a_cert_when_tls_is_needed(tmp_path, monkeypatch):
    r = _start_svc(tmp_path, monkeypatch).webserver_start_service()
    assert not r.ok and "no HTTPS server certificate" in r.summary


def test_start_service_starts_an_all_http_config_without_pki(tmp_path, monkeypatch):
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_webserver_config(p, scheme="http", access_mode="no-auth")
    r = _start_svc(tmp_path, monkeypatch).webserver_start_service()
    assert r.ok, r.summary
    assert "http://127.0.0.1:8443/" in r.summary
    assert "https://" not in r.summary


def test_start_service_url_is_never_the_bind_wildcard(tmp_path, monkeypatch):
    # `https://0.0.0.0:8443/` is a bind wildcard, not an address anyone can visit.
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_webserver_config(p, scheme="http", access_mode="no-auth",
                                 bind="0.0.0.0", remote_exposed=True,
                                 allowed_cidrs=["192.168.0.0/24"])
    r = _start_svc(tmp_path, monkeypatch, listeners=_EXPOSED_8443).webserver_start_service()
    assert r.ok and "0.0.0.0" not in r.summary


def test_start_service_fails_when_no_listener_comes_up(tmp_path, monkeypatch):
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_webserver_config(p, scheme="http", access_mode="no-auth")
    r = _start_svc(tmp_path, monkeypatch, listeners=()).webserver_start_service()
    assert not r.ok
    assert r.data["checks"]["remote_listener_matches"] == "failed"


def test_start_service_restarts_an_already_running_nginx_onto_the_new_config(tmp_path, monkeypatch):
    # `enable --now` neither restarts nor reloads a running unit: the promoted config would never
    # be loaded, yet the console was reported as started at the new URL.
    import os

    from lhpc.core import runtime_fs
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_webserver_config(p, scheme="http", access_mode="no-auth")
    runtime_fs.write_marker(p, p.under(*webserver.NGINX_PID), str(os.getpid()))   # nginx is up
    fakes = []
    r = _start_svc(tmp_path, monkeypatch, fake_out=fakes).webserver_start_service()
    assert r.ok, r.summary
    assert ["systemctl", "--user", "restart", "lhpc-nginx.service"] in fakes[0].calls


def test_console_urls_use_the_configured_scheme(monkeypatch):
    monkeypatch.setattr(webserver, "local_ip", lambda: "192.168.178.95")
    assert webserver.console_urls(WebserverConfig()) == ["https://127.0.0.1:8443/"]
    assert webserver.console_urls(
        WebserverConfig(scheme="http", access_mode="no-auth")) == ["http://127.0.0.1:8443/"]
    exposed = WebserverConfig(scheme="http", access_mode="no-auth", bind="0.0.0.0",
                              remote_exposed=True, allowed_cidrs=("10.0.0.0/8",))
    assert webserver.console_urls(exposed) == ["http://192.168.178.95:8443/",
                                               "http://127.0.0.1:8443/"]


def test_monitor_surfaces_the_proxies_and_the_bypass_warning(tmp_path):
    svc = _svc_stackweb_verify(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 1}])
    assert svc.stack_web_configure("meshtastic@r1", mode="local", port=8445).ok
    data = svc.webserver_monitor().data
    assert [p["stack_id"] for p in data["stack_proxies"]] == ["meshtastic@r1"]
    # monitor_view warnings are {"level","text"} dicts (the template renders w.level/w.text).
    warns = [w for w in data["warnings"] if isinstance(w, dict)]
    assert warns == data["warnings"]                          # NO plain strings leak in
    assert any("bypassing this proxy's authentication" in w["text"] for w in warns)
    assert all(w.get("level") for w in warns)


def test_monitor_lists_no_proxies_by_default(tmp_path):
    assert _svc_stackweb_verify(tmp_path).webserver_monitor().data["stack_proxies"] == []


def test_monitor_warnings_are_all_dicts_never_plain_strings(tmp_path):
    # a plain string here renders as an empty flash (the template reads w.level/w.text).
    svc = _svc_stackweb_verify(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 1}])
    assert svc.stack_web_configure("meshtastic@r1", mode="local", port=8445).ok
    for w in svc.webserver_monitor().data["warnings"]:
        assert isinstance(w, dict) and w.get("text") and w.get("level")


def test_monitor_live_refreshes_the_console_listener_scope(tmp_path):
    # The reported bug end-to-end: an exposed console with nginx live on 0.0.0.0:8443 must show the
    # green "active" notice and NEITHER false warning — without a re-verify (the panel reads /proc
    # live). Stale/empty evidence must not win.
    cfgmod.save_webserver_config(Paths(runtime_root=tmp_path), bind="0.0.0.0", remote_exposed=True,
                                 allowed_cidrs=["192.168.0.0/24"])
    svc = _svc_stackweb_verify(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 8443, "inode": 9}])
    webserver.write_evidence(svc._paths, {"applied_snapshot": webserver.applied_snapshot_of(svc.config().webserver)})
    warns = svc.webserver_monitor().data["warnings"]
    texts = [w["text"] for w in warns]
    assert any(w["level"] == "ok" and "Remote listener active on 0.0.0.0:8443" in w["text"]
               for w in warns)
    assert not any("not active" in t or "unproven" in t or "loopback-only" in t
                   or "no listener is confirmed" in t for t in texts)


def test_monitor_loopback_console_prompts_apply(tmp_path):
    cfgmod.save_webserver_config(Paths(runtime_root=tmp_path), bind="0.0.0.0", remote_exposed=True,
                                 allowed_cidrs=["192.168.0.0/24"])
    svc = _svc_stackweb_verify(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 8443, "inode": 9}])
    assert any("loopback-only" in w["text"] and "Apply" in w["text"]
               for w in svc.webserver_monitor().data["warnings"])


def test_monitor_not_exposed_console_says_disabled(tmp_path):
    svc = _svc_stackweb_verify(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 8443, "inode": 9}])
    warns = svc.webserver_monitor().data["warnings"]
    assert any(w["level"] == "info" and "Remote exposure is disabled" in w["text"] for w in warns)
    assert not any("loopback-only" in w["text"] or "no listener is confirmed" in w["text"]
                   for w in warns)


def _reset_svc(tmp_path, listeners=(), read=True):
    # A reachable, reloadable nginx master so reset can actually PROVE cessation.
    import os
    staged = str(Paths(runtime_root=tmp_path).under(*webserver.NGINX_CONF_STAGED))
    live = str(Paths(runtime_root=tmp_path).under(*webserver.NGINX_CONF))
    pid_path = Paths(runtime_root=tmp_path).under(*webserver.NGINX_PID)
    cmds = {("nginx", "-v"): CR(0, "", "1.0"),
            ("nginx", "-t", "-c", staged): CR(0, "", "ok"),
            ("nginx", "-s", "reload", "-c", live): CR(0, "", "")}
    # an unrelated listener: the listeners were read (`read`), an empty list says that they were not
    other = [{"family": "ipv4", "ip": "127.0.0.1", "port": 8770, "inode": 1}] if read else []
    fake = FakeSystem(commands=cmds, listeners=[Listener(**l) for l in (*other, *listeners)])
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "run").mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(os.getpid()))       # a live master (os.kill(pid,0) succeeds)
    return ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))


def test_reset_disables_enabled_stack_proxies(tmp_path):
    svc = _reset_svc(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="lan", port=8444,
                            cidrs=["192.168.0.0/24"], confirm=True).ok
    assert svc.config().stackweb["meshcom@r1"].enabled
    res = svc.webserver_reset_defaults()
    assert res.ok and "remote exposure ceased" in res.summary
    assert not svc.config().stackweb["meshcom@r1"].enabled        # port -> 0
    assert any("disabled stack web-UI proxy: meshcom" in d for d in res.details)
    # the mode/CIDR are kept for an easy re-enable
    assert svc.config().stackweb["meshcom@r1"].mode == "lan"
    assert svc.config().stackweb["meshcom@r1"].allowed_cidrs == ("192.168.0.0/24",)


def test_reset_note_on_the_page_says_stack_proxies_are_turned_off(web):
    # The page's note under "Reset to defaults" tells what the reset does (the test above): it also
    # turns every stack web proxy off, so the note must say so next to what it never deletes.
    doc = parse(web().get("/stacks").get_data(as_text=True))
    block = doc.by_id("webserver-row--lhpc-webgui")
    assert block is not None
    notes = [" ".join(p.text.split()) for p in doc.within(block).find("p") if "never deletes" in p.text]
    assert len(notes) == 1, notes
    assert "turns off every stack web proxy" in notes[0], notes[0]


def test_reset_evidence_does_not_claim_cessation_while_a_remote_proxy_would_bind(tmp_path, monkeypatch):
    # If the disable write somehow does NOT take effect, reset must stay honest rather than assert
    # a remote listener is gone. Simulate that with a save that leaves the pages out.
    from lhpc.core import config as _config
    svc = _reset_svc(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="public", port=8444,
                            cidrs=["0.0.0.0/0"], confirm=True, confirm_public=True).ok
    orig = _config.save_webserver_config
    monkeypatch.setattr(_config, "save_webserver_config", lambda paths, pages=None, **kw: orig(paths, **kw))
    res = svc.webserver_reset_defaults()
    assert not res.ok
    assert "STILL bound remotely" in res.summary and "stack web-UI proxy" in res.summary
    # cessation is unproven because a remote STACK proxy remains…
    assert res.data["effective"]["remote_cessation_proven"] is False
    # …and `remote_listener` now truthfully tracks the CONSOLE listener scope specifically (this fake
    # has no console listener on 8443 -> not exposed), separate from the proxy-remaining condition.
    assert res.data["effective"]["remote_listener"] is False
    assert res.data["effective"]["listener_scope"] in ("absent", "loopback")


def test_reset_proves_cessation_when_no_stack_proxy_was_enabled(tmp_path):
    svc = _reset_svc(tmp_path)
    res = svc.webserver_reset_defaults()
    assert res.ok and res.data["effective"]["remote_cessation_proven"] is True


def test_reset_does_not_prove_cessation_while_the_listeners_cannot_be_read(tmp_path):
    res = _reset_svc(tmp_path, read=False).webserver_reset_defaults()
    assert not res.ok and "can't be read" in res.summary and "not proven off" in res.summary
    eff = res.data["effective"]
    assert (eff["remote_cessation_proven"], eff["remote_listener"], eff["listener_scope"]) == (False, "unknown", "unknown")
    assert not webserver.read_applied(Paths(runtime_root=tmp_path))         # no record of what is not proven to run


class _FirstReadAfterTheReloadFails(FakeSystem):
    """nginx keeps the console on 0.0.0.0:8443; the socket table can't be read once, right after the reload."""

    fails = 0

    def run(self, argv, timeout, cwd=None, env=None):
        self.fails += list(argv)[:3] == ["nginx", "-s", "reload"]
        return super().run(argv, timeout, cwd, env)

    def tcp_listeners(self):
        if self.fails:
            self.fails -= 1
            raise OSError("/proc/net/tcp unreadable")
        return super().tcp_listeners()


def test_reset_does_not_mix_an_unread_listener_list_with_a_later_one(tmp_path):
    svc = _reset_svc(tmp_path)
    fake = _FirstReadAfterTheReloadFails(commands=dict(svc._system.runner.commands),
                                         listeners=[Listener(family="ipv4", ip="0.0.0.0", port=8443, inode=7)])
    res = ControllerService(system=fake.system, paths=svc._paths).webserver_reset_defaults()
    assert fake.fails == 0                                                   # the failing read was used
    assert not res.ok and res.data["effective"]["remote_cessation_proven"] is False
    assert res.data["effective"]["remote_listener"] == "unknown"


def test_reset_refuses_cessation_while_the_console_listener_stays_exposed(tmp_path):
    # a live console listener on 0.0.0.0:8443 that survives the reload -> cessation is NOT proven,
    # and `remote_listener`/`listener_scope` truthfully say exposed (not a stale, inconsistent block).
    svc = _reset_svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 8443, "inode": 7}])
    res = svc.webserver_reset_defaults()
    assert not res.ok and "console listener" in res.summary
    eff = res.data["effective"]
    assert eff["remote_cessation_proven"] is False
    assert eff["remote_listener"] is True and eff["listener_scope"] == "exposed"


class _NginxRebindsOnlyOnRestart(FakeSystem):
    """Real nginx: a reload cannot move a held 0.0.0.0:8443 to 127.0.0.1:8443 (the master keeps its
    OLD config); only `systemctl --user restart lhpc-nginx.service` rebinds it."""

    after_restart = [Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=8)]

    def run(self, argv, timeout, cwd=None, env=None):
        if list(argv) == ["systemctl", "--user", "restart", "lhpc-nginx.service"]:
            self.calls.append(list(argv))
            self.listeners = list(self.after_restart)
            return CR(0, "", "")
        return super().run(argv, timeout, cwd, env)


def _exposed_reset_svc(tmp_path, extra=()):
    svc = _reset_svc(tmp_path)
    fake = _NginxRebindsOnlyOnRestart(commands=dict(svc._system.runner.commands),
                                      listeners=[Listener(family="ipv4", ip="0.0.0.0", port=8443,
                                                          inode=7), *extra])
    return ControllerService(system=fake.system, paths=svc._paths), fake


_RESTART = ["systemctl", "--user", "restart", "lhpc-nginx.service"]


def test_reset_restarts_nginx_when_the_reload_cannot_rebind_the_console(tmp_path, monkeypatch):
    monkeypatch.delenv("INVOCATION_ID", raising=False)            # an operator shell
    svc, fake = _exposed_reset_svc(tmp_path)
    res = svc.webserver_reset_defaults()
    assert _RESTART in fake.calls
    assert res.ok, res.summary
    eff = res.data["effective"]
    assert eff["remote_cessation_proven"] is True and eff["listener_scope"] == "loopback"


_OLD_PROXY = Listener(family="ipv4", ip="0.0.0.0", port=8444, inode=9)


def _with_a_remote_stack_proxy(svc):
    svc.stack_web_configure("meshcom@r1", mode="lan", port=8444, cidrs=["192.168.0.0/24"], confirm=True)


def test_reset_proves_cessation_when_the_restart_removes_the_console_and_a_stack_proxy(tmp_path,
                                                                                      monkeypatch):
    # The old nginx config holds the console on 0.0.0.0:8443 AND a remote stack proxy; the reload
    # moves neither. After the restart both are gone: proven, from listeners read after the restart.
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    svc, fake = _exposed_reset_svc(tmp_path, [_OLD_PROXY])
    _with_a_remote_stack_proxy(svc)
    res = svc.webserver_reset_defaults()
    assert _RESTART in fake.calls
    assert res.ok, res.summary
    assert res.data["effective"]["remote_cessation_proven"] is True


@pytest.mark.parametrize("mode", ["lan", "local"])
def test_reset_switches_off_a_page_that_was_switched_on_right_before_it_and_looks_at_its_port(tmp_path, monkeypatch, mode):
    # Another request saves the page after the click and before the reset has the settings' lock. The reload does not take
    # the page's listener away: one on the network is named, and the end of remote access is not claimed.
    lan = mode == "lan"
    svc = _reset_svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0" if lan else "127.0.0.1", "port": 8444, "inode": 7}])
    cfgmod.save_webserver_config(svc._paths, port=8443)
    assert not svc.config().stackweb                                    # what is cached must not decide: the file keeps its time stamp
    toml = tmp_path / "config" / "local.toml"
    others, real = [ControllerService(system=svc._system, paths=svc._paths)], cfgmod.config_lock

    def lock(*a, **k):
        if others:
            then = toml.stat()
            assert others.pop().stack_web_configure("meshcom@r1", mode=mode, port=8444, cidrs=["192.168.0.0/24"], confirm=True).ok
            os.utime(toml, ns=(then.st_atime_ns, then.st_mtime_ns))
        return real(*a, **k)
    monkeypatch.setattr(cfgmod, "config_lock", lock)
    res = svc.webserver_reset_defaults()
    assert "  disabled stack web-UI proxy: meshcom@r1" in res.details, (res.summary, res.details)
    assert (res.ok, res.data["effective"]["remote_cessation_proven"]) == (not lan, not lan), (res.summary, res.details)
    assert any("meshcom@r1 (port 8444)" in d for d in res.details) == lan
    page = load_config(svc._paths).stackweb["meshcom@r1"]
    assert (page.enabled, page.port, page.mode) == (False, 0, mode)


def test_a_reset_that_cannot_write_the_nginx_config_says_what_it_saved(tmp_path, monkeypatch):
    # The disk gets full after the save: nginx keeps the old settings, remote ones too.
    svc = _reset_svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 8443, "inode": 7}])
    cfgmod.save_webserver_config(svc._paths, port=8443, bind="0.0.0.0", remote_exposed=True, allowed_cidrs=["192.168.0.0/24"])

    def full(*_a):
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
    monkeypatch.setattr(webserver, "promote_config", full)
    res = svc.webserver_reset_defaults()
    assert not res.ok and res.summary.startswith("defaults saved, but") and os.strerror(errno.ENOSPC) in res.summary
    assert "remote access not proven off" in res.summary and not load_config(svc._paths).webserver.remote_exposed


def _reset_svc_default_port_taken(tmp_path):
    """The console is on the network on port 9000 with a stack page beside it; another program holds 8443."""
    svc = _reset_svc(tmp_path)
    cfgmod.save_webserver_config(svc._paths, bind="0.0.0.0", port=9000, remote_exposed=True, allowed_cidrs=["192.168.0.0/24"])
    other = Listener("ipv4", "127.0.0.1", 8443, 5)
    fake = _NginxRebindsOnlyOnRestart(commands=dict(svc._system.runner.commands), owners={5: 4194999},     # above pid_max
                                      listeners=[Listener("ipv4", "0.0.0.0", 9000, 7), other])
    fake.after_restart = [Listener("ipv4", "127.0.0.1", 9000, 8), other]
    svc = ControllerService(system=fake.system, paths=svc._paths)
    _with_a_remote_stack_proxy(svc)
    return svc, fake


def test_reset_keeps_the_consoles_port_while_another_program_holds_the_default_one(tmp_path, monkeypatch):
    # nginx cannot move to a port that another program holds: a reload would change nothing, a restart would leave nginx
    # down. What a reset is for, the end of remote access, needs no other port.
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    svc, _fake = _reset_svc_default_port_taken(tmp_path)
    res = svc.webserver_reset_defaults()
    assert res.ok and "stays on port 9000" in res.summary and "8443 is in use" in res.summary, res.summary
    saved = svc.config()
    assert (saved.webserver.bind, saved.webserver.port, saved.webserver.remote_exposed) == ("127.0.0.1", 9000, False)
    assert not saved.stackweb["meshcom@r1"].enabled
    assert webserver.read_applied(svc._paths)["console"]["port"] == 9000


def test_reset_keeps_the_port_nginx_has_not_one_saved_without_an_apply(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "x")
    svc = _applied_then_kept_by_nginx(tmp_path, kept=9443)
    cfgmod.save_webserver_config(svc._paths, port=9500)
    svc._invalidate_config()
    monkeypatch.setattr(webserver, "port_in_use", lambda *a, **k: {"port": 8443, "held": "is"})
    res = svc.webserver_reset_defaults()
    assert "stays on port 9443" in res.summary and svc.config().webserver.port == 9443, res.summary


@pytest.mark.parametrize("saved", [9000, 8443], ids=["another port", "the port of the last Apply"])
def test_reset_with_nginx_stopped_keeps_the_saved_port(tmp_path, monkeypatch, saved):
    # The last Apply had the console on 8443, which another program holds now; 9000 can be saved because of that.
    monkeypatch.setenv("INVOCATION_ID", "x")
    svc, _fake = _reset_svc_default_port_taken(tmp_path)
    webserver.write_evidence(svc._paths, {"applied_snapshot": {"console": {"bind": "127.0.0.1", "port": 8443}, "proxies": []}})
    svc._paths.under(*webserver.NGINX_PID).unlink()
    cfgmod.save_webserver_config(svc._paths, port=saved)
    svc._invalidate_config()
    assert f"stays on port {saved}" in svc.webserver_reset_defaults().summary and svc.config().webserver.port == saved


@pytest.mark.parametrize("taken, kept", [((8443, 9443), 9000), ((8443,), 9443), ((8443, 9443, 9000), 9443)],
                         ids=["the applied one is taken", "the applied one is free", "none is free"])
def test_reset_with_nginx_stopped_keeps_a_port_that_is_free(tmp_path, monkeypatch, taken, kept):
    # Saved: 9000; the last Apply had the console on 9443.
    monkeypatch.setenv("INVOCATION_ID", "x")
    svc, fake = _reset_svc_default_port_taken(tmp_path)
    webserver.write_evidence(svc._paths, {"applied_snapshot": {"console": {"bind": "127.0.0.1", "port": 9443}, "proxies": []}})
    svc._paths.under(*webserver.NGINX_PID).unlink()
    fake.listeners[:] = [Listener("ipv4", "127.0.0.1", port, 5) for port in taken]
    summary = svc.webserver_reset_defaults().summary
    saved = svc.config().webserver
    assert f"stays on port {kept}:" in summary and (saved.port, saved.remote_exposed) == (kept, False), summary


@pytest.mark.parametrize("why, says", [("console", "STILL bound remotely"), ("stopped", "nginx is not running"),
                                       ("reload", "nginx reload failed"), ("unread", "listeners can't be read"),
                                       ("invalid", "loopback config invalid")])
def test_reset_that_proves_nothing_names_the_kept_port_too(tmp_path, monkeypatch, why, says):
    # The console's page shows the summary alone.
    monkeypatch.setenv("INVOCATION_ID", "x")                      # the managed console: no restart
    svc, fake = _reset_svc_default_port_taken(tmp_path)
    if why == "stopped":
        svc._paths.under(*webserver.NGINX_PID).unlink()
    elif why == "reload":
        monkeypatch.setattr(webserver, "reload", lambda system, paths: ("failed", "no answer"))
    elif why == "unread":
        def reload(system, paths):
            fake.listeners = []
            return "reloaded", "nginx reloaded"
        monkeypatch.setattr(webserver, "reload", reload)
    elif why == "invalid":
        monkeypatch.setattr(webserver, "stage_and_validate", lambda *a, **k: (False, "bad line", None))
    res = svc.webserver_reset_defaults()
    assert not res.ok and says in res.summary, res.summary
    assert "stays on port 9000" in res.summary and "8443 is in use" in res.summary, res.summary
    assert svc.config().webserver.port == 9000


def test_reset_does_not_claim_cessation_while_a_stack_proxy_listener_survives(tmp_path, monkeypatch):
    # A stack proxy still listening off-loopback after the restart is a remote listener: reset
    # re-reads it instead of trusting the disabled config.
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    svc, fake = _exposed_reset_svc(tmp_path, [_OLD_PROXY])
    fake.after_restart = [Listener(family="ipv4", ip="127.0.0.1", port=8443, inode=8), _OLD_PROXY]
    _with_a_remote_stack_proxy(svc)
    res = svc.webserver_reset_defaults()
    assert _RESTART in fake.calls
    assert not res.ok and "stack web-UI proxy" in res.summary
    assert res.data["effective"]["remote_cessation_proven"] is False
    assert res.data["effective"]["listener_scope"] == "loopback"
    assert any("meshcom@r1" in d and "8444" in d for d in res.details)


def _applied_then_kept_by_nginx(tmp_path, kept):
    """An Apply with the console on 9443 and the MeshCom page on 8444; nginx then keeps `kept` through every reload."""
    svc = _reset_svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": kept, "inode": 7}])
    cfgmod.save_webserver_config(svc._paths, port=9443)
    _with_a_remote_stack_proxy(svc)
    config = svc.config()
    webserver.write_evidence(svc._paths, {"effective": {}})
    webserver.record_applied(svc._paths, svc._ws_policy(svc._stack_web_proxies(config), config))
    return svc


@pytest.mark.parametrize("saved_port", [9443, 9500])                          # as applied, or changed without an Apply
def test_reset_names_the_applied_console_port_that_nginx_keeps(tmp_path, monkeypatch, saved_port):
    monkeypatch.setenv("INVOCATION_ID", "x")
    svc = _applied_then_kept_by_nginx(tmp_path, kept=9443)
    cfgmod.save_webserver_config(svc._paths, port=saved_port)
    svc._invalidate_config()
    res = svc.webserver_reset_defaults()
    assert not res.ok and "console listener" in res.summary
    assert any("exposed on port 9443" in d for d in res.details)
    assert res.next_commands == ["lhpc webserver apply"]
    assert res.data["effective"]["remote_cessation_proven"] is False
    assert webserver.read_applied(svc._paths)["console"]["port"] == 9443      # the default policy is not recorded


@pytest.mark.parametrize("saved_port, taken_by", [                             # without an Apply since:
    (8500, None), (0, None), (0, "meshcore")])                                # changed, off, off and its port reused
def test_reset_names_the_applied_proxy_port_that_nginx_keeps(tmp_path, saved_port, taken_by):
    svc = _applied_then_kept_by_nginx(tmp_path, kept=8444)
    cfgmod.save_stackweb_config(svc._paths, "meshcom@r1", port=saved_port)
    if taken_by:
        cfgmod.save_stackweb_config(svc._paths, taken_by, port=8444)
    svc._invalidate_config()
    res = svc.webserver_reset_defaults()
    assert not res.ok and "stack web-UI proxy" in res.summary
    assert any("meshcom@r1" in d and "8444" in d for d in res.details)
    assert res.data["effective"]["remote_cessation_proven"] is False
    assert [p["port"] for p in webserver.read_applied(svc._paths)["proxies"]] == [8444]


def test_a_reset_that_nginx_did_not_follow_hides_no_open_page(tmp_path, monkeypatch):
    # The console's unit can't read nginx's sockets. nginx keeps its config, with Meshtastic's page on 8445 and MeshCom's on
    # 9300, both open to the network. The record of the last Apply is behind: it has MeshCom's on 9100.
    monkeypatch.setenv("INVOCATION_ID", "x")
    svc = _reset_svc(tmp_path)
    lan = {"mode": "lan", "cidrs": ["192.168.0.0/24"], "confirm": True}
    assert svc.stack_web_configure("meshtastic@r1", port=8445, **lan).ok
    assert svc.stack_web_configure("meshcom@r1", port=9100, **lan).ok
    config = svc.config()
    webserver.write_evidence(svc._paths, {"applied_snapshot": svc._ws_policy(svc._stack_web_proxies(config), config)})
    assert svc.stack_web_configure("meshcom@r1", port=9300, **lan).ok
    held = {8443: "127.0.0.1", 8445: "0.0.0.0", 9300: "0.0.0.0"}
    svc._paths.under(*webserver.NGINX_CONF).parent.mkdir(parents=True, exist_ok=True)
    svc._paths.under(*webserver.NGINX_CONF).write_text("".join(f"  listen {ip}:{port} ssl;\n" for port, ip in held.items()))
    svc = ControllerService(paths=svc._paths, system=FakeSystem(commands=dict(svc._system.runner.commands), owner_incomplete=set(held),
                            listeners=[Listener("ipv4", ip, port, port) for port, ip in held.items()]).system)
    res = svc.webserver_reset_defaults()
    assert not res.ok and all(any(re.search(rf"port {port}\b", d) for d in res.details) for port in (8445, 9300)), (res.summary, res.details)
    view = svc.stack_web_view("meshtastic@r1")
    assert (view["live_port"], view["listen_scope"], view["pending"]) == (8445, "exposed", True)


def test_reset_restarts_nginx_when_it_keeps_the_console_on_its_old_port(tmp_path, monkeypatch):
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    svc, fake = _exposed_reset_svc(tmp_path)
    fake.listeners = [Listener(family="ipv4", ip="0.0.0.0", port=9443, inode=7)]
    cfgmod.save_webserver_config(svc._paths, port=9443)
    res = svc.webserver_reset_defaults()
    assert _RESTART in fake.calls
    assert res.ok and res.data["effective"]["listener_scope"] == "loopback"


def test_reset_inside_the_web_unit_names_apply_as_the_way_out(tmp_path, monkeypatch):
    monkeypatch.setenv("INVOCATION_ID", "x")                      # the managed console: no bus
    svc, fake = _exposed_reset_svc(tmp_path)
    res = svc.webserver_reset_defaults()
    assert _RESTART not in fake.calls
    assert not res.ok and res.data["effective"]["remote_cessation_proven"] is False
    assert res.next_commands == ["lhpc webserver apply"]


def test_reset_persists_a_consistent_non_exposed_scope_when_cessation_is_proven(tmp_path, monkeypatch):
    # verify() runs BEFORE the reload and records the pre-reset (exposed) scope; reset must
    # RE-READ after the reload and persist a consistent block. Simulate the 0.0.0.0 -> 127.0.0.1
    # transition: first listener_scope call (verify, pre-reload) sees exposed, the post-reload
    # re-read sees loopback.
    svc = _reset_svc(tmp_path)
    calls = {"n": 0}

    def _scope(system, port, listeners=None):
        calls["n"] += 1
        return "exposed" if calls["n"] == 1 else "loopback"    # pre-reload exposed, then ceased
    monkeypatch.setattr(webserver, "listener_scope", _scope)
    res = svc.webserver_reset_defaults()
    assert res.ok and res.data["effective"]["remote_cessation_proven"] is True
    # the persisted scope reflects the POST-reload state, not verify's stale pre-reload "exposed"
    eff = res.data["effective"]
    assert eff["listener_scope"] == "loopback" and eff["remote_listener"] is False
    on_disk = webserver.read_evidence(svc._paths)["effective"]
    assert on_disk["listener_scope"] == "loopback"


def test_reset_leaves_a_local_only_proxy_alone_is_still_provable(tmp_path):
    # A `local` proxy binds loopback, so it is NOT a remote listener — but reset still disables it,
    # because "reset to defaults" means defaults, and cessation is trivially proven.
    svc = _reset_svc(tmp_path)
    assert svc.stack_web_configure("meshcom@r1", mode="local", port=8444).ok
    res = svc.webserver_reset_defaults()
    assert res.ok and res.data["effective"]["remote_cessation_proven"] is True
    assert not svc.config().stackweb["meshcom@r1"].enabled


def test_reset_restores_https_from_a_valid_http_console(tmp_path):
    # An http console stores access_mode=no-auth. Reset restores a cert-based access mode, so it
    # MUST restore scheme=https in the SAME save — otherwise the writer rejects http+cert-auth and
    # the reset raises ConfigError before it can disable proxies or prove cessation.
    p = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    cfgmod.save_webserver_config(p, scheme="http", access_mode="no-auth")
    svc = _reset_svc(tmp_path)
    # http+lan is a cleartext remote listener -> elevated; needs the strong phrase.
    assert svc.stack_web_configure("meshcom@r1", mode="lan", port=8444,
                                   scheme="http", access_mode="no-auth",
                                   cidrs=["192.168.0.0/24"],
                                   confirm=True, confirm_public=True).ok
    assert svc.config().webserver.scheme == "http"             # precondition
    assert svc.config().stackweb["meshcom@r1"].enabled
    res = svc.webserver_reset_defaults()
    assert res.ok, res.summary                                 # no ConfigError, no failure
    cfg = svc.config().webserver
    assert cfg.scheme == "https" and cfg.access_mode == "local-open-remote-auth"
    assert not svc.config().stackweb["meshcom@r1"].enabled        # proxy disabled
    assert res.data["effective"]["remote_cessation_proven"] is True


def test_webserver_panel_is_the_last_sub_section_and_styled_like_the_others(tmp_path, web):
    svc = _svc_stackweb_verify(tmp_path)
    doc = parse(web(service_factory=lambda: svc).get("/stacks?open=meshcom").get_data(as_text=True))
    row = doc.within(doc.by_id("stackrow-meshcom"))
    # same element/class as Install, Info, Settings — not a nested stackrow
    el = row.by_id("stack-webserver-meshcom@r1")
    assert el is not None and el.tag == "details" and el.has_class("advcfg")
    assert [d["id"] for d in row.find("details", class_="stackrow")] == ["stackrow-meshcom"]
    # LAST: after Install and after Settings
    assert doc.index(row.by_id("stack-install-meshcom")) < doc.index(el)
    assert doc.index(row.by_id("stack-settings-meshcom")) < doc.index(el)


# ===== raw endpoint verdicts, proxy containment, and desired-vs-applied proxy policy =====
#
# Rendered through `dashboard_webservers` / `stack_web_view` / `security_pill`, not through the
# helpers underneath them: every one of the bugs below was a wiring fault that the helper-level
# tests were individually happy with.

def _sc(port, *, proto="tcp", family="dual", addr="*", **kw):
    return {"proto": proto, "family": family, "addr": addr, "port": port, **kw}


def _fw(*, mode="secure-default", eps=(), ing=(), extra=(), **kw):
    st = {"installed": True, "config_ok": True, "live_ok": True, "transitional": False,
          "candidate": {"mode": mode, "endpoints": list(eps), "proxy_ingress": list(ing),
                        "extra_allow": list(extra)}}
    st.update(kw)
    return st


def _meshtastic_svc(tmp_path, listeners, fw=None, monkeypatch=None):
    """meshtasticd RUNNING with the given live sockets, and an optional verified firewall."""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    fake = FakeSystem(cmdlines_data={70: ["/opt/meshtasticd", "-c", "meshtasticd.yaml"]},
                      listeners=[Listener(**l) for l in listeners])
    svc = ControllerService(system=fake.system, paths=Paths(runtime_root=tmp_path))
    if fw is not None:
        monkeypatch.setattr(type(svc), "firewall_status", lambda self: fw)
    return svc


_MT_4403 = {"family": "ipv4", "ip": "0.0.0.0", "port": 4403, "inode": 1}
_MT_9443 = {"family": "ipv4", "ip": "0.0.0.0", "port": 9443, "inode": 2}


def _port_rows(svc):
    return {r["port"]: r for r in svc.dashboard_webservers() if r["kind"] == "port"}


def test_a_raw_https_endpoint_gets_its_own_security_verdict(tmp_path):
    # 9443 is Meshtastic's web GUI: scheme https, NO authentication, no bind knob. Excluding it
    # from the raw model by SCHEME meant the box asserted containment for 4403 while an equally
    # open listener sat next to it. The rule is the endpoint's no-auth firewall metadata, not a
    # hardcoded stack or port.
    rows = _port_rows(_meshtastic_svc(tmp_path, [_MT_4403, _MT_9443]))
    assert set(rows) >= {"4403", "9443"}                       # BOTH are represented
    assert rows["9443"]["scheme"] == "https"
    for p in ("4403", "9443"):
        assert rows[p]["exposure"] == {"level": "bad", "label": "public · firewall not verified"}, p


def test_deny_default_greens_both_raw_meshtastic_endpoints(tmp_path, monkeypatch):
    fw = _fw(eps=[_sc(4403, selected=False, deny_default=True, allow_cidrs=[]),
                  _sc(9443, selected=False, deny_default=True, allow_cidrs=[])])
    svc = _meshtastic_svc(tmp_path, [_MT_4403, _MT_9443], fw, monkeypatch)
    rows = _port_rows(svc)
    for p in ("4403", "9443"):
        assert rows[p]["exposure"] == {"level": "ok", "label": "blocked by firewall"}, p
    assert svc.security_pill(svc.dashboard_webservers())["level"] == "ok"


def test_an_open_raw_9443_reds_the_box_even_while_4403_stays_denied(tmp_path, monkeypatch):
    # The aggregate must never stay green because the API half is contained: the web GUI is a
    # separate listener and an unauthenticated one.
    fw = _fw(eps=[_sc(4403, selected=False, deny_default=True, allow_cidrs=[]),
                  _sc(9443, selected=True, allow_cidrs=[])])          # opened by the operator
    svc = _meshtastic_svc(tmp_path, [_MT_4403, _MT_9443], fw, monkeypatch)
    rows = _port_rows(svc)
    assert rows["4403"]["exposure"]["label"] == "blocked by firewall"
    assert rows["9443"]["exposure"] == {"level": "bad", "label": "public"}
    assert svc.security_pill(svc.dashboard_webservers())["level"] == "bad"


def test_a_denied_upstream_is_not_reachable_around_the_proxy(tmp_path, monkeypatch):
    # "Bound off-loopback" alone raised "reachable directly, bypassing this proxy's
    # authentication" for endpoints the managed firewall drops by default — they bypass nothing.
    fw = _fw(eps=[_sc(9443, selected=False, deny_default=True, allow_cidrs=[])])
    svc = _meshtastic_svc(tmp_path, [_MT_9443], fw, monkeypatch)
    assert svc.stack_web_configure("meshtastic@r1", mode="local", port=8445).ok
    assert svc.stack_web_view("meshtastic@r1")["bypassable"] is False
    warnings = svc.webserver_monitor().data.get("warnings", [])
    assert not any("bypassing" in w["text"] for w in warnings)
    assert svc.webserver_verify().data["checks"].get("upstream_bypass_stacks", []) == []


def test_a_transitional_ruleset_still_proves_a_denied_upstream(tmp_path, monkeypatch):
    # A pending transition cleanup keeps the early DROP ahead of every transition rule, so a
    # dropped upstream bypasses nothing while the cleanup is pending.
    fw = _fw(eps=[_sc(9443, selected=False, deny_default=True, allow_cidrs=[])], transitional=True)
    svc = _meshtastic_svc(tmp_path, [_MT_9443], fw, monkeypatch)
    assert svc.stack_web_configure("meshtastic@r1", mode="local", port=8445).ok
    view = svc.stack_web_view("meshtastic@r1")
    assert view["upstream_scope"] == "exposed" and view["bypassable"] is False
    monitor = svc.webserver_monitor().data
    assert [p["bypassable"] for p in monitor["stack_proxies"]
            if p["stack_id"] == "meshtastic@r1"] == [False]           # the proxy row is there
    assert not any("bypassing" in w["text"] for w in monitor["warnings"])


@pytest.mark.parametrize("verdict,eps,bypassable", [
    ("restricted", [_sc(9443, selected=True, allow_cidrs=["192.168.0.0/24"])], True),
    ("open", [_sc(9443, selected=True, allow_cidrs=[])], True),
    ("unknown", [], True),
])
def test_anything_short_of_denied_still_bypasses_the_proxy(tmp_path, monkeypatch, verdict,
                                                           eps, bypassable):
    svc = _meshtastic_svc(tmp_path, [_MT_9443], _fw(eps=eps), monkeypatch)
    assert svc.stack_web_configure("meshtastic@r1", mode="local", port=8445).ok
    assert svc.stack_web_view("meshtastic@r1")["bypassable"] is bypassable, verdict


def test_a_loopback_or_absent_upstream_bypasses_nothing(tmp_path):
    loopback = _meshtastic_svc(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1",
                                           "port": 9443, "inode": 1}])
    assert loopback.stack_web_configure("meshtastic@r1", mode="local", port=8445).ok
    assert loopback.stack_web_view("meshtastic@r1")["bypassable"] is False


def _proxy_applied(tmp_path, monkeypatch=None, fw=None, **cfg):
    """A meshtastic proxy whose policy has really been APPLIED, with its listener live on 8445."""
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    import os
    from lhpc.core import runtime_fs
    paths = Paths(runtime_root=tmp_path)
    boot = ControllerService(system=FakeSystem().system, paths=paths)
    assert boot.webserver_init(dns_sans=["pi.local"]).ok
    assert boot.stack_web_configure("meshtastic@r1", **cfg).ok
    runtime_fs.mkdir(paths, "state", "run")
    runtime_fs.write_marker(paths, paths.under(*webserver.NGINX_PID), str(os.getpid()))
    staged = str(paths.under(*webserver.NGINX_CONF_STAGED))
    live = str(paths.under(*webserver.NGINX_CONF))
    fake = FakeSystem(commands={("nginx", "-v"): CR(0, "", "nginx/1.24"),
                                ("nginx", "-t", "-c", staged): CR(0, "", "ok"),
                                ("nginx", "-s", "reload", "-c", live): CR(0, "", "")},
                      cmdlines_data={70: ["/opt/meshtasticd", "-c", "meshtasticd.yaml"]},
                      listeners=[Listener("ipv4", "127.0.0.1", 8443, 1),   # loopback console
                                 Listener("ipv4", "0.0.0.0", 8445, 3),     # the proxy itself
                                 Listener("ipv4", "127.0.0.1", 9443, 2)])  # upstream, loopback
    svc = ControllerService(system=fake.system, paths=paths)
    if fw is not None:
        monkeypatch.setattr(type(svc), "firewall_status", lambda self: fw)
    assert svc.webserver_apply().ok
    return svc


def test_a_saved_proxy_narrowing_cannot_improve_the_live_proxy(tmp_path):
    # Same law as the console: mode/scheme/auth/CIDRs only reach nginx at Apply, so the live
    # listener keeps being coloured by the policy that was actually activated.
    svc = _proxy_applied(tmp_path, mode="lan", port=8445, scheme="https", access_mode="no-auth",
                         cidrs=["192.168.0.0/24"], confirm=True, confirm_public=True)
    applied = webserver.applied_proxy(webserver.read_applied(svc._paths), "meshtastic@r1")
    assert applied["access_mode"] == "no-auth" and applied["port"] == 8445
    assert svc.stack_web_view("meshtastic@r1")["posture"]["sec_level"] == "bad"
    for field in ({"access_mode": "auth-everywhere"}, {"mode": "local"},
                  {"cidrs": ["192.168.0.5/32"]}):
        assert svc.stack_web_configure("meshtastic@r1", confirm=True, **field).ok
        assert svc.stack_web_view("meshtastic@r1")["posture"]["sec_level"] == "bad", field
    r = svc.webserver_verify()                                # verify never advances it
    assert not r.ok and r.data["checks"]["stack_listener_mismatch_stacks"] == ["meshtastic@r1"]                                    # verify never advances it
    assert webserver.applied_proxy(webserver.read_applied(svc._paths),
                                   "meshtastic@r1")["access_mode"] == "no-auth"


_HOME, _EVERY, _HALVES = ["192.168.0.0/24"], ["0.0.0.0/0"], ["0.0.0.0/1", "128.0.0.0/1"]


@pytest.mark.parametrize("mode,cidrs,iface,level,box", [
    ("public", _HOME, "LAN", "ok", "secure"),
    ("lan", _EVERY, "All interfaces", "warn", "review"),
    ("lan", _HALVES, "All interfaces", "warn", "review"),
    ("public", _EVERY, "All interfaces", "warn", "review"),             # control: as before
], ids=["public-home", "lan-every", "lan-halves", "public-every"])
def test_a_live_proxy_is_coloured_by_its_applied_range_not_by_its_modes_name(tmp_path, mode, cidrs, iface, level, box):
    svc = _proxy_applied(tmp_path, mode=mode, port=8445, scheme="https", access_mode="auth-everywhere",
                         cidrs=cidrs, confirm=True, confirm_public=True)
    p = svc.stack_web_view("meshtastic@r1")["posture"]
    assert (p["iface"], p["iface_level"], p["sec_level"]) == (iface, level, level)
    assert svc.security_pill()["label"] == box
    # The stored flag keeps the form of older releases, the mode's name: so their records read right without a new
    # Apply, and an update still finds the applied policy equal to the saved one.
    assert webserver.applied_proxy(webserver.read_applied(svc._paths), "meshtastic@r1")["public"] is (mode == "public")


@pytest.mark.parametrize("mode,cidrs,iface,level", [
    ("public", _HOME, "LAN", "ok"),
    ("lan", _EVERY, "All interfaces", "warn"),
    ("local", _EVERY, "Local", "ok"),                                   # control: loopback, whatever the range
], ids=["public-home", "lan-every", "local-every"])
def test_a_proxy_that_does_not_listen_is_coloured_by_its_saved_range(tmp_path, mode, cidrs, iface, level):
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 8770, "inode": 1}])     # the listeners were read
    assert svc.stack_web_configure("meshcom@r1", mode=mode, port=8444, cidrs=cidrs, confirm=True,
                                   confirm_public=True).ok
    view = svc.stack_web_view("meshcom@r1")
    assert view["listen_scope"] == "absent"
    assert (view["posture"]["iface"], view["posture"]["sec_level"]) == (iface, level)


@pytest.mark.parametrize("mode,cidrs,iface,level,box", [
    ("public", _HOME, "LAN", "warn", "lan-exposed"),
    ("lan", _EVERY, "All interfaces", "bad", "exposed"),
], ids=["public-home", "lan-every"])
def test_a_verified_restriction_softens_a_no_auth_proxy_by_its_range(tmp_path, monkeypatch, mode, cidrs, iface, level,
                                                                     box):
    fw = _fw(ing=[_sc(8445, allow_cidrs=_HOME)])
    svc = _proxy_applied(tmp_path, monkeypatch, fw, mode=mode, port=8445, scheme="https", access_mode="no-auth",
                         cidrs=cidrs, confirm=True, confirm_public=True)
    p = svc.stack_web_view("meshtastic@r1")["posture"]
    assert (p["iface"], p["auth_level"], p["sec_level"]) == (iface, level, level)
    assert svc.security_pill()["label"] == box


def test_a_verified_source_restriction_makes_a_live_no_auth_proxy_yellow(tmp_path, monkeypatch):
    fw = _fw(ing=[_sc(8445, allow_cidrs=["192.168.0.0/24"])])
    svc = _proxy_applied(tmp_path, monkeypatch, fw, mode="lan", port=8445, scheme="https",
                         access_mode="no-auth", cidrs=["192.168.0.0/24"], confirm=True,
                         confirm_public=True)
    p = svc.stack_web_view("meshtastic@r1")["posture"]
    assert p["sec_level"] == "warn" and p["warn_reason"] == "restricted_noauth"


@pytest.mark.parametrize("mode", ["lan", "public"])
@pytest.mark.parametrize("name,fw", [
    ("compatibility CIDRs are not restrictions",
     _fw(mode="compatibility", ing=[_sc(8445, allow_cidrs=["192.168.0.0/24"])])),
    ("a transitional ruleset proves no restriction",
     _fw(ing=[_sc(8445, allow_cidrs=["192.168.0.0/24"])], transitional=True)),
    ("an unverified ruleset proves nothing",
     _fw(ing=[_sc(8445, allow_cidrs=["192.168.0.0/24"])], live_ok=False)),
    ("an unrestricted allow is not a restriction", _fw(ing=[_sc(8445, allow_cidrs=[])])),
])
def test_unproven_containment_never_softens_a_live_no_auth_proxy(tmp_path, monkeypatch, name, fw, mode):
    svc = _proxy_applied(tmp_path, monkeypatch, fw, mode=mode, port=8445, scheme="https",
                         access_mode="no-auth", cidrs=["192.168.0.0/24"], confirm=True,
                         confirm_public=True)
    assert svc.stack_web_view("meshtastic@r1")["posture"]["sec_level"] == "bad", name


@pytest.mark.parametrize("mode", ["lan", "public"])
def test_remote_cleartext_http_proxy_stays_red_under_a_verified_restriction(tmp_path, monkeypatch, mode):
    fw = _fw(ing=[_sc(8445, allow_cidrs=["192.168.0.0/24"])])
    svc = _proxy_applied(tmp_path, monkeypatch, fw, mode=mode, port=8445, scheme="http",
                         access_mode="no-auth", cidrs=["192.168.0.0/24"], confirm=True,
                         confirm_public=True)
    p = svc.stack_web_view("meshtastic@r1")["posture"]
    assert p["scheme_level"] == "bad" and p["sec_level"] == "bad"


def test_the_intended_zero_state_is_constructible(tmp_path, monkeypatch):
    # The whole batch, in one rendered dashboard, exactly as the Zero 2W is meant to read:
    # secure-default firewall, an unauthenticated https console and Meshtastic proxy restricted to
    # the AP's /24, both raw Meshtastic listeners dropped, and KISS bound wide but restricted.
    import os
    from lhpc.core import config as cfgmod
    from lhpc.core import runtime_fs
    LAN = ["10.42.0.0/24"]
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    boot = ControllerService(system=FakeSystem().system, paths=paths)
    assert boot.webserver_init(dns_sans=["pi.local"]).ok
    cfgmod.save_webserver_config(paths, bind="0.0.0.0", port=8443, remote_exposed=True,
                                 access_mode="no-auth", allowed_cidrs=LAN, scheme="https")
    boot._invalidate_config()
    assert boot.stack_web_configure("meshtastic@r1", mode="lan", port=8445, scheme="https",
                             access_mode="no-auth", cidrs=LAN, confirm=True, confirm_public=True).ok
    runtime_fs.mkdir(paths, "state", "run")
    runtime_fs.write_marker(paths, paths.under(*webserver.NGINX_PID), str(os.getpid()))
    staged, live = (str(paths.under(*webserver.NGINX_CONF_STAGED)),
                    str(paths.under(*webserver.NGINX_CONF)))
    fake = FakeSystem(
        commands={("nginx", "-v"): CR(0, "", "nginx/1.24"),
                  ("nginx", "-t", "-c", staged): CR(0, "", "ok"),
                  ("nginx", "-s", "reload", "-c", live): CR(0, "", "")},
        cmdlines_data={70: ["/opt/meshtasticd", "-c", "meshtasticd.yaml"],
                       42: ["./loraham-kiss-tnc", "--kiss-port", "8001", "--kiss-host", "0.0.0.0"]},
        listeners=[Listener("ipv4", "0.0.0.0", 8443, 1), Listener("ipv4", "0.0.0.0", 8445, 2),
                   Listener("ipv4", "0.0.0.0", 4403, 3), Listener("ipv4", "0.0.0.0", 9443, 4),
                   Listener("ipv4", "0.0.0.0", 8001, 5)])
    svc = ControllerService(system=fake.system, paths=paths)
    fw = _fw(eps=[_sc(4403, selected=False, deny_default=True, allow_cidrs=[]),
                  _sc(9443, selected=False, deny_default=True, allow_cidrs=[]),
                  _sc(8001, selected=True, allow_cidrs=LAN)],
             ing=[_sc(8443, allow_cidrs=LAN), _sc(8445, allow_cidrs=LAN)])
    monkeypatch.setattr(type(svc), "firewall_status", lambda self: fw)
    assert svc.webserver_apply().ok                        # activation recorded

    rows = svc.dashboard_webservers()
    by_port = {r["port"]: r for r in rows if r["kind"] == "port"}
    console = next(r for r in rows if r["kind"] == "console")
    proxy = next(r for r in rows if r["kind"] == "stack" and r["sid"] == "meshtastic")
    assert console["posture"]["sec_level"] == "warn"                    # https no-auth, LAN-bound
    assert console["posture"]["warn_reason"] == "restricted_noauth"
    assert proxy["posture"]["sec_level"] == "warn"
    assert by_port["4403"]["exposure"] == {"level": "ok", "label": "blocked by firewall"}
    assert by_port["9443"]["exposure"] == {"level": "ok", "label": "blocked by firewall"}
    assert by_port["8001"]["exposure"] == {"level": "warn", "label": "LAN"}   # never "local"
    assert by_port["8001"]["warn_reason"] == "restricted_noauth"
    pill = svc.security_pill(rows)
    assert pill["level"] == "warn" and pill["label"] == "lan-exposed"
    assert not any("bypassing" in w["text"]
                   for w in svc.webserver_monitor().data.get("warnings", []))


def test_a_saved_proxy_port_move_keeps_advertising_the_port_that_still_answers(tmp_path, web):
    # `stack_web_view` already finds the OLD applied port after a saved-but-unapplied port change,
    # but that truth stopped there: the panel read "in sync" and the dashboard advertised the NEW
    # port, which nothing is listening on. The operator was handed a dead address while a working
    # one was live one line away.
    import os
    from lhpc.core import runtime_fs
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    boot = ControllerService(system=FakeSystem().system, paths=paths)
    assert boot.webserver_init(dns_sans=["pi.local"]).ok
    assert boot.stack_web_configure("meshtastic@r1", mode="lan", port=8445, scheme="https",
                             access_mode="no-auth", cidrs=["192.168.0.0/24"],
                             confirm=True, confirm_public=True).ok
    runtime_fs.mkdir(paths, "state", "run")
    runtime_fs.write_marker(paths, paths.under(*webserver.NGINX_PID), str(os.getpid()))
    staged, live = (str(paths.under(*webserver.NGINX_CONF_STAGED)),
                    str(paths.under(*webserver.NGINX_CONF)))
    fake = FakeSystem(
        commands={("nginx", "-v"): CR(0, "", "nginx/1.24"),
                  ("nginx", "-t", "-c", staged): CR(0, "", "ok"),
                  ("nginx", "-s", "reload", "-c", live): CR(0, "", "")},
        cmdlines_data={70: ["/opt/meshtasticd", "-c", "meshtasticd.yaml"]},
        listeners=[Listener("ipv4", "127.0.0.1", 8443, 1),    # loopback console
                   Listener("ipv4", "0.0.0.0", 8445, 2),      # the APPLIED proxy port
                   Listener("ipv4", "127.0.0.1", 9443, 3)])   # upstream, loopback
    svc = ControllerService(system=fake.system, paths=paths)
    assert svc.webserver_apply().ok                            # 8445 is now the applied policy

    # Save the SAME policy on a new port — no Apply. nginx keeps the 8445 socket it holds.
    assert svc.stack_web_configure("meshtastic@r1", port=8555, confirm=True,
                                   confirm_public=True).ok

    v = svc.stack_web_view("meshtastic@r1")
    assert v["cfg"].port == 8555                               # desired is untouched, for Settings
    assert v["live_port"] == 8445 and v["listen_scope"] == "exposed"
    assert v["pending"] is True                                # an Apply really is outstanding

    row = next(r for r in svc.dashboard_webservers()
               if r["kind"] == "stack" and r["sid"] == "meshtastic")
    assert row["port"] == 8445

    client = web(service_factory=lambda: svc)
    body = client.get("/", headers={"Host": "127.0.0.1"}).get_data(as_text=True)
    assert "127.0.0.1:8445" in body                             # the address that answers
    assert ":8555" not in body                                  # ...and not the one that does not

    # The Settings panel branches on the same live scope, so it must name the same port. It read
    # "Currently listening on port 8555 on all interfaces" and offered an Open link to 8555 —
    # describing, and linking to, a socket nothing is bound to.
    panel = client.get("/stacks?open=meshtastic",
                       headers={"Host": "127.0.0.1"}).get_data(as_text=True)
    assert "Currently listening on port 8445 on all interfaces" in panel
    assert "Currently listening on port 8555" not in panel
    assert "127.0.0.1:8445" in panel                             # the Open link and the pill
    assert ":8555" not in panel.replace('value="8555"', "")      # ...except the desired-port FIELD


def test_meshcore_webui_proxy_denies_all_lhpc_owned_operations(tmp_path):
    """The MeshCore Web UI is a Companion CLIENT that could otherwise mutate LHPC-owned node
    state (factory reset -> identity, radio/tx/tuning -> the daemon's LoRa config, position ->
    the GPS policy, name, admin reset -> device wipe/reboot). LHPC's reverse proxy MUST refuse
    each at the perimeter (the backend is loopback-only). This guard fails if a manifest edit
    or an upstream repin drops one — the deny surface must not silently shrink.
    """
    from lhpc.core.probes.backends import FakeSystem
    from lhpc.core.services import ControllerService
    from lhpc.core.paths import Paths
    from lhpc.core import webserver as ws
    from lhpc.core.webserver import StackWebProxy
    svc = ControllerService(system=FakeSystem().system, paths=Paths(runtime_root=tmp_path))
    required = {
        "/api/device/reset", "/api/device/radio", "/api/device/tx-power",
        "/api/device/tuning", "/api/device/position", "/api/device/name",
        "/api/admin/reset",
    }
    deny = set(_web_deny(svc, "meshcore@r2"))
    missing = required - deny
    assert not missing, f"MeshCore Web UI proxy no longer denies LHPC-owned operations: {missing}"
    # And they actually render as nginx 404s (a 403 logs the operator out of a SPA dashboard).
    up = _web_upstream(svc, "meshcore@r2")

    class _SWC:
        stack_id = "meshcore"; enabled = True; remote = False; allowed_cidrs = []
        scheme = "https"; port = 8446; access_mode = "auth-everywhere"

    out = ws.render_nginx_config(
        svc._paths, svc.config().webserver,
        [StackWebProxy(_SWC(), up[0], up[1], _web_deny(svc, "meshcore@r2"))])
    for p in required:
        assert f"location ~ {ws.deny_location_regex(p)} {{ return 404; }}" in out, \
            f"{p} not denied in nginx config"


# ===== 'Stacks Web Proxies' — ONE common policy for every eligible stack web UI =====

def _bulk_spies(svc, monkeypatch, apply_ok=True):
    """Count the single-write save and the single nginx apply; keep persistence REAL."""
    from lhpc.core import config as cfgmod2
    from lhpc.core.service_base import ActionResult
    saves, applies = [], []
    real = cfgmod2.save_stackweb_configs
    monkeypatch.setattr(cfgmod2, "save_stackweb_configs",
                        lambda paths, updates, **kw:
                        saves.append(dict(updates)) or real(paths, updates, **kw))
    monkeypatch.setattr(type(svc), "webserver_apply",
                        lambda self: applies.append(1) or ActionResult(
                            apply_ok, "applied" if apply_ok else "firewall gate pending",
                            data={} if apply_ok else {"firewall_gate": "pending"}))
    return saves, applies


def test_bulk_targets_every_eligible_stack_preserves_ports_and_applies_once(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    eligible = sorted(svc.stack_web_eligible())
    assert len(eligible) >= 2                                     # meaningful bulk
    kept_sid = eligible[0]
    cfgmod.save_stackweb_config(Paths(runtime_root=tmp_path), kept_sid, port=9000)
    svc._invalidate_config()
    saves, applies = _bulk_spies(svc, monkeypatch)
    r = svc.stack_webs_configure_apply(mode="local", scheme="https",
                                       access_mode="local-open-remote-auth", cidrs=[])
    assert r.ok, r.summary
    assert len(saves) == 1 and sorted(saves[0]) == eligible       # one write, full set
    assert len(applies) == 1                                      # one nginx activation
    after = load_config(Paths(runtime_root=tmp_path)).stackweb
    ports = [after[sid].port for sid in eligible]
    assert after[kept_sid].port == 9000                           # existing port NEVER changed
    assert len(set(ports)) == len(ports)                          # assigned defaults unique
    for sid in eligible:
        c = after[sid]
        assert (c.mode, c.scheme, c.access_mode) == ("local", "https", "local-open-remote-auth")
        assert c.port >= 1024


@pytest.mark.parametrize("kw,needle", [
    # LAN without any confirmation — refused before anything is written
    pytest.param(dict(mode="lan", scheme="https", access_mode="local-open-remote-auth",
                      cidrs=["192.168.0.0/24"]), "enable-remote", id="no-confirmation"),
    # http + certificate auth — technically impossible
    pytest.param(dict(mode="local", scheme="http", access_mode="auth-everywhere", cidrs=[]),
                 "no-auth", id="http-with-cert-auth"),
])
def test_bulk_failures_are_atomic(tmp_path, monkeypatch, kw, needle):
    svc = _svc(tmp_path)
    saves, applies = _bulk_spies(svc, monkeypatch)
    r = svc.stack_webs_configure_apply(**kw)
    assert not r.ok
    assert needle in r.summary + " ".join(r.details)
    assert saves == [] and applies == []                          # nothing written, nothing applied
    assert load_config(Paths(runtime_root=tmp_path)).stackweb == {}


def test_bulk_port_conflict_refuses_the_whole_set(tmp_path, monkeypatch):
    # A saved per-stack port equal to the console port poisons ONE candidate; the WHOLE set fails.
    svc = _svc(tmp_path)
    sid = sorted(svc.stack_web_eligible())[0]
    cfgmod.save_stackweb_config(Paths(runtime_root=tmp_path), sid, port=8443)   # console's port
    svc._invalidate_config()
    before = load_config(Paths(runtime_root=tmp_path)).stackweb
    saves, applies = _bulk_spies(svc, monkeypatch)
    r = svc.stack_webs_configure_apply(mode="local", scheme="https",
                                       access_mode="local-open-remote-auth", cidrs=[])
    assert not r.ok and "console" in " ".join(r.details)
    assert saves == [] and applies == []
    assert load_config(Paths(runtime_root=tmp_path)).stackweb == before


@pytest.mark.parametrize("kw,phrase,ok", [
    pytest.param(dict(mode="local", scheme="https", access_mode="local-open-remote-auth",
                      cidrs=[]), "", True, id="local-https-no-confirmation"),
    pytest.param(dict(mode="lan", scheme="https", access_mode="local-open-remote-auth",
                      cidrs=["192.168.0.0/24"]), "enable-remote", True, id="lan-normal-phrase"),
    pytest.param(dict(mode="public", scheme="https", access_mode="local-open-remote-auth",
                      cidrs=["0.0.0.0/0"]), "enable-remote", False, id="public-needs-danger"),
    pytest.param(dict(mode="public", scheme="https", access_mode="local-open-remote-auth",
                      cidrs=["0.0.0.0/0"]), "enable-remote-danger", True, id="public-danger-ok"),
    pytest.param(dict(mode="lan", scheme="https", access_mode="no-auth",
                      cidrs=["192.168.0.0/24"]), "enable-remote", False, id="noauth-needs-danger"),
    pytest.param(dict(mode="lan", scheme="http", access_mode="no-auth",
                      cidrs=["192.168.0.0/24"]), "enable-remote", False, id="http-needs-danger"),
    pytest.param(dict(mode="lan", scheme="http", access_mode="no-auth",
                      cidrs=["192.168.0.0/24"]), "enable-remote-danger", True, id="http-danger-ok"),
    pytest.param(dict(mode="lan", scheme="http", access_mode="auth-everywhere",
                      cidrs=["192.168.0.0/24"]), "enable-remote-danger", False,
                 id="http-cert-auth-always-refused"),
])
def test_bulk_exposure_contract_matches_the_single_stack_rules(tmp_path, monkeypatch, kw, phrase, ok):
    svc = _svc(tmp_path)
    _bulk_spies(svc, monkeypatch)
    r = svc.stack_webs_configure_apply(
        **kw, confirm=phrase in ("enable-remote", "enable-remote-danger"),
        confirm_public=(phrase == "enable-remote-danger"))
    assert r.ok is ok, (r.summary, r.details)


def test_individual_edit_after_bulk_changes_only_that_stack(tmp_path, monkeypatch):
    svc = _svc(tmp_path)
    _bulk_spies(svc, monkeypatch)
    assert svc.stack_webs_configure_apply(mode="local", scheme="https",
                                          access_mode="local-open-remote-auth", cidrs=[]).ok
    eligible = sorted(svc.stack_web_eligible())
    one, others = eligible[0], eligible[1:]
    svc._invalidate_config()
    before = load_config(Paths(runtime_root=tmp_path)).stackweb
    assert svc.stack_web_configure(one, mode="lan", cidrs=["10.0.0.0/24"], confirm=True).ok
    after = load_config(Paths(runtime_root=tmp_path)).stackweb
    assert after[one].mode == "lan" and after[one].allowed_cidrs == ("10.0.0.0/24",)
    for sid in others:
        assert after[sid] == before[sid]                          # untouched


def test_bulk_counts_saved_ports_of_currently_ineligible_stacks(tmp_path, monkeypatch):
    # REVIEW-FOUND: the single-stack path counts EVERY saved enabled entry when checking port
    # conflicts; the bulk path must too. A lingering [stackweb] entry for a stack that is not
    # currently eligible still holds its port — a bulk candidate would otherwise collide with
    # it the moment that stack becomes eligible again.
    svc = _svc(tmp_path)
    sid = sorted(svc.stack_web_eligible())[0]
    p = Paths(runtime_root=tmp_path)
    cfgmod.save_stackweb_config(p, "ghoststack", port=9000)      # saved, NOT eligible
    cfgmod.save_stackweb_config(p, sid, port=9000)               # eligible, same port
    svc._invalidate_config()
    before = load_config(p).stackweb
    saves, applies = _bulk_spies(svc, monkeypatch)
    r = svc.stack_webs_configure_apply(mode="local", scheme="https",
                                       access_mode="local-open-remote-auth", cidrs=[])
    assert not r.ok and "already used by another stack" in " ".join(r.details)
    assert saves == [] and applies == []
    assert load_config(p).stackweb == before


def test_bulk_candidates_are_computed_under_the_config_lock(tmp_path, monkeypatch):
    # AUDIT-FOUND (P1): candidates were computed from config read BEFORE the lock, so a
    # per-stack port edit racing into that window was stamped back to its stale value —
    # silently violating "existing nonzero ports are never changed". The invariant closing
    # the race BY CONSTRUCTION: the candidate walk, the conflict validation and the write
    # all happen while the ONE config_lock is held, on a freshly-loaded snapshot — so any
    # lock-respecting concurrent edit lands wholly before (and is seen) or wholly after
    # (and wins, as any later operator action would).
    svc = _svc(tmp_path)
    sid = sorted(svc.stack_web_eligible())[0]
    p = Paths(runtime_root=tmp_path)
    cfgmod.save_stackweb_config(p, sid, port=9000)
    svc._invalidate_config()
    real_walk = type(svc)._stack_webs_candidates
    held = {}

    def probing_walk(self, pages=None):
        try:                                   # the lock must ALREADY be held around us
            with cfgmod.config_lock(p, timeout=0.2):
                held["locked"] = False
        except cfgmod.ConfigLockBusy:
            held["locked"] = True
        return real_walk(self, pages)

    monkeypatch.setattr(type(svc), "_stack_webs_candidates", probing_walk)
    _bulk_spies(svc, monkeypatch)
    r = svc.stack_webs_configure_apply(mode="local", scheme="https",
                                       access_mode="local-open-remote-auth", cidrs=[])
    assert r.ok, r.summary
    assert held.get("locked") is True, "candidate walk ran without the config lock held"
    assert load_config(p).stackweb[sid].port == 9000   # kept port still preserved


def test_bulk_saved_but_gated_apply_stays_truthfully_pending(tmp_path, monkeypatch):
    # Firewall-gated activation: the save SUCCEEDED (intent persisted), the apply did not — the
    # result must say so and the desired settings must remain pending, never rolled back.
    svc = _svc(tmp_path)
    saves, applies = _bulk_spies(svc, monkeypatch, apply_ok=False)
    r = svc.stack_webs_configure_apply(mode="local", scheme="https",
                                       access_mode="local-open-remote-auth", cidrs=[])
    assert not r.ok and r.data.get("firewall_gate") == "pending"
    assert len(saves) == 1 and len(applies) == 1
    after = load_config(Paths(runtime_root=tmp_path)).stackweb
    assert all(c.mode == "local" for c in after.values()) and after   # intent persisted


def test_webserver_panel_renders_both_webgui_subpanels(tmp_path, web):
    c, _svc_ = _app(web, tmp_path)
    doc = parse(c.get("/stacks").get_data(as_text=True))
    assert "LHPC Webserver" in doc.text and "Web Proxies All Stacks" in doc.text
    assert "Apply to all stack web proxies" in doc.text
    # target-policy form: the bulk form carries NO port input
    bulk = doc.within(doc.by_id("ws-stackwebs"))
    assert not _controls(bulk, "port")
    for field in ("mode", "scheme", "access_mode", "cidrs", "confirm_phrase"):
        assert _controls(bulk, field), field


@pytest.mark.no_default_hardware
def test_the_bulk_form_without_a_stack_web_says_no_enabled_radio_can_run_one(tmp_path, web):
    # the list is every stack with a web UI on the hardware list's enabled radios, not the installed stacks
    c, _svc_ = _app(web, tmp_path)
    doc = parse(c.get("/stacks").get_data(as_text=True))
    bulk = doc.within(doc.by_id("ws-stackwebs"))
    assert bulk.find("p", class_="muted")[-1].text == (
        "No enabled radio in the hardware list can run a stack with a web UI.")
    assert not bulk.find("form")


def test_a_refused_bulk_policy_is_one_banner_at_its_form_one_line_per_page(tmp_path, web, csrf):
    c, svc = _app(web, tmp_path)
    pages = sorted(svc.stack_web_eligible())
    r = c.post("/webserver/stacks", data={"_csrf": csrf(c), "mode": "lan", "scheme": "https",
                                          "access_mode": "local-open-remote-auth"})   # lan without a CIDR
    assert r.status_code == 302
    page = c.get("/stacks")                     # not the redirect's ?wsg=1: the results alone must open the form
    assert page.status_code == 200
    doc = parse(page.get_data(as_text=True))
    assert doc.by_id("ws-stackwebs").has_attr("open")                # visible without JS
    bulk = doc                                   # F28: the banner directly under its Apply row, inside the block
    [form] = [f for f in doc.find("form") if f["action"] == "/webserver/stacks"]
    [banner] = [b for b in doc.find("div", class_="panel-result") if b.index == form.end + 1]
    assert "depnote-bad" in banner.classes
    assert "unmet requirement(s):" in bulk.within(banner).find("strong", class_="bnr-title")[0].text
    named = {li.text.strip().lstrip("- ").split(":")[0] for li in bulk.within(banner).find("li")}
    assert named == set(pages)                                       # one line per refused page
    assert doc.find("p", class_="flash") == []                       # nothing of it at the top
    assert not load_config(Paths(runtime_root=tmp_path)).stackweb   # nothing was saved
    assert r.headers["Location"].endswith("#ws-stackwebs")           # the redirect lands on the form


def test_bulk_route_requires_csrf_and_maps_the_phrase(tmp_path, monkeypatch, web, csrf):
    c, svc = _app(web, tmp_path)
    seen = {}
    from lhpc.core.service_base import ActionResult
    monkeypatch.setattr(type(svc), "stack_webs_configure_apply",
                        lambda self, **kw: seen.update(kw) or ActionResult(True, "ok"))
    with c as client:
        assert client.post("/webserver/stacks", data={}).status_code == 400   # no CSRF
        tok = csrf(client)
        resp = client.post("/webserver/stacks", data={
            "_csrf": tok, "mode": "lan", "scheme": "https",
            "access_mode": "local-open-remote-auth", "cidrs": "192.168.0.0/24",
            "confirm_phrase": "enable-remote-danger"})
        assert resp.status_code == 302 and "wsg=1" in resp.headers["Location"]
    assert seen["mode"] == "lan" and seen["cidrs"] == ["192.168.0.0/24"]
    assert seen["confirm"] is True and seen["confirm_public"] is True


# ---- the Password section shows the stored password (safely) ----------------------------

def _pw_file(tmp_path, text=b"s3cret-shown-here\n", mode=0o600):
    f = tmp_path / "state" / "r1" / "graywolf" / "graywolf-admin.txt"      # K6: graywolf@r1's own (the first radio)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_bytes(text)
    f.chmod(mode)
    return f


def test_password_section_shows_the_stored_value_and_an_edit_command(tmp_path, web):
    """The stack page shows the stored web-UI password itself (an authenticated page; product
    decision) with a copy button, plus `nano <path>` to edit the file — never a `cat`."""
    svc = _svc(tmp_path)
    assert svc.ui_credentials("kiss") == {}          # only declared where it applies
    creds = svc.ui_credentials("graywolf")
    assert creds["user"] == "admin" and creds["exists"] is False and creds["value"] is None
    assert creds["edit_command"] == "" and "command" not in creds
    f = _pw_file(tmp_path)
    creds = svc.ui_credentials("graywolf")
    assert creds["value"] == "s3cret-shown-here" and creds["exists"] is True
    assert creds["edit_command"] == f"nano {f}" and creds["reason"] == ""
    body = web(service_factory=lambda: svc).get("/stacks?open=graywolf").get_data(as_text=True)
    doc = parse(body)
    section = doc.by_id("stack-password-graywolf")
    assert section is not None and any(s.text == "Password" for s in doc.within(section).find("summary"))
    # MASKED on screen by CSS; the eye (the reveal script's `data-reveal` hook) unmasks it so the
    # value becomes selectable text, and the copy button reads the element's real text either way.
    box = doc.by_id("uipw-graywolf")
    assert box.tag == "pre" and box.has_class("masked") and box.text == "s3cret-shown-here"
    [eye] = doc.find("button", **{"data-reveal": "uipw-graywolf"})
    assert eye["aria-label"] == "Show the password" and not eye.has_attr("hidden")
    [copy] = doc.find("button", **{"data-copy": "uipw-graywolf"})
    assert copy.text.split()[-1] == "copy" and "password" in copy["title"].lower() and f"nano {f}" in body
    assert "cat " + str(f) not in body and "not shown" not in body and "on purpose" not in body
    assert body.count("s3cret-shown-here") == 1          # the value appears ONLY in the secretbox


def test_password_section_states_absent_lax_malformed_and_unreadable_without_a_value(tmp_path, web):
    svc = _svc(tmp_path)
    c = web(service_factory=lambda: svc)
    body = c.get("/stacks?open=graywolf").get_data(as_text=True)
    assert "Password not created yet" in body and "start the stack first" in body
    assert "uipwedit-graywolf" not in body                # no edit box for an absent file
    # readable by others -> reason, no value
    _pw_file(tmp_path, mode=0o644)
    creds = svc.ui_credentials("graywolf")
    assert creds["value"] is None and "readable by others" in creds["reason"] and "chmod 600" in creds["reason"]
    body = c.get("/stacks?open=graywolf").get_data(as_text=True)
    assert "chmod 600" in body and "s3cret-shown-here" not in body
    # empty -> malformed
    _pw_file(tmp_path, text=b"\n\n")
    assert svc.ui_credentials("graywolf")["value"] is None
    assert "no usable password" in svc.ui_credentials("graywolf")["reason"]
    # not UTF-8 -> reason
    _pw_file(tmp_path, text=b"\xff\xfe\x00bad\n")
    assert svc.ui_credentials("graywolf")["value"] is None
    assert "UTF-8" in svc.ui_credentials("graywolf")["reason"]
    # oversize -> unreadable (bounded read), never a truncated value
    _pw_file(tmp_path, text=b"x" * 5000 + b"\n")
    creds = svc.ui_credentials("graywolf")
    assert creds["value"] is None and "could not be read" in creds["reason"]
    # a symlinked leaf is never followed
    f = _pw_file(tmp_path)
    real = tmp_path / "elsewhere.txt"
    real.write_text("linked-secret\n"); real.chmod(0o600)
    f.unlink(); f.symlink_to(real)
    creds = svc.ui_credentials("graywolf")
    assert creds["value"] is None and "not a regular file" in creds["reason"]
    body = c.get("/stacks?open=graywolf").get_data(as_text=True)
    assert "linked-secret" not in body and str(real) not in body


def test_a_stored_password_never_reaches_the_json_apis_or_flashes(tmp_path, web):
    svc = _svc(tmp_path)
    _pw_file(tmp_path, text=b"ONLY-IN-THE-PRE\n")
    c = web(service_factory=lambda: svc)
    page = c.get("/stacks?open=graywolf").get_data(as_text=True)
    assert page.count("ONLY-IN-THE-PRE") == 1 and parse(page).by_id("uipw-graywolf").text == "ONLY-IN-THE-PRE"
    for api in ("/api/tasks", "/api/dash-signature", "/api/system"):
        r = c.get(api)
        assert "ONLY-IN-THE-PRE" not in r.get_data(as_text=True), api
    assert "ONLY-IN-THE-PRE" not in c.get("/").get_data(as_text=True)     # the dashboard never
    assert "ONLY-IN-THE-PRE" not in str(svc.running_tasks())


def test_a_saved_disable_keeps_the_live_proxy_visible_until_apply(tmp_path, web):
    # A saved Disable takes effect at Apply. Until then nginx still serves the APPLIED proxy, so
    # the panel, the dashboard and the exposure warnings must describe that live socket (as a
    # pending disable), never hide an off-loopback listener behind the saved intent.
    import os
    from lhpc.core import runtime_fs
    paths = Paths(runtime_root=tmp_path)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    boot = ControllerService(system=FakeSystem().system, paths=paths)
    assert boot.webserver_init(dns_sans=["pi.local"]).ok
    assert boot.stack_web_configure("meshtastic@r1", mode="lan", port=8445, scheme="https",
                             access_mode="no-auth", cidrs=["192.168.0.0/24"],
                             confirm=True, confirm_public=True).ok
    runtime_fs.mkdir(paths, "state", "run")
    runtime_fs.write_marker(paths, paths.under(*webserver.NGINX_PID), str(os.getpid()))
    staged, live = (str(paths.under(*webserver.NGINX_CONF_STAGED)),
                    str(paths.under(*webserver.NGINX_CONF)))
    fake = FakeSystem(
        commands={("nginx", "-v"): CR(0, "", "nginx/1.24"),
                  ("nginx", "-t", "-c", staged): CR(0, "", "ok"),
                  ("nginx", "-s", "reload", "-c", live): CR(0, "", "")},
        cmdlines_data={70: ["/opt/meshtasticd", "-c", "meshtasticd.yaml"]},
        listeners=[Listener("ipv4", "127.0.0.1", 8443, 1),
                   Listener("ipv4", "0.0.0.0", 8445, 2),      # the APPLIED proxy, still up
                   Listener("ipv4", "127.0.0.1", 9443, 3)])
    svc = ControllerService(system=fake.system, paths=paths)
    assert svc.webserver_apply().ok

    # Save the Disable — no Apply. The 8445 socket is still served.
    assert svc.stack_web_configure("meshtastic@r1", port=0, confirm=True).ok
    v = svc.stack_web_view("meshtastic@r1")
    assert v["cfg"].enabled is False                           # desired, for the Settings form
    assert v["live_port"] == 8445 and v["listen_scope"] == "exposed"
    assert v["pending"] is True and v["pending_disable"] is True
    assert v["posture"] is not None and v["urls"]              # still reachable — say so
    assert any(w["level"] == "danger" and "no login" in w["text"]
               for w in v["warnings"]), v["warnings"]           # the APPLIED policy is judged

    row = next(r for r in svc.dashboard_webservers()
               if r["kind"] == "stack" and r["sid"] == "meshtastic")
    assert row["enabled"] is False and row["live"] is True and row["pending_disable"] is True
    assert row["port"] == 8445 and row["posture"] is not None

    client = web(service_factory=lambda: svc)
    body = client.get("/", headers={"Host": "127.0.0.1"}).get_data(as_text=True)
    assert "127.0.0.1:8445" in body and "disable pending" in body
    panel = parse(client.get("/stacks?open=meshtastic",
                             headers={"Host": "127.0.0.1"}).get_data(as_text=True))
    assert "disable pending" in panel.text
    assert "Currently listening on port 8445 on all interfaces" in panel.text
    header = panel.within(panel.by_id("stack-webserver-meshtastic@r1")).find("summary")[0]
    assert "not proxied" not in header.text


def _seed_policy(svc, paths, **fields):
    """Persist one stack-web policy on EVERY eligible page straight into the config store —
    `stack_web_configure` would run the confirmation ladder and the port planning, which is not
    what these tests seed. `_invalidate_config` drops the service's cached config so its next
    read sees the files."""
    for sid in sorted(svc.stack_web_eligible()):
        cfgmod.save_stackweb_config(paths, sid, port=0, **fields)
    svc._invalidate_config()


def _controls(scope, name):
    """The form controls named `name` inside `scope`, whatever their tag."""
    return (scope.find("input", name=name) + scope.find("select", name=name)
            + scope.find("textarea", name=name))


def test_bulk_refuses_an_unset_field_instead_of_defaulting_to_local(tmp_path, monkeypatch):
    """The trap this closes, reported from a real box: the operator opened Stacks Web Proxies to
    EXPOSE everything, filled in the CIDRs and the confirm phrase, and left the Access select
    where the form opened it. The form did not preselect the saved policy, so its first option
    (`local`) won and one submit took every already-exposed page back to loopback — silently,
    reported as success. An unset field is now a refusal, and nothing is written."""
    svc = _svc(tmp_path)
    paths = Paths(runtime_root=tmp_path)
    _seed_policy(svc, paths, mode="lan", scheme="https", access_mode="local-open-remote-auth",
                 allowed_cidrs=["192.168.0.0/24"])
    before = {s: c.mode for s, c in load_config(paths).stackweb.items()}
    saves, applies = _bulk_spies(svc, monkeypatch)
    r = svc.stack_webs_configure_apply(mode="", scheme="https",
                                       access_mode="local-open-remote-auth",
                                       cidrs=["192.168.0.0/24"], confirm=True)
    assert not r.ok and r.data.get("reason") == "invalid-choice" and r.data.get("field") == "mode"
    assert not saves and not applies, "a refused bulk writes nothing and reloads nothing"
    assert {s: c.mode for s, c in load_config(paths).stackweb.items()} == before


def test_the_bulk_form_preselects_the_policy_the_pages_share(tmp_path, web):
    """Like the per-stack panel and the console's own form. A form that always opens on the
    first option is how the downgrade above happened. The overview reports the shared policy,
    and the rendered bulk form (scoped: three selects on /stacks share `name="mode"`)
    preselects exactly that."""
    svc = _svc(tmp_path)
    paths = Paths(runtime_root=tmp_path)
    eligible = sorted(svc.stack_web_eligible())
    _seed_policy(svc, paths, mode="lan", scheme="https", access_mode="auth-everywhere",
                 allowed_cidrs=["192.168.7.0/24"])
    cur = svc.stack_webs_overview()["current"]
    assert cur == {"mode": "lan", "scheme": "https", "access_mode": "auth-everywhere",
                   "cidrs": "192.168.7.0/24", "each": " ".join(["192.168.7.0/24"] * len(eligible))}
    c = web(service_factory=lambda: svc)

    def bulk_form():
        doc = parse(c.get("/stacks").get_data(as_text=True))
        return doc.within(doc.by_id("ws-stackwebs"))

    form = bulk_form()
    assert (form.field_default("mode"), form.field_default("scheme"),
            form.field_default("access_mode")) == ("lan", "https", "auth-everywhere")
    # One page differs -> no honest common value; the form must ask rather than pick.
    cfgmod.save_stackweb_config(paths, eligible[0], mode="local", port=0, scheme="https",
                                access_mode="auth-everywhere", allowed_cidrs=["192.168.7.0/24"])
    svc._invalidate_config()
    assert svc.stack_webs_overview()["current"]["mode"] == ""
    assert svc.stack_webs_overview()["current"]["scheme"] == "https"    # still shared
    form = bulk_form()
    assert form.field_default("mode") == "" and form.field_default("scheme") == "https"


def test_the_bulk_route_does_not_default_a_missing_select(tmp_path, web, csrf):
    """The ROUTE, not just the service: a POST that carries no `mode` (a select the operator
    never touched, a form rendered before this fix, a hand-made request) must be refused. The
    handler used to substitute `local`, which is how one submit un-exposed every page."""
    c, svc = _app(web, tmp_path)
    paths = Paths(runtime_root=tmp_path)
    _seed_policy(svc, paths, mode="lan", scheme="https", access_mode="local-open-remote-auth",
                 allowed_cidrs=["192.168.0.0/24"])
    tok = csrf(c)
    r = c.post("/webserver/stacks", data={"_csrf": tok, "scheme": "https",
                                          "access_mode": "local-open-remote-auth",
                                          "cidrs": "192.168.0.0/24",
                                          "confirm_phrase": "enable-remote"})
    assert r.status_code in (302, 303)
    assert {c.mode for c in load_config(paths).stackweb.values()} == {"lan"}, \
        "a submit without Access must leave every page's mode alone"


# ===== the Home box per running instance: links name the radio, one line per effective listener =====
#
# PLAN-UI-v5 K2 (U3). meshcom runs under QEMU on r1 and r2 (both 433); its web UI :18083 is a proxied page AND a no-auth
# raw listener, so the box had two lines for one socket (the Zero, INVENTORY-v3 §9: "MeshCom (QEMU) @r1" and
# "MeshCom (QEMU) (r1)", the second linking to an anchor no element carries).

def _meshcom_box(tmp_path, monkeypatch, listeners, run=("r1",), state="RUNNING"):
    """meshcom on r1 and r2, RUNNING on the radios `run` (None: an unknown running set), with the live sockets.
    `state`: every meshcom component's run state (STOPPED: the stack is not started)."""
    from lhpc.core import instances
    from lhpc.core.model import RunState
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _svc(tmp_path, listeners)
    insts = None if run is None else [instances.parse_target(svc, f"meshcom@{r}", "start")[1] for r in run]
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if ss.stack.id == "meshcom":
            for cs in ss.components.values():
                cs.run_state = RunState[state]
    monkeypatch.setattr(type(svc), "build_snapshot", lambda self, *a, **k: snap)
    monkeypatch.setattr(instances, "running_insts", lambda s, sid: insts if sid == "meshcom" else None)
    return svc


def _mc_listener(ip, inode=1):
    return {"family": "ipv4", "ip": ip, "port": 18083, "inode": inode}


def _held_by_another_program(monkeypatch, *inodes):
    """The sockets `inodes` belong to a process that matches no LHPC component."""
    monkeypatch.setattr(FakeSystem, "socket_owners", lambda self, budget_s: {i: {777} for i in inodes})
    monkeypatch.setattr(FakeSystem, "cmdlines", lambda self: {777: ["/usr/bin/other-service"]})


def _box_lines(c):
    """(name, its href, the line's element) of every Home Webserver box line but the console's."""
    r = c.get("/")
    assert r.status_code == 200
    doc = parse(r.get_data(as_text=True))
    box = doc.within(doc.by_id("wsbox"))
    out = []
    for line in box.find("div", class_="wsline"):
        names = box.within(line).find("a", class_="wsname")
        if names and names[0].text.strip() not in ("LHPC", "Firewall"):
            out.append((names[0].text.strip(), names[0]["href"], line))
    return doc, box, out


def test_home_lists_the_pages_of_running_instances_only_and_each_link_names_its_radio(tmp_path, monkeypatch, web):
    # red on 6b82239a: r2's page line shows while only r1 runs, no link carries the radio, the raw line reads "(r1)"
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1")])
    c = web(service_factory=lambda: svc)
    _doc, _box, lines = _box_lines(c)
    assert [(n, h) for n, h, _l in lines] == [("MeshCom (QEMU) @r1", "/stacks?open=meshcom&radio=r1#stack-webserver-meshcom@r1")]
    # the link renders r1's panel on the Stacks page, server-side (no JS); r2's is not shown there (the switcher's)
    page = c.get(lines[0][1].split("#")[0])
    assert page.status_code == 200
    doc = parse(page.get_data(as_text=True))
    assert doc.by_id("stack-webserver-meshcom@r1") is not None and doc.by_id("stack-webserver-meshcom@r2") is None


def test_one_line_per_listener_keeps_the_address_link_exposure_warning_and_logs_of_both_rows(tmp_path, monkeypatch, web):
    # one public socket :18083 of meshcom@r1, with a bind allow-list control (log link) and a pending restart
    from lhpc.core.services import ControllerService as CS
    monkeypatch.setattr(CS, "_bind_exposure", lambda self, sid, comp, inst=None: ("bad", "public", True))
    monkeypatch.setattr(CS, "restart_required", lambda self, sid: {"meshcom-qemu": "kiss_bind"})
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("0.0.0.0")])
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    [(name, href, line)] = lines                                       # red on 6b82239a: two lines
    assert (name, href) == ("MeshCom (QEMU) @r1", "/stacks?open=meshcom&radio=r1#stack-webserver-meshcom@r1")
    one = box.within(line)
    assert [a["href"] for a in one.find("a", class_="iface-web")] == ["http://localhost:18083"]   # the direct link
    [addr] = one.find("span", class_="wsaddr")                         # the raw verdict: address + exposure class
    assert addr.text.strip() == "localhost:18083 · public · firewall not verified" and "pill-bad" in addr.classes
    assert "restart pending" in line.text                              # the warning
    assert [a["href"] for a in one.find("a", class_="logslink")] == ["/logs/meshcom-qemu"]   # the log action
    # the merged raw row still decides the box's colour (one line on screen, not one listener less)
    assert svc.security_pill(svc.dashboard_webservers())["level"] == "bad"


def test_one_port_on_two_bind_addresses_stays_two_lines_and_the_public_one_is_red(tmp_path, monkeypatch, web):
    # a loopback AND a LAN socket on :18083: two effective listeners, never one line; the raw verdict stays public
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1"), _mc_listener("192.168.1.5", 2)])
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    assert [n for n, _h, _l in lines] == ["MeshCom (QEMU) @r1", "MeshCom (QEMU) @r1"]
    [raw] = [line for _n, _h, line in lines if box.within(line).find("span", class_="wsaddr")]
    [addr] = box.within(raw).find("span", class_="wsaddr")
    assert addr.text.strip() == "localhost:18083 · public · firewall not verified" and "pill-bad" in addr.classes


def test_an_unverified_listener_is_never_merged(tmp_path, monkeypatch, web):
    from lhpc.core.services import ControllerService as CS
    real = CS._endpoint_live_port        # only running meshcom@r1's port is unverified (a not-running one has no pids)
    monkeypatch.setattr(CS, "_endpoint_live_port", lambda self, comp, ep, pids, get_argvs: (18083, False)
                        if (comp.id, ep.address[-6:]) == ("meshcom-qemu", ":18083") else real(self, comp, ep, pids, get_argvs))
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1")])
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    assert [n for n, _h, _l in lines] == ["MeshCom (QEMU) @r1", "MeshCom (QEMU) @r1"]
    assert any(":18083 · port unverified" in line.text for _n, _h, line in lines)


def test_an_unknown_sets_fallback_row_equal_to_a_verified_row_is_one_line(tmp_path, monkeypatch, web):
    # an unknown running set: the radio-less fallback reads the same public :18083 as r1's own row (same address, port,
    # verdict) -> one line, r1's; the pages keep the rule before K2 (every page of the started stack). The fallback only
    # adds: it never stands for the verified row (G2-UIU3-R3)
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("0.0.0.0")], run=None)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    raw = [(n, line) for n, _h, line in lines if box.within(line).find("span", class_="wsaddr")]
    [(name, line)] = raw
    assert name == "MeshCom (QEMU) @r1"
    [addr] = box.within(line).find("span", class_="wsaddr")
    assert addr.text.strip() == "localhost:18083 · public · firewall not verified" and "pill-bad" in addr.classes
    assert sorted(n for n, _h, _l in lines) == ["MeshCom (QEMU) @r1", "MeshCom (QEMU) @r2"]


# Two SPI boards on 868 (Reticulum runs on 868 only): r1 and r2, as radios_fixture's R1/R2 are on 433.
RETI_868 = (radios.Radio("r1", "a", "uputronics", "868", ce="ce0"), radios.Radio("r2", "b", "uputronics", "868", ce="ce1"))


def _kiss_box(tmp_path, monkeypatch, listeners, run, state, pids=(), sid="kiss"):
    """Stack `sid` (kiss) with each of its components in `state` and the running set `run` (None: unknown), the live
    sockets, and `pids` for each component with no readable argv."""
    from lhpc.core import instances
    from lhpc.core.model import RunState
    svc = _svc(tmp_path, listeners)
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if ss.stack.id == sid:
            for cs in ss.components.values():
                cs.run_state, cs.pids = RunState[state], list(pids)
    monkeypatch.setattr(type(svc), "build_snapshot", lambda self, *a, **k: snap)
    monkeypatch.setattr(instances, "running_insts", lambda s, i: run if i == sid else None)
    monkeypatch.setattr(svc._system.procfs, "cmdlines", lambda: {})
    return svc


@pytest.mark.no_default_hardware
def test_a_radio_less_fallback_never_stands_for_an_observed_radios_line(tmp_path, monkeypatch, web):
    # G2-UIU3-R3 (second read v7 M2): no hardware list, kiss started, its running set unknown; r1's :8001 and r2's
    # :8134 listen on every address. Each is its own radio's line: the radio-less fallback never takes r1's.
    # red on bbeb87a3: :8001 is the line "LoRaHAM KISS TNC" with no radio
    svc = _kiss_box(tmp_path, monkeypatch, [_public(8001), _public(8134, 2)], run=None, state="RUNNING")
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    got = {n: [a.text.strip() for a in box.within(line).find("span", class_="wsaddr")]
           for n, _h, line in lines if n.startswith("LoRaHAM KISS")}
    assert got == {"LoRaHAM KISS TNC @r1": ["localhost:8001 · public · firewall not verified"],
                   "LoRaHAM KISS TNC @r2": ["localhost:8134 · public · firewall not verified"]}, got

def _public(port, inode=1):
    return {"family": "ipv4", "ip": "0.0.0.0", "port": port, "inode": inode}


def test_an_unresolved_fallback_row_never_hides_a_verified_public_listener(tmp_path, monkeypatch, web):
    # G2-UIU3-R3 B1: kiss is started, its running set unknown, a kiss process (pid 101) with no readable argv. r1's own
    # :8001 is verified public; the radio-less fallback for pid 101 reads :8001 unverified. Both stay: the fallback
    # only adds. red on d40902c3: r1's verified row went for the fallback's port, only "port unverified" and "review"
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _kiss_box(tmp_path, monkeypatch, [_public(8001)], run=None, state="RUNNING", pids=(101,))
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    by_name = {n: (h, line) for n, h, line in lines}
    [addr] = box.within(by_name["LoRaHAM KISS TNC @r1"][1]).find("span", class_="wsaddr")
    assert addr.text.strip() == "localhost:8001 · public · firewall not verified" and "pill-bad" in addr.classes
    href, line = by_name["LoRaHAM KISS TNC"]                           # the fallback: no radio, the stack's Settings
    assert href == "/stacks?open=kiss&cfg=kiss#stack-settings-kiss" and ":8001 · port unverified" in line.text
    assert _box_pill(box) == "exposed"
    assert svc.security_pill(svc.dashboard_webservers())["level"] == "bad"     # the status, not only the box


def _is_grey(pill):
    """Grey, as the "offline" pill is, and not yellow."""
    return {"pill-off", "pill-warn"} & pill.classes == {"pill-off"}


def _r2_public_proxy(svc):
    """meshcom@r2's page behind an enabled public proxy on :8578."""
    assert svc.stack_web_configure("meshcom@r2", mode="public", port=8578, cidrs=["0.0.0.0/0"],
                                   confirm=True, confirm_public=True).ok


def _box_pill(box):
    """The text of the Home Webserver box's security pill, in the box's summary: a button when it isn't green."""
    summary = box.within(box.find("summary")[0])
    return (summary.find("button", class_="hintpill") or summary.find("span", class_="pill"))[0].text.strip()


_R2_PROXY = {"family": "ipv4", "ip": "0.0.0.0", "port": 8578, "inode": 3}


def test_a_stopped_instance_whose_proxy_still_listens_keeps_its_line_marked_instance_stopped(tmp_path, monkeypatch, web):
    # G2-PRELAND7B10 §UI-U3: r2's app is stopped, its public proxy :8578 still listens -> its line stays and says so
    # red on beab3100: the r2 line is absent (the running filter drops it)
    proxy = {"family": "ipv4", "ip": "0.0.0.0", "port": 8578, "inode": 3}
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1"), proxy])
    _r2_public_proxy(svc)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    by_name = {n: (h, line) for n, h, line in lines}
    assert "MeshCom (QEMU) @r1" in by_name                             # anchor: the running instance's line
    href, line = by_name["MeshCom (QEMU) @r2"]
    assert href == "/stacks?open=meshcom&radio=r2#stack-webserver-meshcom@r2"     # the link names its radio
    one = box.within(line)
    [stopped] = one.find("span", class_="pill", **{"data-state": "instance-stopped"})
    assert stopped.text.strip() == "stopped" and _is_grey(stopped)
    assert one.find("span", class_="pill")[0] is stopped               # right after the name, as in a row without a listener
    assert [a["href"] for a in one.find("a", class_="wsurl")] == ["https://localhost:8578"]   # the live proxy address
    # the r1 line of the running instance carries no stopped pill
    assert not box.within(by_name["MeshCom (QEMU) @r1"][1]).find("span", **{"data-state": "instance-stopped"})
    assert _box_pill(box) == "exposed"                                 # the live public proxy decides the box's pill


def test_a_stopped_instances_disable_pending_proxy_keeps_its_line_and_the_box_pill(tmp_path, monkeypatch, web):
    # SECOND-READ-CODE-UI-U3-DELTA-v1 M1: a saved Disable over an applied public :8578, r2 stopped, nginx still serves it
    from lhpc.core import webserver as ws
    from types import SimpleNamespace
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1"), _R2_PROXY])
    _r2_public_proxy(svc)
    cfg = load_config(svc._paths)
    applied = ws.applied_snapshot_of(cfg.webserver, [SimpleNamespace(swc=cfg.stackweb["meshcom@r2"])])
    monkeypatch.setattr(ws, "read_applied", lambda paths: applied)    # the Apply that made :8578 live
    assert svc.stack_web_configure("meshcom@r2", port=0, confirm=True).ok          # the Disable, saved, no Apply
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    [r2] = [line for n, _h, line in lines if n == "MeshCom (QEMU) @r2"]
    pills = {p.text.strip(): p for p in box.within(r2).find("span", class_="pill")}
    assert _is_grey(pills["stopped"]) and "pill-warn" in pills["disable pending"].classes
    assert _box_pill(box) == "review"           # the applied policy (public, authenticated) still served: never "secure"


def test_a_stopped_instance_whose_direct_web_ui_still_listens_keeps_its_line_marked_instance_stopped(tmp_path, monkeypatch, web):
    # not proxied: r2's own upstream :18216 (18083 + 133) still listens while the instance is not running
    # red on beab3100: the r2 line is absent
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1"), _mc_listener("127.0.0.1", 4) | {"port": 18216}])
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    r2 = [line for n, _h, line in lines if n == "MeshCom (QEMU) @r2"]
    assert [box.within(line).find("span", **{"data-state": "instance-stopped"}) != [] for line in r2] == [True]
    assert "MeshCom (QEMU) @r1" in [n for n, _h, _l in lines]


@pytest.mark.parametrize("ips", [("0.0.0.0",), ("127.0.0.1", "192.168.1.5")], ids=["one-line", "two-lines"])
def test_another_programs_listener_on_a_pages_port_gets_no_link(tmp_path, monkeypatch, web, ips):
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener(ip, n) for n, ip in enumerate(ips, 1)])
    _doc, box, _lines = _box_lines(web(service_factory=lambda: svc))
    assert box.find("a", class_="iface-web")                           # LHPC's own, or not known: the page's address
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener(ip, n) for n, ip in enumerate(ips, 1)])
    _held_by_another_program(monkeypatch, 1, 2)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    assert box.find("a", class_="iface-web") == []
    page = box.within(lines[0][2])
    assert [(a.text.strip(), a["href"]) for a in page.find("a", class_="wsurl")] == [("not proxied", lines[0][1])]
    assert ["held by another process" in a.text for a in box.find("span", class_="wsaddr")] == [True]


def test_a_stopped_instances_page_does_not_listen_when_another_program_has_its_port(tmp_path, monkeypatch, web):
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1"), _mc_listener("127.0.0.1", 4) | {"port": 18216}])
    _held_by_another_program(monkeypatch, 4)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    [r2] = [line for n, _h, line in lines if n == "MeshCom (QEMU) @r2"]
    [pill] = box.within(r2).find("span", **{"data-state": "instance-stopped"})
    assert "listens" not in pill["title"]
    assert box.within(r2).find("a", class_="iface-web") == []


@pytest.mark.parametrize("held", [False, True], ids=["own-or-not-known", "another-program"])
def test_the_page_of_a_disabled_radio_is_served_only_while_its_port_is_not_another_programs(tmp_path, monkeypatch, web, held):
    import dataclasses
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1"), _mc_listener("127.0.0.1", 4) | {"port": 18216}])
    radios_fixture.write(tmp_path, (radios_fixture.R1, dataclasses.replace(radios_fixture.R2, enabled=False)))
    if held:
        _held_by_another_program(monkeypatch, 4)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    [r2] = [line for n, _h, line in lines if n == "MeshCom (QEMU) @r2"]
    [pill] = box.within(r2).find("span", **{"data-state": "radio-off"})
    assert "disabled" in pill.text
    assert ("still listens" in pill["title"]) == (not held)


def test_a_stopped_instance_with_nothing_listening_stays_off_home(tmp_path, monkeypatch, web):
    # the K2 filter holds: an enabled proxy of a stopped instance whose socket is down has no line
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1")])
    _r2_public_proxy(svc)
    _doc, _box, lines = _box_lines(web(service_factory=lambda: svc))
    assert [n for n, _h, _l in lines] == ["MeshCom (QEMU) @r1"]


def test_a_stopped_stacks_live_public_proxy_keeps_its_line_and_the_box_pill_is_not_secure(tmp_path, monkeypatch, web):
    # SECOND-READ-CODE-UI-U3-DELTA-v1 N1: meshcom is not started, r2's public proxy :8578 still listens; nothing else of
    # meshcom listens. red on 7ddf7323: no meshcom line at all and the pill reads "secure"
    svc = _meshcom_box(tmp_path, monkeypatch, [_R2_PROXY], run=None, state="STOPPED")
    _r2_public_proxy(svc)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    assert [n for n, _h, _l in lines] == ["MeshCom (QEMU) @r2"]        # only what still listens (no absent raw rows)
    assert box.within(lines[0][2]).find("span", **{"data-state": "instance-stopped"})
    assert _box_pill(box) == "exposed"


def test_an_idle_home_page_reads_the_process_table_no_more_often_than_before_n1(tmp_path):
    # SECOND-READ-CODE-UI-U3-DELTA-v2 B1: a stack that is not started needs no running set; the idle box is back to
    # the scan count before N1 (7ddf7323). red on b2a1aa18: running_insts ran for every stack, 28 scans
    from lhpc.core import instances
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _svc(tmp_path)
    from lhpc.core.lifecycle import Lifecycle
    n = {"running_insts": 0, "cmdlines": 0, "verify_owned": 0}
    real_ri, pf = instances.running_insts, svc._system.procfs
    real_cm, real_vo = pf.cmdlines, Lifecycle.verify_owned

    def count(key, fn):
        def counted(*a, **k):
            n[key] += 1
            return fn(*a, **k)
        return counted
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(instances, "running_insts", count("running_insts", real_ri))
        mp.setattr(pf, "cmdlines", count("cmdlines", real_cm))
        mp.setattr(Lifecycle, "verify_owned", count("verify_owned", real_vo))
        rows = svc.dashboard_webservers()
    assert [r["kind"] for r in rows] == ["console"]                   # nothing started, nothing listens
    assert n == {"running_insts": 0, "cmdlines": 10, "verify_owned": 0}   # FIX-PLAN-v2 §2: no record, no check


def test_a_stopped_stacks_one_listener_is_one_line(tmp_path, monkeypatch, web):
    # SECOND-READ-CODE-UI-U3-DELTA-v2 M1 + M2 (N5): meshcom not started, its :18083 still listens on loopback; the
    # raw row of r1 (every instance has one, G2-PRELAND7B10-R2) and r1's page row are one listener -> one line with
    # the raw verdict
    # red on b2a1aa18: two lines
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1")], run=None, state="STOPPED")
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    [(name, _href, line)] = lines
    assert name == "MeshCom (QEMU) @r1"
    one = box.within(line)
    assert one.find("span", **{"data-state": "instance-stopped"})
    [addr] = one.find("span", class_="wsaddr")                         # the loopback raw row, attached to the line
    assert ":18083" in addr.text and "local" in addr.text
    assert _box_pill(box) == "secure"


def test_a_degraded_stack_is_started_and_its_running_instance_is_not_marked_stopped(tmp_path, monkeypatch, web):
    # SECOND-READ-CODE-UI-U3-DELTA-v2 M2 (N7): DEGRADED is running (the `up` states), so r1's line has no stopped pill
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1")], state="DEGRADED")
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    [(name, _href, line)] = lines
    assert name == "MeshCom (QEMU) @r1"
    assert not box.within(line).find("span", **{"data-state": "instance-stopped"})


def test_a_page_line_takes_the_raw_verdict_of_its_own_port_only(tmp_path, monkeypatch, web):
    # SECOND-READ-CODE-UI-U3-DELTA-v3 M1: meshtastic@r1 runs with two raw ports, 4403 and 9443, both on loopback; its
    # page is not proxied, upstream 9443. The page line takes 9443's verdict; 4403 keeps its own line
    from lhpc.core import instances
    from lhpc.core.model import RunState
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "127.0.0.1", "port": 4403, "inode": 1},
                          {"family": "ipv4", "ip": "127.0.0.1", "port": 9443, "inode": 2}])
    insts = [instances.parse_target(svc, "meshtastic@r1", "start")[1]]
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if ss.stack.id == "meshtastic":
            for cs in ss.components.values():
                cs.run_state = RunState.RUNNING
    monkeypatch.setattr(type(svc), "build_snapshot", lambda self, *a, **k: snap)
    monkeypatch.setattr(instances, "running_insts", lambda s, sid: insts if sid == "meshtastic" else None)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))

    def verdicts(line):
        return [a.text.strip().split(" · ")[0].rpartition(":")[2] for a in box.within(line).find("span", class_="wsaddr")]
    page = [line for _n, _h, line in lines if box.within(line).find("a", class_="iface-web")]
    raw = [line for _n, _h, line in lines if not box.within(line).find("a", class_="iface-web")]
    assert [verdicts(line) for line in page] == [["9443"]]            # the page's own listener
    assert [verdicts(line) for line in raw] == [["4403"]]             # the other port keeps its line


@pytest.mark.parametrize("run, state", [(("r1",), "RUNNING"), (None, "RUNNING"), (None, "STOPPED")],
                         ids=["r1-runs", "running-set-unknown", "stack-not-started"])
def test_a_stopped_instances_live_raw_listener_keeps_its_line_and_the_box_pill(tmp_path, monkeypatch, web, run, state):
    # G2-PRELAND7B10-R2 §UI-U3: kiss@r2 does not run (or its running state is unknown), its own :8134 still listens on
    # every address. Every instance's raw listener is in the box before the running state is read. red on 8870459b:
    # no r2 line (rows only for the running set, or one radio-less row at the template's :8001) and the pill "secure"
    from lhpc.core import instances
    from lhpc.core.model import RunState
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 8134, "inode": 1}])
    insts = None if run is None else [instances.parse_target(svc, f"kiss@{r}", "start")[1] for r in run]
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if ss.stack.id == "kiss":
            for cs in ss.components.values():
                cs.run_state = RunState[state]
    monkeypatch.setattr(type(svc), "build_snapshot", lambda self, *a, **k: snap)
    monkeypatch.setattr(instances, "running_insts", lambda s, sid: insts if sid == "kiss" else None)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    [r2] = [line for n, _h, line in lines if n == "LoRaHAM KISS TNC @r2"]
    [addr] = box.within(r2).find("span", class_="wsaddr")
    assert addr.text.strip() == "localhost:8134 · public · firewall not verified" and "pill-bad" in addr.classes
    # the instance state only labels it: stopped where it is known not to run
    assert bool(box.within(r2).find("span", **{"data-state": "instance-stopped"})) == (run is not None or state == "STOPPED")
    assert _box_pill(box) == "exposed"


def test_a_running_instance_on_a_radio_disabled_since_keeps_its_raw_line(tmp_path, monkeypatch, web):
    # the Home box reads the running instances too, not only the radios the hardware list enables now: kiss@r2 still
    # runs after r2 was disabled, its :8134 listens on every address -> its line, not marked stopped
    import dataclasses
    from lhpc.core import instances
    from lhpc.core.model import RunState
    radios_fixture.write(tmp_path, (radios_fixture.R1, dataclasses.replace(radios_fixture.R2, enabled=False)))
    svc = _svc(tmp_path, [{"family": "ipv4", "ip": "0.0.0.0", "port": 8134, "inode": 1}])
    insts = [instances.parse_target(svc, "kiss@r1", "start")[1], instances.copy_of(svc, "kiss", "r2")[0]]
    assert insts[1] is not None and insts[1].rid == "r2"
    snap = svc.build_snapshot()
    for ss in snap.stacks:
        if ss.stack.id == "kiss":
            for cs in ss.components.values():
                cs.run_state = RunState.RUNNING
    monkeypatch.setattr(type(svc), "build_snapshot", lambda self, *a, **k: snap)
    monkeypatch.setattr(instances, "running_insts", lambda s, sid: insts if sid == "kiss" else None)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    [r2] = [line for n, _h, line in lines if n == "LoRaHAM KISS TNC @r2"]
    [addr] = box.within(r2).find("span", class_="wsaddr")
    assert addr.text.strip() == "localhost:8134 · public · firewall not verified" and "pill-bad" in addr.classes
    assert not box.within(r2).find("span", **{"data-state": "instance-stopped"})
    assert _box_pill(box) == "exposed"


@pytest.mark.parametrize("hardware", ["disabled", "r2-disabled", pytest.param("none", marks=pytest.mark.no_default_hardware)])
@pytest.mark.parametrize("state", ["STOPPED", "RUNNING"])
def test_every_residual_listener_of_a_stack_with_no_instance_has_its_own_line(tmp_path, monkeypatch, web, hardware, state):
    # G2-UIU3-R3 B2 (and SECOND-READ-CODE-UI-U3-DELTA-v4 M1): kiss has no instance (every radio disabled or no hardware
    # list at all) or r1 only, r2 disabled; kiss processes left over still listen on r1's :8001 and r2's :8134, both
    # on every address. Each is its own line and the box pill is not "secure". red on d40902c3: one radio-less row read
    # :8001 only (no instance), or r1's row only (r2 disabled): :8134 was lost
    import dataclasses
    if hardware != "none":                                             # r2-disabled: r1 is kiss's one instance
        radios_fixture.write(tmp_path, (radios_fixture.R1 if hardware == "r2-disabled" else dataclasses.replace(
            radios_fixture.R1, enabled=False), dataclasses.replace(radios_fixture.R2, enabled=False)))
    svc = _kiss_box(tmp_path, monkeypatch, [_public(8001), _public(8134, 2)], run=[], state=state)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    got = {n: [a.text.strip() for a in box.within(line).find("span", class_="wsaddr")] for n, _h, line in lines}
    assert got == {"LoRaHAM KISS TNC @r1": ["localhost:8001 · public · firewall not verified"], "LoRaHAM KISS TNC @r2": ["localhost:8134 · public · firewall not verified"]}
    assert _box_pill(box) == "exposed"
    assert svc.security_pill(svc.dashboard_webservers())["level"] == "bad"


@pytest.mark.parametrize("hw,listeners,run,moved,want", [
    ("r1r2", [_public(8134)], [], "r2", [("@r2", "8134")]),                                   # M1
    ("r1r2", [_public(8134), _public(9133, 2)], [], "r2", [("@r2", "8134"), ("@r2", "9133")]),  # M2
    ("r1r2", [_public(8134)], ["r2"], "r2", [("@r2", "8134")]),                               # M3: runs on its old port
    ("r1", [_public(8001)], [], "r1", [("@r1", "8001")]),                                     # M4
    ("off", [_public(8134)], [], "r2", [("@r2", "8134")]),                                    # M5: every radio disabled
    ("removed", [_public(9133)], [], "r2", [("@r2", "9133")]),           # r2 no longer listed, its saved :9133
    ("removed", [_public(8134)], [], "r2", [("@r2", "8134")]),           # r2 no longer listed, its default :8134
], ids=["M1-stopped", "M2-both", "M3-running-old-port", "M4-r1-moved", "M5-all-disabled", "removed-saved-port",
        "removed-default-port"])
def test_every_listener_no_row_explains_has_its_own_line_after_a_port_move(tmp_path, monkeypatch, web, hw, listeners,
                                                                            run, moved, want):
    # G2-UIU3-R3 class (SECOND-READ-CODE-UI-U3-DELTA-v6 B1): kiss@<moved> was saved at 9000 (r1 :9000, r2 :9133); a
    # kiss process left over (or r2 still running since before the move) listens on every address on its old default
    # port, its saved port, or both. Every such port is its own public line of that radio, whatever the radio's history
    # (listed, disabled, no longer listed), and the box pill is not "secure". red on d9436671: the listed radio's saved
    # port replaced its default one (one row per rid), so the default port's leftover had no line and Home read secure
    import dataclasses
    from lhpc.core import commands, instances
    radios_fixture.write(tmp_path, (radios_fixture.R1,) if hw == "r1" else (radios_fixture.R1, radios_fixture.R2))
    svc = _kiss_box(tmp_path, monkeypatch, listeners, run=[commands.Instance(r) for r in run],
                    state="RUNNING" if run else "STOPPED")
    assert svc.save_config_bundle("kiss", values={"kiss_port": "9000"}, inst=instances.copy_of(svc, "kiss", moved)[0]).ok
    if hw in ("off", "removed"):
        radios_fixture.write(tmp_path, (radios_fixture.R1,) if hw == "removed" else tuple(
            dataclasses.replace(r, enabled=False) for r in (radios_fixture.R1, radios_fixture.R2)))
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    got = sorted((n.rpartition(" ")[2], a.text.strip()) for n, _h, line in lines if n.startswith("LoRaHAM KISS TNC")
                 for a in box.within(line).find("span", class_="wsaddr"))
    assert [g for g in got if g[1].endswith("· public · firewall not verified")] == [(r, f"localhost:{p} · public · firewall not verified") for r, p in want], got
    assert _box_pill(box) == "exposed"
    assert svc.security_pill(svc.dashboard_webservers())["level"] == "bad"


def test_a_disabled_radios_listener_at_its_saved_port_has_its_own_line(tmp_path, monkeypatch, web):
    # G2-UIU3-R3 (a disabled radio, saved_insts): kiss@r2 was saved at 9000 and r2 is disabled since; a kiss process
    # left over still listens on r2's saved :9133 on every address. Only r2's own settings name that port (no default
    # port of any radio), so r2 is read although disabled: its own line, the box pill is not "secure"
    import dataclasses
    from lhpc.core import instances
    radios_fixture.write(tmp_path, (radios_fixture.R1, dataclasses.replace(radios_fixture.R2, enabled=False)))
    svc = _kiss_box(tmp_path, monkeypatch, [_public(9133)], run=[], state="STOPPED")
    assert svc.save_config_bundle("kiss", values={"kiss_port": "9000"}, inst=instances.copy_of(svc, "kiss", "r2")[0]).ok
    assert instances.observed_insts(svc.stack("kiss"), {9133}) == []              # no radio's default port
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    got = {n: [a.text.strip() for a in box.within(line).find("span", class_="wsaddr")] for n, _h, line in lines}
    assert got.get("LoRaHAM KISS TNC @r2") == ["localhost:9133 · public · firewall not verified"], got
    assert _box_pill(box) == "exposed"


@pytest.mark.parametrize("runs", ["r1", "r2"])
def test_a_fixed_port_listener_is_one_line_on_the_running_radio(tmp_path, monkeypatch, web, runs):
    # Reticulum's ports are fixed (one set serves whichever radio it runs on): r1 and r2 both read the same sockets
    # :4242 and :8790. Each is one line, the running radio's, never marked stopped and never joined to the other
    # radio's page line; the box pill is "exposed". Both radios on 868: Reticulum runs on 868 only.
    from lhpc.core import commands
    radios_fixture.write(tmp_path, RETI_868)
    svc = _kiss_box(tmp_path, monkeypatch, [_public(4242), _public(8790, 2)], run=[commands.Instance(runs)],
                    state="RUNNING", sid="reticulum")
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    got = sorted((n, [a.text.strip() for a in box.within(line).find("span", class_="wsaddr")],
                  bool(box.within(line).find("span", **{"data-state": "instance-stopped"}))) for n, _h, line in lines if n.startswith("Reticulum"))
    name = f"Reticulum (RNS) @{runs}"
    assert [g for g in got if g[1]] == [(name, ["localhost:4242 · public · firewall not verified"], False),
                                        (name, ["localhost:8790 · public · firewall not verified"], False)]
    assert [g for g in got if not g[1]] == ([] if runs == "r1" else [("Reticulum (RNS) @r1", [], True)])   # r1's page
    assert _box_pill(box) == "exposed"


def test_observed_ports_name_only_radio_ports(tmp_path):
    # The ports a stack with no instance still listens on name a radio only on its own port (base + 133 x (n - 1)):
    # kiss's :8001 is r1, :8267 r3; :8139 (r2's :8134 + 5) and :7999 (below the base) name none
    from lhpc.core import instances
    stack = _svc(tmp_path).stack("kiss")
    assert [i.rid for i in instances.observed_insts(stack, {8001, 8267, 8139, 7999, "x"})] == ["r1", "r3"]
    # r64 is the last radio port (DEC-W348): one step past it names none (SECOND-READ-CODE-UI-U3-DELTA-v6 N2)
    assert [i.rid for i in instances.observed_insts(stack, {8001 + 133 * 63, 8001 + 133 * 64})] == ["r64"]


def test_the_box_lists_radios_in_number_order(tmp_path, monkeypatch, web):
    # SECOND-READ-CODE-UI-U3-DELTA-v6 N1: r2 before r10 (by number, not by text); both kiss leftovers, every radio off
    import dataclasses
    radios_fixture.write(tmp_path, tuple(dataclasses.replace(r, enabled=False) for r in (radios_fixture.R1, radios_fixture.R2)))
    svc = _kiss_box(tmp_path, monkeypatch, [_public(8001 + 133 * 9), _public(8134, 2)], run=[], state="STOPPED")
    _doc, _box, lines = _box_lines(web(service_factory=lambda: svc))
    assert [n for n, _h, _l in lines if n.startswith("LoRaHAM KISS TNC")] == ["LoRaHAM KISS TNC @r2", "LoRaHAM KISS TNC @r10"]


def test_a_radio_moved_to_another_band_keeps_its_saved_port_line(tmp_path, monkeypatch, web):
    # SWEEP-CLASS-UI-U3-LISTENER-v2 H2b: meshcore (868 only) on r2, its companion saved at 5100 (:5233); r2 is now a
    # 433 radio, so no meshcore instance lists it. A meshcore leftover still listens on :5233 on every address: r2's
    # settings file names it, so it is r2's public line. red on d9436671: no line
    from lhpc.core import instances
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2_868))
    svc = _kiss_box(tmp_path, monkeypatch, [_public(5233)], run=[], state="STOPPED", sid="meshcore")
    assert svc.save_config_bundle("meshcore", values={"port": "5100"}, inst=instances.copy_of(svc, "meshcore", "r2")[0]).ok
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    got = [(n.rpartition(" ")[2], a.text.strip()) for n, _h, line in lines for a in box.within(line).find("span", class_="wsaddr")]
    assert ("@r2", "localhost:5233 · public · firewall not verified") in got, got
    assert _box_pill(box) == "exposed"


def test_a_stack_missing_from_the_snapshot_still_shows_what_listens(tmp_path, monkeypatch, web):
    # SWEEP-CLASS-UI-U3-LISTENER-v2 H6: kiss has no snapshot entry; its leftover :8001 still listens on every address.
    # It reads as not started: r1's public line. red on d9436671: the stack was skipped, no line
    import dataclasses
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _kiss_box(tmp_path, monkeypatch, [_public(8001)], run=[], state="STOPPED")
    snap = svc.build_snapshot()
    snap = dataclasses.replace(snap, stacks=[ss for ss in snap.stacks if ss.stack.id != "kiss"])
    monkeypatch.setattr(type(svc), "build_snapshot", lambda self, *a, **k: snap)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    got = [(n, a.text.strip()) for n, _h, line in lines for a in box.within(line).find("span", class_="wsaddr")]
    assert ("LoRaHAM KISS TNC @r1", "localhost:8001 · public · firewall not verified") in got, got
    assert _box_pill(box) == "exposed"


@pytest.mark.parametrize("off,serving", [("disabled", True), ("removed", True), ("on another band", True),
                                         ("disabled", False), ("all-off", True)])
def test_a_page_of_a_radio_no_longer_listed_keeps_its_line_while_nginx_serves_it(tmp_path, monkeypatch, web, off,
                                                                                  serving):
    # SWEEP-CLASS-UI-U3-LISTENER-v2 H5: meshcom@r2's public proxy :8578 is configured; r2 is then disabled (or
    # removed, or moved to another band) in the hardware list, and nginx still serves the page until Apply. Its line
    # stays, says why, and the box pill is not "secure"; once nothing listens, no line. red on d9436671: no r2 line
    import dataclasses
    svc = _meshcom_box(tmp_path, monkeypatch, [_R2_PROXY] if serving else [])
    _r2_public_proxy(svc)
    radios_fixture.write(tmp_path, (dataclasses.replace(radios_fixture.R1, enabled=off != "all-off"),) + (
        () if off == "removed" else (radios_fixture.R2_868,) if off == "on another band"
        else (dataclasses.replace(radios_fixture.R2, enabled=False),)))
    off = "disabled" if off == "all-off" else off                          # every radio off: no page is listed
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    if not serving:
        assert "MeshCom (QEMU) @r2" not in [n for n, _h, _l in lines]
        return
    [line] = [line for n, _h, line in lines if n == "MeshCom (QEMU) @r2"]
    [pill] = box.within(line).find("span", **{"data-state": "radio-off"})
    assert pill.text.strip() == f"radio {off}" and _is_grey(pill)
    assert off in pill["title"] and "until Apply" in pill["title"]
    assert _box_pill(box) == "exposed"


@pytest.mark.parametrize("case,port,rid", [("r2-disabled", 8213, "@r2"), ("r3-unknown", 8346, "@r3")])
def test_a_page_upstream_of_a_radio_with_no_page_left_listening_has_a_line(tmp_path, monkeypatch, web, case, port, rid):
    # SWEEP-CLASS-UI-U3-LISTENER-v2 H5: graywolf's web UI (a page endpoint, not a raw one) still listens on every
    # address for a radio with no page: r2 disabled since (:8213, its line says the radio is disabled), or r3 that
    # no list or file names (:8346, its default port: the evidence row). graywolf is stopped. red on d9436671: no line
    import dataclasses
    radios_fixture.write(tmp_path, (radios_fixture.R1, dataclasses.replace(radios_fixture.R2, enabled=case != "r2-disabled")))
    svc = _kiss_box(tmp_path, monkeypatch, [_public(port)], run=[], state="STOPPED", sid="graywolf")
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    mine = [line for n, _h, line in lines if n.endswith(rid)]
    assert mine, [n for n, _h, _l in lines]
    assert any(box.within(line).find("span", **{"data-state": "radio-off"}) for line in mine) == (case == "r2-disabled")
    assert f":{port}" in " ".join(line.text for line in mine)


def test_a_proxied_pages_public_upstream_has_its_own_line(tmp_path, monkeypatch, web):
    # G2-UIU3-R4 B1: graywolf@r1 runs; its web UI (a page endpoint, not a raw one) listens on every address (:8080)
    # and its page is proxied (an enabled proxy on :8590). The page line shows the proxy alone, so the public
    # upstream is a line of its own, and the box and the security verdict read it. red on 4e64fd56: no :8080 line
    from lhpc.core import commands
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _kiss_box(tmp_path, monkeypatch, [_public(8080), _public(8590, 2)], run=[commands.Instance("r1")],
                    state="RUNNING", sid="graywolf")
    assert svc.stack_web_configure("graywolf@r1", mode="public", port=8590, cidrs=["0.0.0.0/0"], confirm=True,
                                   confirm_public=True).ok
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    addrs = [a.text.strip() for n, _h, line in lines if n.endswith("@r1") for a in box.within(line).find("span", class_="wsaddr")]
    assert addrs == ["localhost:8080 · public · firewall not verified"], [n for n, _h, _l in lines]
    assert _box_pill(box) == "exposed"
    assert svc.security_pill(svc.dashboard_webservers())["level"] == "bad"


def _reticulum_r1_and_a_saved_r2_page(tmp_path, monkeypatch, r1_proxied, listeners, hardware):
    """reticulum (fixed ports: one MeshChat upstream :8790 serves either radio) runs on r1, whose page is proxied on
    :8590 when `r1_proxied`; r2 has its own settings file and no proxy (its page is not proxied), and the hardware
    list is then `hardware` (r2 disabled or removed). The service. Both radios on 868: Reticulum runs on 868 only."""
    from lhpc.core import commands
    radios_fixture.write(tmp_path, RETI_868)
    svc = _kiss_box(tmp_path, monkeypatch, listeners, run=[commands.Instance("r1")], state="RUNNING", sid="reticulum")
    if r1_proxied:
        assert svc.stack_web_configure("reticulum@r1", mode="public", port=8590, cidrs=["0.0.0.0/0"], confirm=True,
                                       confirm_public=True).ok
    (tmp_path / "config" / "stacks").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config" / "stacks" / "reticulum@r2.toml").write_text("")
    radios_fixture.write(tmp_path, hardware)
    return svc


@pytest.mark.parametrize("r1_proxied", [True, False], ids=["r1-proxied", "r1-not-proxied"])
@pytest.mark.parametrize("r2", ["disabled", "removed"])
def test_a_fixed_port_upstream_stays_the_listed_radios_when_another_radios_page_is_off_list(tmp_path, monkeypatch,
                                                                                             web, r1_proxied, r2):
    # G2-UIU3-R5 B1 (a regression of the fixed-port case of c39d6bde): reticulum runs on r1, MeshChat's one upstream
    # :8790 listens on every address, r2 (disabled or removed) keeps its settings, its page not proxied. The upstream is
    # r1's: one line names it, under r1, never under r2; the box reads "exposed". red on 0fb3bf96 (r1 proxied): the
    # :8790 line was r2's, "radio disabled". Both radios on 868: Reticulum runs on 868
    # only.
    import dataclasses
    hardware = RETI_868[:1] + ((dataclasses.replace(RETI_868[1], enabled=False),) if r2 == "disabled" else ())
    svc = _reticulum_r1_and_a_saved_r2_page(tmp_path, monkeypatch, r1_proxied,
                                            [_public(4242), _public(8790, 2), _public(8590, 3)], hardware)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    assert [n for n, _h, line in lines if ":8790" in line.text] == ["Reticulum (RNS) @r1"], [n for n, _h, _l in lines]
    assert not [n for n, _h, _l in lines if n.endswith("@r2")]
    assert _box_pill(box) == "exposed"


def test_two_off_list_pages_on_one_live_upstream_are_one_line(tmp_path, monkeypatch, web):
    # G2-UIU3-R5 N1 (R5): every radio is off, r1 and r2 both keep their reticulum settings, and the one fixed upstream
    # :8790 still listens on every address: one line for it (the first radio's), not one per page
    import dataclasses
    off = tuple(dataclasses.replace(r, enabled=False) for r in RETI_868)
    svc = _reticulum_r1_and_a_saved_r2_page(tmp_path, monkeypatch, False, [_public(8790, 2)], off)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    assert [n for n, _h, line in lines if ":8790" in line.text] == ["Reticulum (RNS) @r1"], [n for n, _h, _l in lines]


def test_an_off_list_page_with_nothing_listening_has_no_line(tmp_path, monkeypatch, web):
    # G2-UIU3-R5 N1 (R3): graywolf's r2 is disabled and its page is not proxied; nothing listens on r2's upstream
    # :8213 (nor anywhere): no r2 line. (R2, a saved proxy that does not listen: ..._while_nginx_serves_it[disabled-False])
    import dataclasses
    radios_fixture.write(tmp_path, (radios_fixture.R1, dataclasses.replace(radios_fixture.R2, enabled=False)))
    svc = _kiss_box(tmp_path, monkeypatch, [], run=[], state="STOPPED", sid="graywolf")
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    assert not [n for n, _h, _l in lines if n.endswith("@r2")], [n for n, _h, _l in lines]


def test_a_raw_row_represents_its_port_so_the_same_evidence_adds_none():
    # G2-UIU3-R5 N2: represented() read directly (home_rows' dedupe hides it on Home): kiss@r1's configured raw row
    # :8001 represents (component, :8001), and r1's evidence on that same port adds no second row; a proxied page
    # represents its proxy only while it listens (through Home an idle proxy's page goes in home_rows)
    from types import SimpleNamespace as NS

    from lhpc.core import commands, instances
    row = {"kind": "port", "component": "loraham-kiss-tnc", "rid": "r1", "port": "8001", "live_scope": "exposed"}
    assert instances.represented([row]) == {("loraham-kiss-tnc", "8001")}
    page = {"kind": "stack", "component": "meshchat", "posture": {"run": "proxied"}, "port": 8590, "direct_port": "8790"}
    assert instances.represented([{**page, "live": True}]) == {("proxy", "8590")}   # a proxied page: its proxy alone,
    assert instances.represented([{**page, "live": False}]) == set()                 # and only while it listens
    svc = NS(_is_raw_endpoint=lambda ep: True, _dashboard_port_row=lambda *a, **k: dict(row))
    stk = NS(components=[NS(id="loraham-kiss-tnc", endpoints=[NS(address="127.0.0.1:8001")])])
    rows = instances.listener_rows(svc, stk, {}, [], None, None, (), [commands.Instance("r1")], [commands.Instance("r1")], [])
    assert [(r["rid"], r["port"]) for r in rows] == [("r1", "8001")]


def test_an_off_list_page_adds_a_row_only_for_a_live_upstream(tmp_path, monkeypatch):
    # G2-UIU3-R5 N1 (R3) read on the helper (through Home, home_rows drops a page row with nothing listening):
    # graywolf's disabled r2, its page not proxied. Its upstream :8213 absent: no row; live: r2's row, "disabled"
    import dataclasses

    from lhpc.core import commands, instances
    radios_fixture.write(tmp_path, (radios_fixture.R1, dataclasses.replace(radios_fixture.R2, enabled=False)))
    svc = _svc(tmp_path, [])
    for scope, want in (("absent", []), ("exposed", [("r2", "disabled")])):
        row = {"kind": "stack", "rid": "r2", "component": "graywolf", "live": False, "posture": None, "port": None,
               "direct_port": "8213", "direct_scope": scope}
        monkeypatch.setattr(type(svc), "_dashboard_web_row", lambda self, *a, _r=row, **k: dict(_r))
        rows = instances.off_list_page_rows(svc, svc.stack("graywolf"), [commands.Instance("r2")], [], None, None)
        assert [(r["rid"], r["radio_off"]) for r in rows] == want, scope


def test_an_off_list_page_on_a_proxy_port_a_listed_page_shows_adds_no_line(tmp_path, monkeypatch, web):
    # G2-UIU3-R4 (known gap OS): meshcom@r2's proxy was saved on :8578 and switched off; a hand edit of local.toml
    # (Settings refuses a port another page holds) gives r1's page :8578, and nginx serves r1 there; r2 is then
    # disabled. r2's page reads :8578 live, but that listener is r1's proxy, which r1's line already shows: no r2 line
    import dataclasses

    from lhpc.core import config
    svc = _meshcom_box(tmp_path, monkeypatch, [_mc_listener("127.0.0.1"), _R2_PROXY])
    _r2_public_proxy(svc)
    assert svc.stack_web_configure("meshcom@r2", mode="local").ok
    config.save_stackweb_config(svc._paths, "meshcom@r1", mode="public", port=8578, allowed_cidrs=["0.0.0.0/0"])
    radios_fixture.write(tmp_path, (radios_fixture.R1, dataclasses.replace(radios_fixture.R2, enabled=False)))
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    names = [n for n, _h, _l in lines]
    assert "MeshCom (QEMU) @r1" in names and "MeshCom (QEMU) @r2" not in names, names


def test_an_evidence_radio_whose_listener_is_absent_adds_no_row():
    # G2-UIU3-R4 (known gap L1), the helper's own rule: an evidence radio's row stays only for a live listener. Read
    # directly: through Home, every path to an absent evidence row also has that radio's own row on the same port
    # (both read the live port from the same process) or loses the absent row in home_rows
    from types import SimpleNamespace as NS

    from lhpc.core import commands, instances
    ports = {"r1": ("8001", "exposed"), "r2": ("9133", "absent"), "r3": ("8267", "exposed")}

    def port_row(stk, comp, ep, snap, fw, comp_state=None, get_argvs=None, inst=None, pages=()):
        return {"kind": "port", "component": "c", "rid": inst.rid, "port": ports[inst.rid][0],
                "live_scope": ports[inst.rid][1]}
    svc = NS(_is_raw_endpoint=lambda ep: True, _dashboard_port_row=port_row)
    stk = NS(components=[NS(id="c", endpoints=[NS(address="127.0.0.1:8001")])])
    rows = instances.listener_rows(svc, stk, {}, [], None, None, (), [commands.Instance("r1")],
                                   [commands.Instance("r2"), commands.Instance("r3")], [])
    assert [(r["rid"], r["port"]) for r in rows] == [("r1", "8001"), ("r3", "8267")]



_LOOP = {"family": "ipv4", "ip": "127.0.0.1", "port": 8001, "inode": 2}


@pytest.mark.parametrize("listeners,run,pids,want", [
    ([_public(8001), _LOOP], [], (), {"LoRaHAM KISS TNC @r1": ["on 0.0.0.0, 127.0.0.1"]}),
    ([_public(8001)], [], (), {"LoRaHAM KISS TNC @r1": []}),                     # one address: nothing more to name
    ([_public(8001), _LOOP], None, (101,), {"LoRaHAM KISS TNC @r1": ["on 0.0.0.0, 127.0.0.1"],
                                            "LoRaHAM KISS TNC": []}),           # the unverified line claims no address
], ids=["two-addresses", "one-address", "unverified"])
def test_a_port_on_two_addresses_is_one_line_naming_both(tmp_path, monkeypatch, web, listeners, run, pids, want):
    # G2-UIU3-R3: r1's :8001 listens on every address and on 127.0.0.1. One line with the worst verdict (public), and
    # it names both addresses, so neither is hidden. red on c6adc66f: the line named no address
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _kiss_box(tmp_path, monkeypatch, listeners, run=run, state="RUNNING" if pids else "STOPPED", pids=pids)
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    got = {n: [b.text.strip() for b in box.within(line).find("span", class_="wsbinds")] for n, _h, line in lines
           if n.startswith("LoRaHAM KISS TNC")}
    assert got == want
    assert _box_pill(box) == "exposed"


@pytest.mark.parametrize("listed,port,rid,state,run", [
    ("R1", 8134, "r2", "STOPPED", []),                                # r2 removed while kiss was stopped
    ("R1 R3", 8134, "r2", "STOPPED", []),                             # ... while r3, on 868, is listed
    ("R1 R2", 8267, "r3", "STOPPED", []),                             # r3 removed, r1 + r2 still listed
    ("R1 R2", 8267, "r3", "RUNNING", []),                             # started, nothing running
    ("R1 R2", 8267, "r3", "RUNNING", None),                           # started, the running set unknown
], ids=["r2-gone", "r2-gone-r3-868", "r3-gone", "r3-gone-started", "r3-gone-unknown-set"])
def test_a_leftover_listener_of_a_radio_no_longer_listed_has_its_own_line(tmp_path, monkeypatch, web, listed, port,
                                                                          rid, state, run):
    # SECOND-READ-CODE-UI-U3-DELTA-v5 B1: a kiss process left over on the own port of a radio the hardware list no
    # longer gives (removed while kiss was stopped) still listens on every address, while another radio is listed.
    # It is its own line, after r1's (the box's radio order), and neither the box nor the status reads "secure".
    # red on a038768b: no line, pill "secure"; with r1's own :8001 public too, only r1's line
    radios_fixture.write(tmp_path, tuple(getattr(radios_fixture, r) for r in listed.split()))
    for listeners in ([_public(port)], [_public(8001), _public(port, 2)]):
        svc = _kiss_box(tmp_path, monkeypatch, listeners, run=run, state=state)
        _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
        got = [(n, [a.text.strip() for a in box.within(line).find("span", class_="wsaddr")]) for n, _h, line in lines
               if n.startswith("LoRaHAM KISS TNC @")]
        r1 = [("LoRaHAM KISS TNC @r1", ["localhost:8001 · public · firewall not verified"])] if len(listeners) == 2 else []
        assert got == r1 + [(f"LoRaHAM KISS TNC @{rid}", [f"localhost:{port} · public · firewall not verified"])]
        assert _box_pill(box) == "exposed"
        assert svc.security_pill(svc.dashboard_webservers())["level"] == "bad"


def test_a_leftover_listeners_line_keeps_the_radio_order(tmp_path, monkeypatch, web):
    # r1 runs with its :8001 down; a leftover on r3's :8267 (r3 no longer listed). r1's line comes first, as in the
    # Hardware list's order, even though r3 is the radio read from a live port
    from lhpc.core import commands
    radios_fixture.write(tmp_path, (radios_fixture.R1, radios_fixture.R2))
    svc = _kiss_box(tmp_path, monkeypatch, [_public(8267)], run=[commands.Instance("r1")], state="RUNNING")
    _doc, box, lines = _box_lines(web(service_factory=lambda: svc))
    got = [(n, [a.text.strip() for a in box.within(line).find("span", class_="wsaddr")]) for n, _h, line in lines
           if n.startswith("LoRaHAM KISS TNC")]
    assert got == [("LoRaHAM KISS TNC @r1", [":8001 · listener absent"]),
                   ("LoRaHAM KISS TNC @r3", ["localhost:8267 · public · firewall not verified"])]
