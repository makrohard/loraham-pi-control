"""§4 — manifest lifecycle declarations are validated at load: bad readiness,
malformed command tokens, unknown placeholders, and invalid step/env schemas fail
early rather than launching a misconfigured process."""

import tomllib

import pytest

from lhpc.core.manifest import parse_manifest, ManifestError, load_manifest, default_manifest_path


def test_packaged_config_bases_are_not_unseeded_runtime_files():
    """A config_file `base` must be a source-relative template (read from the managed repo) or
    a properly-provisioned runtime path — NEVER a `{runtime}/config/files/*.toml`, which is the
    GENERATED-output dir that nothing seeds. (Regression: meshcore-pi pointed its base at
    `{runtime}/config/files/meshcore-pi-base.toml`, so config generation always failed with
    'No such file or directory' and the node never opened TCP 5000.)"""
    stacks = load_manifest(default_manifest_path())
    bases = {c.id: c.config_file.base
             for st in stacks for c in st.components if getattr(c, "config_file", None)}
    assert bases.get("meshcore-node") == "{asset}/bases/meshcore.toml"
    for cid, base in bases.items():
        assert not base.startswith("{runtime}/config/files/"), (cid, base)    # rule-10: absence over a namespace; no value is compared by its prefix


def test_packaged_meshcom_host_test_is_recognized_at_component_level():
    """meshcom-qemu declares `test = scripts/test.sh` — it MUST parse into a component-level
    test_argv. (Regression: the key sat AFTER the [[…param]] sub-tables, so TOML bound it to the
    last param table and the stack reported 'skipped (no host tests)'.)"""
    stacks = {s.id: s for s in load_manifest(default_manifest_path())}
    qemu = next(c for c in stacks["meshcom"].components if c.id == "meshcom-qemu")
    assert qemu.test_argv[0] == "scripts/test.sh", qemu.test_argv
    # The managed-qemu path is FORWARDED so the self-boot finds the in-root source build
    # (fresh install: clean PATH, no ~/.espressif — live find on the Pi 5 reinstall).
    assert qemu.test_argv[1] == "--qemu" and "tool-cache/qemu-xtensa" in qemu.test_argv[2]
    testable = [c for c in stacks["meshcom"].components if c.test_argv]
    assert testable, "meshcom must have at least one testable component"


def test_process_exec_name_matches_run_binary():
    """`process.exec_name` MUST identify the launched binary the way probe_process matches it:
    basename(run_argv[0]), or — when argv[0] is a python interpreter — basename(the script token).
    Otherwise probe_process never matches the RUNNING process, so `status` reads "stopped" for a
    healthy component and `known-working` refuses to confirm it. (Regression: after kiss got its own
    repo the binary was renamed loraham_kiss_tnc -> loraham-kiss-tnc, but process.exec_name kept the
    underscores, so the running TNC showed "stopped" and could never be marked known-working.)"""
    import posixpath
    import re
    py = re.compile(r"^python[0-9.]*$")
    checked = 0
    for st in load_manifest(default_manifest_path()):
        for c in st.components:
            if not (c.process and c.process.exec_name and c.run_argv):
                continue
            a0 = c.run_argv[0]
            if "{" in a0:                      # placeholder argv[0] — not statically resolvable
                continue
            base0 = posixpath.basename(a0.lstrip("./") or a0)
            if base0.endswith(".sh"):          # a shell WRAPPER execs a different final binary
                continue                       # (e.g. meshcom-qemu run.sh -> qemu-system-xtensa)
            ok = base0 == c.process.exec_name
            if not ok and py.match(base0) and len(c.run_argv) >= 2 and "{" not in c.run_argv[1]:
                ok = posixpath.basename(c.run_argv[1]) == c.process.exec_name
            assert ok, (f"{c.id}: process.exec_name={c.process.exec_name!r} matches neither "
                        f"run_argv[0] basename {base0!r} nor its python-script token — "
                        "probe_process will never find the running process")
            checked += 1
    assert checked >= 3, f"invariant did not exercise enough components ({checked})"


