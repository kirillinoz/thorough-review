"""Tests for stats.py, over a stand-in gh serving fixture PRs and reviews.

Run: python3 -m unittest discover -s skill/thorough-review/tests
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import render  # noqa: E402

STUB_GH = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
fixture = json.load(open(os.environ["STUB_FIXTURE"]))
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
if args[:2] == ["api", "user"]:
    print(json.dumps({"login": "me"}))
    sys.exit(0)
path = next(a for a in args if a.startswith("repos/"))
if path.endswith("/pulls"):
    page = int(next(a for a in args if a.startswith("page=")).split("=")[1])
    print(json.dumps(fixture["pulls"][(page - 1) * 100: page * 100]))
elif path.endswith("/reviews"):
    number = path.split("/")[-2]
    jq = args[args.index("--jq") + 1]
    login = jq.split('"')[1]
    print(json.dumps([r["body"] for r in fixture["reviews"].get(number, []) if r["login"] == login]))
'''

REVIEWERS = {"claude": {"model": "claude-opus-5-5", "effort": "xhigh", "state": "ok"},
             "codex": {"model": "gpt-6.2-sol", "effort": "xhigh", "state": "ok"},
             "antigravity": {"model": "gemini-4-hydrogen-xhigh", "state": "ok"}}  # fmt: skip


def run(run_id, pr, rows, reviewers=REVIEWERS):
    return {"v": 1, "run": run_id, "pr": pr, "head": "a" * 40, "reviewers": reviewers, "rows": rows}


def body(marker):
    return "**Review:** 1 issue, reproduced locally.\n\n" + render.hidden("run", marker)


class StatsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        bin_dir = base / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(STUB_GH)
        (bin_dir / "gh").chmod(0o755)
        self.fixture = base / "fixture.json"
        self.log = base / "gh.log"
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
                    "STUB_FIXTURE": str(self.fixture), "STUB_LOG": str(self.log)}  # fmt: skip
        first = run("pr-1-a", 1, [
            {"f": "F1", "sev": "high", "rep": "yes", "by": ["claude", "codex"], "posted": True},
            {"f": "F2", "sev": "low", "rep": "refuted", "by": ["codex"], "posted": False},
            {"f": "F3", "sev": "medium", "rep": "yes", "by": ["antigravity"], "posted": False},
            {"f": "F4", "sev": "critical", "rep": "yes", "by": [], "posted": False}])  # fmt: skip
        later = json.loads(json.dumps(first))
        later["rows"][2]["posted"] = True  # "post the rest" in a second review
        failed = {**REVIEWERS, "claude": {"model": "claude-opus-5-5", "effort": "xhigh",
                                          "state": "failed: agent did not start"}}  # fmt: skip
        second = run("pr-2-b", 2, [
            {"f": "F1", "sev": "medium", "rep": "no", "by": ["codex", "antigravity"], "posted": True}],
            failed)  # fmt: skip
        self.fixture.write_text(json.dumps({
            "pulls": [{"number": 2, "updated_at": "2026-12-05T10:00:00Z"},
                      {"number": 1, "updated_at": "2026-12-01T10:00:00Z"},
                      {"number": 9, "updated_at": "2025-01-01T10:00:00Z"}],
            "reviews": {
                "1": [{"login": "me", "body": body(first)}, {"login": "me", "body": body(later)},
                      {"login": "someone", "body": body(run("pr-1-z", 1, [
                          {"f": "F1", "sev": "high", "rep": "yes", "by": ["claude"], "posted": True}]))}],
                "2": [{"login": "me", "body": "LGTM"}, {"login": "me", "body": body(second)}],
                "9": [{"login": "me", "body": body(run("pr-9-old", 9, []))}],
            },
        }))  # fmt: skip

    def tearDown(self):
        self.tmp.cleanup()

    def stats(self, *args):
        result = subprocess.run([sys.executable, str(SCRIPTS / "stats.py"), *args],
                                capture_output=True, text=True, env=self.env)  # fmt: skip
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_counts_per_reviewer_from_the_markers_in_posted_reviews(self):
        out = json.loads(self.stats("--repo", "acme/shop", "--since", "2026-11-01", "--json"))
        self.assertEqual(sorted(r["run"] for r in out["runs"]), ["pr-1-a", "pr-2-b"])  # own, recent
        groups = {g["reviewer"]: g for g in out["reviewers"]}
        claude, codex, agy = groups["claude"], groups["codex"], groups["antigravity"]
        self.assertEqual((claude["runs"], claude["failed"], claude["found"], claude["caught"], claude["confirmed"]),
                         (1, 1, 1, 1, 3))  # fmt: skip
        self.assertEqual((codex["runs"], codex["found"], codex["high"], codex["low"], codex["medium"]),
                         (2, 3, 1, 1, 1))  # fmt: skip
        self.assertEqual((codex["reproduced"], codex["refuted"], codex["unconfirmed"], codex["only"]), (1, 1, 1, 1))
        self.assertEqual((agy["found"], agy["only"], agy["caught"], agy["posted"]), (2, 1, 1, 2))
        self.assertEqual(agy["model"], "gemini-4-hydrogen-xhigh")
        # A run posted in two reviews counts once, with what either review posted.
        first = next(r for r in out["runs"] if r["run"] == "pr-1-a")
        self.assertEqual([r["f"] for r in first["rows"] if r["posted"]], ["F1", "F3"])

    def test_table(self):
        out = self.stats("--repo", "acme/shop", "--since", "2026-11-01")
        self.assertIn("| Reviewer | Model | Runs | Found | Critical | High | Medium | Low | Reproduced |", out)
        self.assertIn("| codex | `gpt-6.2-sol (xhigh)` | 2 | 3 | 0 | 1 | 1 | 1 | 1 (33%) | 1 (33%) | 1 | 1 of 3 (33%) |", out)
        self.assertIn("| claude | `claude-opus-5-5 (xhigh)` | 1 (+1 failed) | 1 |", out)
        self.assertIn("2 runs on 2 PRs · 5 findings · 3 reproduced · 1 refuted · 3 posted · 1 found only while reproducing", out)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertFalse(any("POST" in c or "--method" in c for c in calls))  # read only
        self.assertFalse(any("repos/acme/shop/pulls/9/reviews" in c for c in calls))  # too old

    def test_local_run_folders_count_too(self):
        workspace = Path(self.tmp.name) / "ws"
        run_dir = workspace / ".thorough-review" / "pr-3-c"
        run_dir.mkdir(parents=True)
        workers = [{"key": "claude", "model": "claude-opus-5-5", "effort": "xhigh"},
                   {"key": "antigravity", "model": "gemini-4-hydrogen-xhigh", "effort": None}]  # fmt: skip
        (run_dir / "context.json").write_text(json.dumps(
            {"run_id": "pr-3-c", "pr": {"number": 3}, "head": "b" * 40, "workers": workers}))
        (run_dir / "review.json").write_text(json.dumps({"reviewers": {"claude": "ok", "antigravity": "ok"}, "findings": [
            {"id": "F1", "severity": "high", "reproduced": "yes", "found_by": {"claude": [], "antigravity": ["A1"]}}]}))
        out = json.loads(self.stats("--local", str(workspace), "--json"))
        self.assertEqual([r["run"] for r in out["runs"]], ["pr-3-c"])
        groups = {g["reviewer"]: g for g in out["reviewers"]}
        self.assertEqual((groups["antigravity"]["found"], groups["claude"]["found"]), (1, 0))
        self.assertEqual(groups["claude"]["confirmed"], 1)

    def test_no_markers_says_so(self):
        self.fixture.write_text(json.dumps({"pulls": [{"number": 1, "updated_at": "2026-12-01T00:00:00Z"}],
                                            "reviews": {"1": [{"login": "me", "body": "LGTM"}]}}))
        out = self.stats("--repo", "acme/shop", "--since", "2026-11-01")
        self.assertIn("No thorough-review markers found in 1 PRs of acme/shop", out)


if __name__ == "__main__":
    unittest.main()
