"""Lighthouse release check: every page of pages.txt, mobile + desktop, against its recorded scores.

One shard (`--shard i/n`) takes the pages.txt lines i, i+n, ... and writes OUT/results.json + OUT/table.md;
`--merge DIR` joins the shards' results.json files below DIR into one table (the release record) and, with
`--record`, into scores.json. Check mode: one run per page-form, a page-form below its recorded row in a judged
category gets two more runs and the median of the three counts. Record mode: three runs, the median is recorded.
A failed run is no result: the page-form then has none and fails.

Compare rule: an accessibility, best-practices or SEO score below its recorded one fails. Performance depends on the
host: it is recorded and shown, never judged. A row's reason only says why the RECORDED score is below 1.00 and never
excuses a further drop. A lower judged score is accepted only through a reviewed re-record of scores.json.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CATS = ("performance", "accessibility", "best-practices", "seo")
FORMS = ("mobile", "desktop")
JUDGED = ("accessibility", "best-practices", "seo")  # performance depends on the host: recorded + shown, never judged


def compare(results: dict, scores: dict, kinds: list[str]) -> list[str]:
    """Failures of the shard's own kinds: a missing row, a missing result, a judged score below its row."""
    failures = []
    for kind in kinds:
        for form in FORMS:
            row = scores.get(kind, {}).get(form)
            got = results.get(kind, {}).get(form)
            if row is None:
                failures.append(f"{kind} {form}: no recorded row in scores.json")
            elif got is None:
                failures.append(f"{kind} {form}: no result")
            else:
                failures += [f"{kind} {form}: {cat} {got[cat]} below recorded {row[cat]}"
                             for cat in JUDGED if got[cat] < row[cat]]
    return failures


def merge(tables: list[dict], kinds: list[str]) -> tuple[dict, list[str]]:
    """Join the shards' results; a kind in two shards or a kind x form in none is an error (a lost shard = red)."""
    merged: dict = {}
    errors = []
    for table in tables:
        for kind, forms in table.items():
            if kind in merged:
                errors.append(f"{kind}: in more than one shard")
            else:
                merged[kind] = forms
    errors += [f"{kind} {form}: in no shard" for kind in kinds for form in FORMS
               if form not in merged.get(kind, {})]
    return merged, errors


def one_run(url: str, form: str, chrome: str, work: Path) -> dict | None:
    """The four category scores of one Lighthouse run, or None when it failed. Lighthouse takes its Chrome from
    CHROME_PATH (it has no flag for it) and falls back to the system Chrome when that is not an executable file."""
    raw = work / "raw.json"
    raw.unlink(missing_ok=True)
    args = [str(HERE / "node_modules" / ".bin" / "lighthouse"), url, "--quiet", "--output=json",
            f"--output-path={raw}", f"--only-categories={','.join(CATS)}",
            # --no-sandbox: Ubuntu 24.04 blocks the unprivileged user namespaces Chrome's sandbox needs.
            "--chrome-flags=--headless=new --no-sandbox"]
    if form == "desktop":
        args.append("--preset=desktop")
    try:
        subprocess.run(args, timeout=180, capture_output=True, check=True, env={**os.environ, "CHROME_PATH": chrome})
        cats = json.loads(raw.read_text())["categories"]
        got = {cat: cats[cat]["score"] for cat in CATS}
    except (subprocess.SubprocessError, OSError, ValueError, KeyError) as exc:
        tail = (getattr(exc, "stderr", None) or b"").decode(errors="replace").strip().splitlines()[-3:]
        print(f"{form} {url}: run failed: {exc}", *tail, sep="\n  ", file=sys.stderr)
        return None
    if None in got.values():
        print(f"{form} {url}: run failed: a category has no score", file=sys.stderr)
        return None
    return got