def _manifest(comp: dict) -> dict:
    base = {"id": "c", "name": "c", "kind": "service"}
    base.update(comp)
    return {"stack": [{"id": "s", "main": "c", "component": [base]}]}


def _ok(comp: dict):
    return parse_manifest(_manifest(comp))


@pytest.mark.parametrize("comp,msg", [
    pytest.param({"run_argv": ["./app"], "readiness": "bogus"}, None,
                 id="test_unknown_readiness_rejected"),
    pytest.param({"run_argv": ["./app"]}, None,
                 id="test_missing_readiness_on_runnable_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "endpoint",
                  "endpoint": [{"kind": "tcp", "address": "127.0.0.1:9", "ready": False}]}, None,
                 id="test_endpoint_readiness_without_ready_endpoint_rejected"),
    pytest.param({"run_argv": ["./app", "a{b"], "readiness": "process"}, None,
                 id="test_malformed_command_token_rejected"),
    pytest.param({"run_argv": ["./app", "{param:nope}"], "readiness": "process"}, None,
                 id="test_unknown_parameter_placeholder_rejected"),
    pytest.param({"run_argv": ["./app", "{operator:secret}"], "readiness": "process"}, None,
                 id="test_unknown_operator_placeholder_rejected"),
    pytest.param({"run_argv": ["./app", "{daemon:freq}"], "readiness": "process"}, None,
                 id="test_unknown_daemon_placeholder_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process",
                  "pre_steps": [{"kind": "danger"}]}, None,
                 id="test_invalid_pre_step_kind_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process",
                  "post_steps": [{"kind": "danger"}]}, None,
                 id="test_invalid_post_step_kind_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process",
                  "run_env": {"BAD NAME": "x"}}, None,
                 id="test_invalid_env_name_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process", "interactive": True}, None,
                 id="test_interactive_must_be_manual"),
    pytest.param({"run_argv": ["./app"], "readiness": "process",
                  "endpoint": [{"kind": "tcp", "address": "not-an-address"}]}, None,
                 id="test_malformed_tcp_endpoint_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "endpoint",
                  "endpoint": [{"kind": "tcp", "address": "8.8.8.8:443", "ready": True}]}, None,
                 id="test_ready_tcp_endpoint_must_be_loopback"),
    pytest.param({"run_argv": ["./app"], "readiness": "endpoint",
                  "endpoint": [{"kind": "unix", "address": "/tmp/x.sock",
                                "ready": True, "external": True}]}, None,
                 id="test_external_endpoint_cannot_be_ready_gate"),
    pytest.param({"run_argv": ["./app"], "readiness": "process",
                  "endpoint": [{"kind": "carrier-pigeon", "address": "x"}]}, None,
                 id="test_unknown_endpoint_kind_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process", "readiness_timeout": 9999}, None,
                 id="test_readiness_timeout_out_of_range_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process", "readiness_timeout": -1}, None,
                 id="test_readiness_timeout_negative_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process", "stop_timeout": 601}, None,
                 id="test_stop_timeout_out_of_range_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process", "stop_timeout": -1}, None,
                 id="test_stop_timeout_negative_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process", "stop_group_grace": 601}, None,
                 id="test_stop_group_grace_out_of_range_rejected"),
    pytest.param({"run_argv": ["./app"], "readiness": "process", "stop_group_grace": -1}, None,
                 id="test_stop_group_grace_negative_rejected"),
    # Eager: a typo'd placeholder fails at manifest load, not minutes into a build.
    pytest.param({"run_argv": ["./app"], "readiness": "process",
                  "build_steps": [{"argv": ["make"], "announce": "watch {root}/build grow"}]}, None,
                 id="test_build_step_announce_unknown_placeholder_rejected"),
    # FAIL CLOSED on the TOML last-table trap: a component-level key (note/test/…) placed AFTER
    # a [[…param]] table binds to that table and used to be silently swallowed — a shipped
    # component note was lost exactly this way. The loader must reject it loudly instead.
    pytest.param({"run_argv": ["./app", "{param:rate}"], "readiness": "process",
                  "param": [{"name": "rate", "kind": "str", "arg": "--rate",
                             "note": "I belong to the component, not this param"}]}, "unknown key",
                 id="test_param_stray_key_rejected"),
])
def test_manifest_component_rejected(comp, msg):
    with pytest.raises(ManifestError, match=msg):
        _ok(comp)


