"""The Lighthouse release check's verdicts (testlab/lighthouse/run.py): a shard judges only its own pages against
their recorded rows, and the merge joins the shards into one record that loses no page and counts none twice."""
from __future__ import annotations

import importlib.util
import json
import subprocess

import pytest

import repo_paths

_spec = importlib.util.spec_from_file_location("lighthouse_run", repo_paths.REPO / "testlab" / "lighthouse" / "run.py")
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)

FULL = {"performance": 1.0, "accessibility": 1.0, "best-practices": 1.0, "seo": 1.0}


def scores_of(**cats: float) -> dict:
    return {**FULL, **{c.replace("_", "-"): v for c, v in cats.items()}}


def both(**cats: float) -> dict:
    return {form: scores_of(**cats) for form in run.FORMS}


def test_a_score_below_its_row_fails_and_an_equal_or_higher_one_passes():
    scores = {"/a": both(seo=0.9)}
    assert run.compare({"/a": both(seo=0.9)}, scores, ["/a"]) == []
    assert run.compare({"/a": both(seo=0.95)}, scores, ["/a"]) == []
    below = run.compare({"/a": {"mobile": scores_of(seo=0.89), "desktop": scores_of(seo=0.9)}}, scores, ["/a"])
    assert below == ["/a mobile: seo 0.89 below recorded 0.9"]


def test_a_performance_drop_of_any_size_passes_and_is_shown_and_the_other_categories_stay_exact(tmp_path):
    scores = {"/a": both(performance=0.9, accessibility=0.9, best_practices=0.9, seo=0.9)}
    level = {"accessibility": 0.9, "best_practices": 0.9, "seo": 0.9}
    for perf in (0.89, 0.5, 0.0):
        assert run.compare({"/a": both(performance=perf, **level)}, scores, ["/a"]) == []
    for cat in level:
        got = run.compare({"/a": both(performance=0.9, **{**level, cat: 0.89})}, scores, ["/a"])
        name = cat.replace("_", "-")
        assert got == [f"/a {form}: {name} 0.89 below recorded 0.9" for form in run.FORMS]
    shown = run.table_md({"/a": both(performance=0.5, **level)}, scores, ["/a"], [])
    assert shown.splitlines()[:3] == [
        "| page | form | performance | accessibility | best-practices | seo | recorded | verdict |",
        "|---|---|---|---|---|---|---|---|",
        "| /a | mobile | 0.5 | 0.9 | 0.9 | 0.9 | 0.9/0.9/0.9/0.9 | ok |"]


def test_a_reason_never_excuses_a_further_drop():
    row = {**scores_of(accessibility=0.96), "reason": "lab page greys its disabled rows"}
    scores = {"/lab": {"mobile": row, "desktop": row}}
    assert run.compare({"/lab": both(accessibility=0.96)}, scores, ["/lab"]) == []
    got = run.compare({"/lab": both(accessibility=0.95)}, scores, ["/lab"])
    assert got == [f"/lab {form}: accessibility 0.95 below recorded 0.96" for form in run.FORMS]


def test_a_page_of_the_shard_without_a_recorded_row_fails():
    got = run.compare({"/new": both()}, {}, ["/new"])
    assert got == [f"/new {form}: no recorded row in scores.json" for form in run.FORMS]


def test_a_recorded_page_of_the_shard_without_a_result_fails():
    got = run.compare({"/a": {"mobile": scores_of()}}, {"/a": both()}, ["/a"])
    assert got == ["/a desktop: no result"]


def test_rows_of_other_shards_are_not_judged():
    scores = {"/a": both(), "/other": both()}
    assert run.compare({"/a": both()}, scores, ["/a"]) == []


def test_merge_joins_the_shards_into_one_record():
    kinds = ["/a", "/b", "/c", "/d"]
    tables = [{kind: both(seo=0.9)} for kind in kinds]
    merged, errors = run.merge(tables, kinds)
    assert errors == []
    assert merged == {kind: both(seo=0.9) for kind in kinds}


