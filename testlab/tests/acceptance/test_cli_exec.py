"""Every public CLI verb through the REAL installed executable: one case each that succeeds or
refuses honestly (`--help` alone shows only that the verb starts and parses), malformed input for
the verbs in MALFORMED (argparse rc 2), and web/CLI agreement on shared state. The lab root keeps
everything hermetic; install, build, start, stop and restart run for real in the chain test."""
from __future__ import annotations

import argparse
import re

import pytest
from lhpc_testlab.testing import run_lab, run_lhpc

from lhpc.adapters.cli.main import build_parser

# verb -> (argv, acceptable rcs)
SUCCESS = {
    "list": (["list"], (0,)),
    "status": (["status"], (0,)),
    "explain": (["explain", "daemon"], (0,)),
    "doctor": (["doctor"], (0, 1)),
    "deps": (["deps"], (0, 1)),
    "source-check": (["source-check", "--help"], (0,)),
    "bootstrap": (["bootstrap"], (0,)),
    "install": (["install", "daemon", "--check"], (0,)),
    "auto-install": (["auto-install", "--help"], (0,)),
    "config": (["config", "daemon"], (0,)),
    "hardware": (["hardware"], (0,)),
    "gps": (["gps"], (0,)),
    "autostart": (["autostart"], (0, 1)),
    "firewall": (["firewall"], (0, 1)),
    "stack": (["stack", "--help"], (0,)),
    "build": (["build", "--help"], (0,)),
    "test": (["test", "--help"], (0,)),
    "update": (["update", "--help"], (0,)),
    "uninstall": (["uninstall", "--help"], (0,)),
    "clean": (["clean", "--help"], (0,)),
    "daemon": (["daemon", "r1"], (0, 1)),                 # K8 (W308/W310): a radio id, never a band
    "logs": (["logs", "daemon"], (0, 1)),
    "web": (["web", "--help"], (0,)),
    "webserver": (["webserver", "status"], (0, 1)),
    "self-update": (["self-update", "--help"], (0,)),
    "hmac": (["hmac", "--help"], (0,)),
    "help": (["help", "safety"], (0,)),
    "backup": (["backup", "--help"], (0,)),
    "restore": (["restore", "--help"], (0,)),
    "kill": (["kill", "--help"], (0,)),
    "network": (["network", "--ap-cidr", "default"], (1,)),        # refused: no confirm phrase
    "pin": (["pin"], (0,)),
    "rflog": (["rflog", "daemon@r1"], (0, 1)),
    "meshtastic": (["meshtastic", "--help"], (0, 1)),     # 1: its CLI is not installed on this lab
}
MALFORMED = {
    "explain": ["explain"],                       # missing target
    "hardware": ["hardware", "--bogus-flag"],
    "gps": ["gps", "--source"],                   # flag without value
    "stack": ["stack", "levitate", "daemon"],     # unknown subverb
    "webserver": ["webserver", "explode"],
    "firewall": ["firewall", "--mode", "chaotic"],
    "logs": ["logs"],
}


def test_every_public_verb_is_listed():
    subparsers = next(a for a in build_parser()._actions if isinstance(a, argparse._SubParsersAction))
    assert set(SUCCESS) == {verb for verb in subparsers.choices if not verb.startswith("_")}


@pytest.mark.parametrize("verb", sorted(SUCCESS))
def test_cli_verb_succeeds_or_refuses_honestly(lab, verb):
    argv, rcs = SUCCESS[verb]
    r = run_lhpc(lab.env, *argv, timeout=180)
    assert r.returncode in rcs, (verb, r.returncode, r.stdout[-400:], r.stderr[-400:])
    assert (r.stdout + r.stderr).strip()          # never silent
    assert "Traceback" not in r.stderr, (verb, r.stderr[-400:])     # a crash is exit 1 too


@pytest.mark.parametrize("verb", sorted(MALFORMED))
def test_cli_malformed_input_is_a_typed_refusal(lab, verb):
    r = run_lhpc(lab.env, *MALFORMED[verb], timeout=60)
    assert r.returncode == 2, (verb, r.returncode, r.stderr[-300:])
    assert r.stderr.strip()                       # names the problem


def test_cli_unknown_stack_refused_not_crash(lab):
    for argv in (["install", "flying-toaster", "--check"], ["explain", "flying-toaster"],
                 ["logs", "flying-toaster"]):
        r = run_lhpc(lab.env, *argv, timeout=60)
        assert r.returncode != 0 and "Traceback" not in r.stderr, argv


def test_web_and_cli_agree_on_scenario_state(lab, client):
    run_lab(lab.env, "scenario", "degraded", check=True)
    _s, page = client.get("/testlab")
    # Bind `checked` to the degraded radio INSIDE one tag. "degraded" appears in the page
    # whatever the scenario (the form lists every one), and the two attributes are never
    # adjacent, so the old pair of disjuncts could not tell the states apart at all.
    assert any('value="degraded"' in tag and "checked" in tag
               for tag in re.findall(r"<input[^>]*>", page)), page
    out = run_lab(lab.env, "status", check=True).stdout
    assert "degraded" in out and "868=FAILED" in out