def test_endpoint_readiness_with_ready_endpoint_ok():
    _ok({"run_argv": ["./app"], "readiness": "endpoint",
         "endpoint": [{"kind": "tcp", "address": "127.0.0.1:9", "ready": True}]})


# --- §11 endpoint validation -------------------------------------------------

def test_ready_loopback_ipv4_ok():
    _ok({"run_argv": ["./app"], "readiness": "endpoint",
         "endpoint": [{"kind": "tcp", "address": "127.0.0.1:4403", "ready": True}]})


def test_ready_loopback_ipv6_bracketed_ok():
    _ok({"run_argv": ["./app"], "readiness": "endpoint",
         "endpoint": [{"kind": "tcp", "address": "[::1]:4403", "ready": True}]})


def test_readiness_timeout_in_range_ok():
    _ok({"run_argv": ["./app"], "readiness": "process", "readiness_timeout": 45})


def test_stop_timeout_in_range_ok_and_absent_is_the_default():
    _ok({"run_argv": ["./app"], "readiness": "process", "stop_timeout": 40})
    _ok({"run_argv": ["./app"], "readiness": "process"})


def test_stop_group_grace_in_range_ok_and_absent_is_the_default():
    _ok({"run_argv": ["./app"], "readiness": "process", "stop_group_grace": 12})
    _ok({"run_argv": ["./app"], "readiness": "process"})


def test_no_component_declares_a_stop_group_grace_in_the_shipped_manifest():
    """Every component's group survivors get the lifecycle's default (GROUP_GRACE_S, 30 s); a component
    whose children save state after its main process ended declares its own — a decision, not a copy."""
    from lhpc.core.manifest import load_manifest
    assert {c.id: c.stop_group_grace for st in load_manifest() for c in st.components if c.stop_group_grace} == {}


def test_only_the_meshcore_node_declares_a_stop_timeout_in_the_shipped_manifest():
    """The budget exists for one process whose graceful shutdown is longer than the lifecycle's
    default (it stops upstream's plugin manager, its GPS feed and its radio first). Every other
    component keeps the 5 s default — a second declaration is a decision, not a copy."""
    from lhpc.core.manifest import load_manifest
    declared = {c.id: c.stop_timeout for st in load_manifest() for c in st.components
                if c.stop_timeout}
    assert declared == {"meshcore-node": 40.0}


def test_build_step_announce_valid_placeholders_ok():
    _ok({"run_argv": ["./app"], "readiness": "process",
         "build_steps": [{"argv": ["make"],
                          "announce": "[resolve] watch {runtime}/build grow ({source})"}]})


def test_build_step_announce_non_string_rejected():
    with pytest.raises(ManifestError):
        _ok({"run_argv": ["./app"], "readiness": "process",
             "build_steps": [{"argv": ["make"], "announce": 42}]})
    with pytest.raises(ManifestError):
        _ok({"run_argv": ["./app"], "readiness": "process",
             "build_steps": [{"argv": ["make"], "announce": "   "}]})


def test_param_known_keys_ok():
    stacks = _ok({"run_argv": ["./app", "{param:rate}"], "readiness": "process",
                  "param": [{"name": "rate", "kind": "str", "arg": "--rate",
                             "default": "5", "label": "Rate", "advanced": True}]})
    comp = stacks[0].components[0]
    assert comp.run_params[0].name == "rate"