def test_merge_fails_on_a_lost_shard_and_on_a_page_in_two_shards():
    kinds = ["/a", "/b", "/c"]
    _, errors = run.merge([{"/a": both()}, {"/b": both()}], kinds)
    assert errors == [f"/c {form}: in no shard" for form in run.FORMS]
    _, errors = run.merge([{"/a": both(), "/b": both()}, {"/b": both()}, {"/c": both()}], kinds)
    assert errors == ["/b: in more than one shard"]


def test_merge_command_writes_the_record_and_judges_the_whole_list(tmp_path):
    pages = tmp_path / "pages.txt"
    pages.write_text("/a\n/b\n")
    for i, kind in enumerate(["/a", "/b"]):
        (tmp_path / "shards" / f"lighthouse-{i}").mkdir(parents=True)
        (tmp_path / "shards" / f"lighthouse-{i}" / "results.json").write_text(json.dumps({kind: both(seo=0.9)}))
    rec = tmp_path / "rec"
    assert run.main(["--pages", str(pages), "--record", "--merge", str(tmp_path / "shards"), "--out", str(rec)]) == 0
    recorded = json.loads((rec / "scores.json").read_text())
    assert recorded == {"/a": both(seo=0.9), "/b": both(seo=0.9)}
    (tmp_path / "scores.json").write_text(json.dumps({**recorded, "/b": both()}))
    check = ["--pages", str(pages), "--scores", str(tmp_path / "scores.json"), "--merge", str(tmp_path / "shards")]
    assert run.main([*check, "--out", str(tmp_path / "chk")]) == 1
    rows = [[c.strip() for c in line.split("|")[1:-1]]
            for line in (tmp_path / "chk" / "table.md").read_text().splitlines() if line.startswith("| /")]
    assert {(r[0], r[1]): r[-1] for r in rows} == {("/a", "mobile"): "ok", ("/a", "desktop"): "ok",
                                                   ("/b", "mobile"): "FAIL", ("/b", "desktop"): "FAIL"}


def test_a_page_below_its_row_is_measured_twice_more_and_the_median_counts(monkeypatch, tmp_path):
    runs = iter([0.8, 0.95, 0.9, 1.0, 0.7, 0.9, 0.8, 0.5])
    monkeypatch.setattr(run, "one_run", lambda url, form, chrome, work: scores_of(seo=next(runs)))
    row = scores_of(seo=0.9)
    assert run.measure("u", "mobile", "chrome", row, False, tmp_path) == scores_of(seo=0.9)  # 0.8 .95 .9
    assert run.measure("u", "mobile", "chrome", row, False, tmp_path) == scores_of(seo=1.0)  # one run
    assert run.measure("u", "mobile", "chrome", None, True, tmp_path) == scores_of(seo=0.8)  # record: 3
    monkeypatch.setattr(run, "one_run", lambda url, form, chrome, work: scores_of(performance=next(runs)))
    assert run.measure("u", "mobile", "chrome", row, False, tmp_path) == scores_of(performance=0.5)
    assert next(runs, "all used") == "all used"  # a performance drop alone takes no more runs


@pytest.mark.parametrize("record, runs", [
    (True, [None, None, 1.0]),      # record: one good run of three
    (True, [1.0, 1.0, None]),
    (False, [None]),                # check: a failed first run takes no more runs
    (False, [0.98, None, 1.0]),     # check: below the row, one of the two more fails
])
def test_a_failed_run_among_the_runs_a_page_form_needs_is_no_result(monkeypatch, tmp_path, record, runs):
    left = iter(runs)
    monkeypatch.setattr(run, "one_run", lambda url, form, chrome, work:
                        None if (v := next(left)) is None else scores_of(seo=v))
    assert run.measure("u", "mobile", "chrome", scores_of(seo=0.99), record, tmp_path) is None
    assert next(left, "all used") == "all used"


PINNED = (repo_paths.REPO / "testlab" / "lighthouse" / "chrome-version").read_text().strip()


