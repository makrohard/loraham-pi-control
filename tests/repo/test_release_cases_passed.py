"""The release jobs' required-case step (.github/scripts/release_cases_passed.py): exit 0 only when every name of
the required list PASSED in the lane's JUnit; a skipped, failed, errored or missing required case, or an
unreadable JUnit or list, exits 1 with one ::error:: line each (an unreadable file is named, its error goes to
stderr). The script runs as the workflow runs it (a subprocess on files), on JUnit and lists written to tmp_path;
no network."""
import json
import subprocess
import sys

import pytest
import repo_paths

SCRIPT = repo_paths.REPO / ".github" / "scripts" / "release_cases_passed.py"
REAL_LIST = repo_paths.REPO / "testlab" / "lhpc_testlab" / "data" / "required-release-cases.json"
CHILD = {"passed": "", "skipped": '<skipped type="pytest.skip" message="not run"/>',
         "failure": '<failure message="assert">x</failure>', "error": '<error message="teardown">x</error>'}


def _files(tmp_path, cases, required=("test_a", "test_b")):
    """cases: (name, outcome) pairs, in JUnit order (a name may repeat)."""
    rows = "".join(f'<testcase classname="release" name="{n}">{CHILD[o]}</testcase>' for n, o in cases)
    junit = tmp_path / "junit.xml"
    junit.write_text(f'<?xml version="1.0"?><testsuites><testsuite name="pytest">{rows}</testsuite></testsuites>')
    listed = tmp_path / "required.json"
    listed.write_text(json.dumps({"note": "x", "required_cases": list(required)}))
    return junit, listed


def _run(junit, listed):
    p = subprocess.run([sys.executable, str(SCRIPT), str(junit), str(listed)], capture_output=True, text=True,
                       check=False, stdin=subprocess.DEVNULL)
    return p.returncode, p.stdout.splitlines()


def test_every_required_case_passed_exits_0(tmp_path):
    assert _run(*_files(tmp_path, [("test_a", "passed"), ("test_b", "passed")])) == (
        0, ["every required release case passed (2)"])


@pytest.mark.parametrize("outcome, reason", [("skipped", "skipped"), ("failure", "failed"), ("error", "error")])
def test_a_required_case_that_did_not_pass_exits_1_naming_it(tmp_path, outcome, reason):
    assert _run(*_files(tmp_path, [("test_a", "passed"), ("test_b", outcome)])) == (
        1, [f"::error::required release case test_b did not pass: {reason}"])


def test_a_missing_required_case_exits_1(tmp_path):
    assert _run(*_files(tmp_path, [("test_a", "passed")])) == (
        1, ["::error::required release case test_b did not pass: missing"])


@pytest.mark.parametrize("twice", [("passed", "skipped"), ("skipped", "passed")], ids=["skip-last", "skip-first"])
def test_a_name_with_any_testcase_not_passed_counts_as_not_passed(tmp_path, twice):
    cases = [("test_a", "passed"), ("test_b", twice[0]), ("test_b", twice[1])]
    assert _run(*_files(tmp_path, cases)) == (1, ["::error::required release case test_b did not pass: skipped"])


def test_a_case_the_list_does_not_name_is_not_judged(tmp_path):
    cases = [("test_a", "passed"), ("test_b", "passed"), ("test_other", "skipped")]
    assert _run(*_files(tmp_path, cases)) == (0, ["every required release case passed (2)"])


def test_an_unreadable_junit_exits_1(tmp_path):
    junit, listed = _files(tmp_path, [])
    junit.write_text("<testsuites><testcase")
    assert _run(junit, listed) == (1, [f"::error::release cases unreadable ({junit})"])


@pytest.mark.parametrize("text", ["{not json", '{"required_cases": []}', '{"required_cases": "test_a"}', "{}", "[]"],
                         ids=["malformed", "empty", "not-a-list", "no-key", "not-an-object"])
def test_an_unreadable_required_list_exits_1(tmp_path, text):
    junit, listed = _files(tmp_path, [("test_a", "passed"), ("test_b", "passed")])
    listed.write_text(text)
    assert _run(junit, listed) == (1, [f"::error::release cases unreadable ({listed})"])


def test_the_real_list_passes_when_each_of_its_cases_passed(tmp_path):
    names = json.loads(REAL_LIST.read_text())["required_cases"]
    assert len(names) >= 19
    junit, _ = _files(tmp_path, [(n, "passed") for n in names])
    assert _run(junit, REAL_LIST) == (0, [f"every required release case passed ({len(names)})"])