# --- [stack.binary] (prebuilt-binary channel declaration) ---------------------------------------

def _binary_manifest(binary_table):
    return {"stack": [{
        "id": "s1", "name": "S1", "main": "c1",
        "component": [{
            "id": "c1", "name": "C1", "kind": "service", "purpose": "x",
            "source": {"path": "src/c1", "pin_commit": "a" * 40,
                       "remote": "https://example.invalid/c1.git", "branch": "main"},
        }],
        "binary": binary_table,
    }]}


def _valid_binary():
    return {
        "index_url": "https://example.invalid/index.json",
        "covers": ["c1"],
        "publish_roots": ["src/c1/out"],
        "proof_paths": ["src/c1/out/c1"],
        "probes": [["src/c1/out/c1", "--version"]],
    }


def test_binary_block_parses():
    from lhpc.core.manifest import parse_manifest
    st = parse_manifest(_binary_manifest(_valid_binary()))[0]
    assert st.binary is not None
    assert st.binary.covers == ("c1",)
    assert st.binary.probes == (("src/c1/out/c1", "--version"),)


def test_binary_block_absent_is_none():
    from lhpc.core.manifest import parse_manifest
    m = _binary_manifest(_valid_binary())
    del m["stack"][0]["binary"]
    assert parse_manifest(m)[0].binary is None


@pytest.mark.parametrize("mutate,msg", [
    (lambda b: b.update(index_url="http://example.invalid/i.json"), "https"),
    (lambda b: b.update(extra_key=1), "unknown key"),
    (lambda b: b.update(covers=["nope"]), "unknown component"),
    (lambda b: b.update(covers=[]), "non-empty"),
    (lambda b: b.update(publish_roots=["/etc/passwd"]), "unsafe path"),
    (lambda b: b.update(publish_roots=["src/../../x"]), "unsafe path"),
    (lambda b: b.update(proof_paths=["build/elsewhere/bin"]), "not under any publish root"),
    (lambda b: b.update(clone_required=["c9"]), "must also be in covers"),
    (lambda b: b.update(probes=[[]]), "invalid argv"),
    (lambda b: b.update(probes=[["/abs/bin", "--v"]]), "unsafe binary path"),
])
def test_binary_block_rejections(mutate, msg):
    from lhpc.core.manifest import ManifestError, parse_manifest
    b = _valid_binary()
    mutate(b)
    with pytest.raises(ManifestError, match=msg):
        parse_manifest(_binary_manifest(b))


def test_binary_covers_require_pinned_source():
    from lhpc.core.manifest import ManifestError, parse_manifest
    m = _binary_manifest(_valid_binary())
    del m["stack"][0]["component"][0]["source"]["pin_commit"]
    with pytest.raises(ManifestError, match="no pinned source"):
        parse_manifest(m)


def test_shipped_manifest_binary_declarations():
    # The three heavy stacks declare the channel; every covered component is pin-validated
    # (the index components-map comparison dies silently otherwise).
    from lhpc.core.manifest import load_manifest
    stacks = {s.id: s for s in load_manifest()}
    assert set(k for k, s in stacks.items() if s.binary) == {"daemon", "meshtastic", "meshcom"}
    for s in stacks.values():
        if not s.binary:
            continue
        by_id = {c.id: c for c in s.components}
        for cid in s.binary.covers:
            assert by_id[cid].source is not None and by_id[cid].source.pin_commit
        for cid in s.binary.clone_required:
            assert cid in s.binary.covers


# --- build_inputs: the non-source values a completion marker records ----------------------------
# Each one ends up verbatim inside a sidecar that is compared byte for byte, so the loader is the
# place that refuses anything which could not survive that round trip — and the place that binds
# the recorded value to the build step that really consumes it.


def _with_inputs(inputs, *, marker=".done", steps=(("fetch", "2.7.2"),)):
    return {"build_steps": [{"argv": list(a)} for a in steps],
            "build_marker": marker, "build_inputs": inputs}