def fake_lighthouse(seen: dict, score: float | None = 1.0):
    """subprocess.run as Lighthouse: writes the report (every category at `score`) to --output-path; `seen` keeps
    the CHROME_PATH and the arguments it was given."""
    def fake_run(args, **kw):
        seen["chrome"], seen["args"] = kw["env"]["CHROME_PATH"], args
        out = next(a.split("=", 1)[1] for a in args if a.startswith("--output-path="))
        report = {"categories": {c: {"score": score} for c in run.CATS}}
        open(out, "w").write(json.dumps(report))
        return subprocess.CompletedProcess(args, 0)
    return fake_run


def test_lighthouse_is_given_the_chrome_in_chrome_path(monkeypatch, tmp_path):
    seen: dict = {}
    monkeypatch.setattr(run.subprocess, "run", fake_lighthouse(seen))
    assert run.one_run("http://x/a", "mobile", "/opt/cft/chrome", tmp_path) == FULL
    assert seen["chrome"] == "/opt/cft/chrome"


def test_only_the_desktop_form_runs_with_the_desktop_preset(monkeypatch, tmp_path):
    seen: dict = {}
    monkeypatch.setattr(run.subprocess, "run", fake_lighthouse(seen))
    for form in run.FORMS:
        run.one_run("http://x/a", form, "/opt/cft/chrome", tmp_path)
        assert ("--preset=desktop" in seen["args"]) == (form == "desktop"), form


def test_a_run_with_a_category_without_a_score_is_no_result_and_says_so(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(run.subprocess, "run", fake_lighthouse({}, score=None))
    assert run.one_run("http://x/a", "mobile", "/opt/cft/chrome", tmp_path) is None
    assert capsys.readouterr().err.splitlines()[-1] == "mobile http://x/a: run failed: a category has no score"


def fake_chrome(path, version: str):
    path.write_text(f"#!/bin/sh\necho 'Google Chrome for Testing {version}'\n")
    path.chmod(0o755)
    return path


def test_a_shard_refuses_a_chrome_that_is_not_the_pinned_one(tmp_path):
    pages = tmp_path / "pages.txt"
    pages.write_text("/a\n")
    same_major = PINNED.rsplit(".", 1)[0] + ".99999"            # a system Chrome of the same major, another build
    for chrome in (fake_chrome(tmp_path / "other", same_major), tmp_path / "missing"):
        with pytest.raises(SystemExit) as stop:
            run.main(["--pages", str(pages), "--record", "--chrome-path", str(chrome), "--out", str(tmp_path / "o")])
        assert stop.value.code == 2


def test_a_shard_measures_its_own_lines_and_a_record_without_a_result_fails(monkeypatch, tmp_path):
    pages = tmp_path / "pages.txt"
    pages.write_text("/a\n/b\n/c\n/d\n")
    chrome = fake_chrome(tmp_path / "chrome", PINNED)
    measured = []

    def fake_one_run(url, form, chrome, work):
        measured.append((url, form))
        return None if (url, form) == ("http://lab/d", "desktop") else scores_of()

    monkeypatch.setattr(run, "one_run", fake_one_run)
    shard = ["--pages", str(pages), "--shard", "1/2", "--base-url", "http://lab", "--chrome-path", str(chrome)]
    assert run.main([*shard, "--record", "--out", str(tmp_path / "rec")]) == 1
    assert sorted(set(measured)) == [(f"http://lab{k}", f) for k in ("/b", "/d") for f in ("desktop", "mobile")]
    assert json.loads((tmp_path / "rec" / "results.json").read_text()) == {"/b": both(), "/d": {"mobile": FULL}}


def test_a_failed_lighthouse_run_is_no_result_and_names_its_error(monkeypatch, tmp_path, capsys):
    def failing_run(args, **kw):
        raise subprocess.CalledProcessError(1, args, stderr=b"starting\nRuntime error encountered: NO_FCP\n")
    monkeypatch.setattr(run.subprocess, "run", failing_run)
    assert run.one_run("http://x/a", "mobile", "/opt/cft/chrome", tmp_path) is None
    assert "Runtime error encountered: NO_FCP" in capsys.readouterr().err.splitlines()[-1]