def measure(url: str, form: str, chrome: str, row: dict | None, record: bool, work: Path) -> dict | None:
    """Record: median of 3 runs. Check: 1 run, 2 more when a judged score fell below the row, median of the 3.
    A failed run makes the page-form no result (None)."""
    runs = [one_run(url, form, chrome, work) for _ in range(3 if record else 1)]
    if not record and runs[0] is not None and row is not None and any(runs[0][c] < row[c] for c in JUDGED):
        runs += [one_run(url, form, chrome, work) for _ in range(2)]
    if None in runs:
        return None
    return {cat: statistics.median(r[cat] for r in runs) for cat in CATS}


def table_md(results: dict, scores: dict, kinds: list[str], failures: list[str]) -> str:
    lines = ["| page | form | " + " | ".join(CATS) + " | recorded | verdict |",
             "|---|---|" + "---|" * len(CATS) + "---|---|"]
    for kind in kinds:
        for form in FORMS:
            got = results.get(kind, {}).get(form) or {}
            row = scores.get(kind, {}).get(form) or {}
            bad = any(f.startswith((f"{kind} {form}:", f"{kind}:")) for f in failures)
            lines.append(f"| {kind} | {form} | " + " | ".join(str(got.get(c, "-")) for c in CATS)
                         + " | " + "/".join(str(row.get(c, "-")) for c in CATS)
                         + f" | {'FAIL' if bad else 'ok'} |")
    return "\n".join(lines + [""] + [f"- {f}" for f in failures]) + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pages", type=Path, default=HERE / "pages.txt")
    ap.add_argument("--scores", type=Path, default=HERE / "scores.json")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--record", action="store_true", help="3 runs per page-form; --merge writes scores.json")
    ap.add_argument("--shard", default="0/1", help="i/n: this shard takes pages.txt lines i, i+n, ...")
    ap.add_argument("--base-url", default="http://127.0.0.1:8080")
    ap.add_argument("--chrome-path")
    ap.add_argument("--merge", type=Path, metavar="DIR", help="join the shards' results.json files below DIR")
    a = ap.parse_args(argv)
    if not a.merge:          # the pinned Chrome or none: Lighthouse would take the system Chrome without a word
        if not (a.chrome_path and os.path.isfile(a.chrome_path) and os.access(a.chrome_path, os.X_OK)):
            ap.error(f"--chrome-path {a.chrome_path!r} is not an executable file")
        pinned = (HERE / "chrome-version").read_text().strip()
        version = subprocess.run([a.chrome_path, "--version"], timeout=30, capture_output=True, text=True,
                                 check=False).stdout      # judged by its text below
        print(f"Chrome: {version.strip()}", file=sys.stderr)
        if version.split()[-1:] != [pinned]:
            ap.error(f"--chrome-path {a.chrome_path} is {version.strip()!r}, not the pinned {pinned}")
    kinds = [line.strip() for line in a.pages.read_text().splitlines() if line.strip()]
    scores = {} if a.record else json.loads(a.scores.read_text())
    a.out.mkdir(parents=True, exist_ok=True)
    if a.merge:
        tables = [json.loads(p.read_text()) for p in sorted(a.merge.rglob("results.json"))]
        results, errors = merge(tables, kinds)
        if a.record:
            (a.out / "scores.json").write_text(json.dumps(results, indent=1, sort_keys=True) + "\n")
    else:
        i, n = (int(x) for x in a.shard.split("/"))
        kinds = kinds[i::n]
        results = {}
        with tempfile.TemporaryDirectory(dir=a.out) as work:
            for kind in kinds:
                for form in FORMS:
                    got = measure(a.base_url + kind, form, a.chrome_path, scores.get(kind, {}).get(form),
                                  a.record, Path(work))
                    if got is not None:
                        results.setdefault(kind, {})[form] = got
        (a.out / "results.json").write_text(json.dumps(results, indent=1, sort_keys=True) + "\n")
        errors = []
    if a.record:      # a record needs every page-form measured; the reviewed scores.json diff judges the values
        failures = errors + [f"{kind} {form}: no result" for kind in kinds for form in FORMS
                             if form not in results.get(kind, {})]
    else:
        failures = errors + compare(results, scores, kinds)
    (a.out / "table.md").write_text(table_md(results, scores, kinds, failures))
    print(f"{len(kinds) * len(FORMS)} page-forms, {len(failures)} failures", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