def _input(**kw):
    return [{"name": "web", "value": "2.7.2", "command": "fetch", "token": "{value}", **kw}]


def test_a_recorded_input_reaches_the_component():
    comp = parse_manifest(_manifest(_with_inputs(_input())))[0].components[0]
    assert comp.build_inputs == (("web", "2.7.2"),)


def test_inputs_without_a_marker_are_refused():
    """Nothing would record them, so the declaration would be a silent no-op — and a maintainer
    would reasonably believe a bump here was being noticed."""
    with pytest.raises(ManifestError, match="without a build_marker"):
        parse_manifest(_manifest(_with_inputs(_input(), marker="")))


def test_a_value_that_no_build_step_uses_is_refused():
    with pytest.raises(ManifestError, match="must be an argv token"):
        parse_manifest(_manifest(_with_inputs(_input(value="9.9.9"))))


@pytest.mark.parametrize("entry", [{"command": ""}, {"token": ""}, {"token": "2.7.2"}])
def test_an_input_that_does_not_name_its_consumer_is_refused(entry):
    """The pair is what binds the recorded value to the recipe: `command` selects the step that
    consumes it, `token` the argv token it fills. Without both there is nothing to compare
    against, and the entry would be a claim no step backs."""
    with pytest.raises(ManifestError, match="must name the build step that consumes it"):
        parse_manifest(_manifest(_with_inputs(_input(**entry))))


@pytest.mark.parametrize("recipe_token", ["meshtastic==2.7.110", "meshtastic==12.7.11",
                                          "2.7.11"])
def test_a_value_the_recipe_only_contains_is_refused(recipe_token):
    """`2.7.11` is not the version `meshtastic==2.7.110` installs, and a bare `2.7.11` token is
    not the pip requirement the entry says it fills. Anything short of equality with the declared
    token let a recorded CLI pin describe a build that consumed a different version."""
    with pytest.raises(ManifestError, match="must be an argv token"):
        parse_manifest(_manifest(_with_inputs(
            [{"name": "cli", "value": "2.7.11", "command": "pip",
              "token": "meshtastic=={value}"}],
            steps=(("pip", "install", recipe_token),))))


@pytest.mark.parametrize("entry,steps", [
    ({"name": "cli", "value": "2.7.11", "command": "pip", "token": "meshtastic=={value}"},
     (("printf", "meshtastic==2.7.11"), ("pip", "install", "meshtastic==2.7.110"))),
    ({"name": "web", "value": "2.7.2", "command": "fetch", "token": "{value}"},
     (("printf", "2.7.2"), ("fetch", "web", "2.7.20"))),
])
def test_a_decoy_in_another_command_does_not_satisfy_an_input(entry, steps):
    """THE counterexample this rule exists for, in both consumer shapes. The real step installs
    `meshtastic==2.7.110` (fetches 2.7.20) while an unrelated command carries the recorded token
    verbatim. Comparing the token against every argv token in the recipe called that a match — a
    FULL-token decoy satisfied the pip entry and any bare version satisfied the web entry — so
    the sidecar recorded a version nothing had installed and every built box kept reporting
    itself built on the wrong one. The consuming STEP has to be selected first."""
    with pytest.raises(ManifestError, match="must be an argv token"):
        parse_manifest(_manifest(_with_inputs([entry], steps=steps)))


def test_two_agreeing_steps_of_the_consuming_command_are_one_input():
    """Sideband's shape: pip installs the pinned requirement, then a second pip step
    force-reinstalls the same pin. Both copies carry the recorded value, so the sidecar
    describes what both steps install."""
    comp = parse_manifest(_manifest(_with_inputs(
        [{"name": "cli", "value": "2.7.11", "command": "pip", "token": "meshtastic=={value}"}],
        steps=(("pip", "install", "meshtastic==2.7.11"),
               ("pip", "install", "--force-reinstall", "meshtastic==2.7.11")))))[0].components[0]
    assert comp.build_inputs == (("cli", "2.7.11"),)


@pytest.mark.parametrize("token,steps", [
    ("meshtastic=={value}", (("pip", "install", "meshtastic==2.7.11"),
                             ("pip", "install", "--force-reinstall", "meshtastic==2.7.12"))),
    ("{value}", (("pip", "2.7.11"), ("pip", "2.7.11"))),
])
def test_a_second_copy_that_disagrees_or_a_bare_value_twice_is_refused(token, steps):
    """A bump that moves one copy and leaves the other: the build would install two versions
    and the sidecar would name one of them. A bare `{value}` has no name part to find its
    copies by, so it stays exactly one token."""
    with pytest.raises(ManifestError, match="must be an argv token"):
        parse_manifest(_manifest(_with_inputs(
            [{"name": "cli", "value": "2.7.11", "command": "pip", "token": token}], steps=steps)))


@pytest.mark.parametrize("token,recipe_token", [("meshtastic=={value}", "meshtastic==2.7.11"),
                                                ("{value}", "2.7.11")])
def test_a_value_the_recipe_really_consumes_is_accepted(token, recipe_token):
    """Both shapes the real manifest uses: a version pinned inside a pip requirement, and one
    passed as an argv token of its own."""
    comp = parse_manifest(_manifest(_with_inputs(
        [{"name": "cli", "value": "2.7.11", "command": "pip", "token": token}],
        steps=(("pip", "install", recipe_token),))))[0].components[0]
    assert comp.build_inputs == (("cli", "2.7.11"),)


def test_a_step_run_through_bash_is_the_command_it_names():
    """The web client's fetch step is `bash {asset}/scripts/meshtastic-web-assets.sh …`, so the
    consumer is the SCRIPT, not the shell that launches it — otherwise the real entry could name
    no consumer at all and the whole binding would be unusable."""
    comp = parse_manifest(_manifest(_with_inputs(
        [{"name": "web", "value": "2.7.2", "command": "web-assets.sh", "token": "{value}"}],
        steps=(("bash", "/x/scripts/web-assets.sh", "dir", "2.7.2"),))))[0].components[0]
    assert comp.build_inputs == (("web", "2.7.2"),)


def _real_build_inputs():
    from lhpc.core.manifest import load_manifest
    return [(c.id, name) for s in load_manifest(default_manifest_path())
            for c in s.components for name, _v in c.build_inputs]


@pytest.mark.parametrize("cid,name", _real_build_inputs())
@pytest.mark.parametrize("decoy", [False, True], ids=["moved", "moved+decoy"])
def test_every_real_build_input_is_bound_to_the_token_its_step_consumes(cid, name, decoy, manifest_with_moved_input):
    """Over the REAL manifest, for every recorded build input: move only the recipe's token to a
    value that merely starts with the recorded one and the load must fail — otherwise a marker
    would keep "mirroring" a step that installs something else, and every already-built box
    would report itself built on the wrong client or CLI. With a decoy, a step elsewhere in the
    recipe carries the recorded token in full; it is not what the consuming step installs and
    must not stand in for it. The values come from the manifest, so a bump moves nothing here."""
    text, _old = manifest_with_moved_input(cid, name, None, drift=True, decoy=decoy)   # None: old + "0"
    with pytest.raises(ManifestError, match="must be an argv token"):
        parse_manifest(tomllib.loads(text))


def test_the_same_input_twice_is_refused():
    with pytest.raises(ManifestError, match="twice"):
        parse_manifest(_manifest(_with_inputs(_input() + _input())))


@pytest.mark.parametrize("value", ["2.7.2\nweb x", " 2.7.2", "2.7.2\t"])
def test_a_value_that_could_not_survive_the_marker_is_refused(value):
    """A newline would forge an extra marker line; leading or trailing whitespace would make the
    recomputed text differ from what was written."""
    with pytest.raises(ManifestError, match="printable single line"):
        parse_manifest(_manifest(_with_inputs(_input(value=value),
                                              steps=(("fetch", value),))))


def test_a_name_that_is_not_an_identifier_is_refused():
    with pytest.raises(ManifestError, match="not an identifier"):
        parse_manifest(_manifest(_with_inputs(_input(name="web client"))))


@pytest.mark.parametrize("field, other", [
    ("remote", "https://github.com/OTHER/z.git"),
    ("pin_commit", "b" * 40),
    ("pin_tag", "v2.0.0"),
    ("branch", "other"),
    ("dev_branch", "develop"),
])
def test_components_sharing_a_source_path_must_declare_the_same_source(field, other):
    """Two components may build from ONE checkout (kiss-tnc + kiss-serial), but only when their
    source specs are identical — a second remote for the same path would be two different
    repositories fighting over one directory, and a second pin, tag or branch two versions of it.
    U7 relies on this: the pinned lane is the manifest pin, so one path has one pin."""
    spec = {"path": "src/x", "remote": "https://github.com/x/y.git", "pin_commit": "a" * 40,
            "pin_tag": "v1.0.0", "branch": "main", "dev_branch": "main"}      # dev_branch = branch: its default

    def comp(cid, **over):
        return {"id": cid, "name": cid, "kind": "service", "run": "true", "readiness": "process",
                "source": {**spec, **over}}
    base = {"stack": [{"id": "s", "name": "s", "main": "a",
                       "component": [comp("a"), comp("b", **{field: other})]}]}
    with pytest.raises(ManifestError, match="share source path"):
        parse_manifest(base)
    base["stack"][0]["component"][1]["source"][field] = spec[field]
    assert parse_manifest(base)                        # identical specs -> valid


def _source_stack(*sources, path=True):
    """A stack whose components c0, c1 ... carry these source keys; `path=False`: each its own source path."""
    comps = [{"id": f"c{n}", "name": f"c{n}", "kind": "service", "run": "true", "readiness": "process",
              "source": {"path": "src/x" if path else f"src/x{n}", "remote": "https://github.com/x/y.git",
                         "branch": "main", **src}}
             for n, src in enumerate(sources)]
    return {"stack": [{"id": "s", "name": "s", "main": "c0", "component": comps}]}


def test_a_dev_branch_defaults_to_the_branch():
    """`dev_branch` is the branch the dev selector follows; without it, `branch` (every source as before)."""
    src = {c.id: c.source for c in parse_manifest(_source_stack({}, {"dev_branch": "develop"}, path=False))[0].components}
    a, b = src["c0"], src["c1"]
    assert (a.branch, a.dev_branch) == ("main", "main")
    assert (b.branch, b.dev_branch) == ("main", "develop")
    assert (b.lane_branch("dev"), b.lane_branch("pinned"), b.lane_branch("stable")) == ("develop", "main", "main")


def test_a_dev_branch_named_as_the_branch_is_the_same_source():
    assert parse_manifest(_source_stack({}, {"dev_branch": "main"}))        # resolved value equal: one source spec


@pytest.mark.parametrize("bad", [7, ["develop"], True])
def test_a_dev_branch_that_is_not_a_string_is_refused(bad):
    with pytest.raises(ManifestError, match="dev_branch must be a string"):
        parse_manifest(_source_stack({"dev_branch": bad}))


def test_a_run_string_takes_the_daemon_power_as_its_own_token():
    # G2 B1: the MeshCom bridge's `--max-power {daemon:power}`, written in the `run` shorthand, stays the daemon token
    # (never a run-param named "daemon:power"); another daemon name is refused at load
    st = _ok({"run": "./app --max-power {daemon:power} {band}", "readiness": "process"})
    assert tuple(st[0].components[0].run_argv) == ("./app", "--max-power", "{daemon:power}", "{band}")
    with pytest.raises(ManifestError, match=r"unknown daemon placeholder '\{daemon:freq\}'"):
        _ok({"run": "./app --max-power {daemon:freq}", "readiness": "process"})
