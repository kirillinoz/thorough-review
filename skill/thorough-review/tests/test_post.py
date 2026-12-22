"""Tests for post.py: selection, the PR-author format, recording, refusals. gh is a stub here.

Run: python3 -m unittest discover -s skill/thorough-review/tests
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_scripts import DIFF  # noqa: E402

STUB_GH = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
entry = {"args": args}
if "--input" in args:
    entry["input"] = json.load(open(args[args.index("--input") + 1]))
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(entry) + "\n")
if args[:2] == ["pr", "view"]:
    print(json.dumps({"headRefOid": os.environ.get("STUB_HEAD", "a" * 40), "state": "OPEN"}))
elif args[:1] == ["api"]:
    if os.environ.get("STUB_FAIL"):
        print("gh: Unprocessable Entity (HTTP 422)", file=sys.stderr)
        sys.exit(1)
    print(json.dumps({"id": 777, "html_url": "https://github.com/acme/shop/pull/7#pullrequestreview-777"}))
'''


def finding(rid, **over):
    name = "bug-" + rid[1:]  # row text must not contain the F-number, so leaks are detectable
    base = {"id": rid, "title": name, "severity": "medium", "file": "src/cart.ts", "line": 12,
            "end_line": 12, "found_by": {"claude": [], "codex": []}, "reproduced": "yes",
            "evidence": "ran a test", "problem": f"problem {name}", "repro": f"repro {name}",
            "fix": f"fix {name}", "suggestion": ""}  # fmt: skip
    return {**base, **over}


class PostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(os.path.realpath(self.tmp.name))
        self.run_dir = base / ".thorough-review" / "pr-7-x"
        self.run_dir.mkdir(parents=True)
        bin_dir = base / "bin"
        bin_dir.mkdir()
        (bin_dir / "gh").write_text(STUB_GH)
        (bin_dir / "gh").chmod(0o755)
        self.log = base / "gh.log"
        self.env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "STUB_LOG": str(self.log)}
        self.context = {
            "mode": "pr", "run_id": "pr-7-x", "run_dir": str(self.run_dir), "repo_root": str(base),
            "repo": "acme/shop", "branch": "feat", "head": "a" * 40, "base_ref": "origin/main",
            "merge_base": "b" * 40, "diff_cmd": "git diff",
            "pr": {"number": 7, "title": "Cart", "url": "https://github.com/acme/shop/pull/7"},
            "diff": {"files": 3, "additions": 6, "deletions": 4, "patch_lines": 40},
            "workers": [{"key": "claude", "label": "Claude", "model": "m", "effort": "e"},
                        {"key": "codex", "label": "Codex", "model": "m", "effort": "e"}],
            "warnings": [],
        }  # fmt: skip
        self.write("context.json", self.context)
        (self.run_dir / "diff.patch").write_text(DIFF)
        self.write("findings-claude.json", {"findings": [{"id": "C1"}]})
        self.write("findings-codex.json", {"findings": [{"id": "X1"}]})
        # Ten findings; F1 on lines in the diff, F9 refuted, F10 on a file outside the diff.
        rows = [finding("F1", line=43, end_line=44, severity="high",
                        found_by={"claude": ["C1"], "codex": ["X1"]})]  # fmt: skip
        rows += [finding(f"F{n}", line=13) for n in range(2, 9)]
        rows += [finding("F9", reproduced="refuted", evidence="src/cart.ts:40 guards it"),
                 finding("F10", file="src/other.ts", line=5, end_line=5, reproduced="no")]  # fmt: skip
        self.write("review.json", {"reviewers": {"claude": "ok", "codex": "ok"}, "findings": rows})

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, value):
        (self.run_dir / name).write_text(json.dumps(value))

    def rows(self):
        return {r["id"]: r for r in json.loads((self.run_dir / "review.json").read_text())["findings"]}

    def post(self, *args):
        result = subprocess.run([sys.executable, str(SCRIPTS / "post.py"), str(self.run_dir), *args],
                                capture_output=True, text=True, env=self.env)  # fmt: skip
        return result

    def gh_calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def posted_payload(self):
        return next(c["input"] for c in self.gh_calls() if "input" in c)

    def test_posting_only_the_tenth_reads_as_one_issue_with_no_numbers(self):
        result = self.post("F10")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual((out["status"], out["posted"]), ("posted", ["F10"]))
        payload = self.posted_payload()
        # src/other.ts is not in the diff, so the one comment goes in the review body.
        self.assertEqual(payload["comments"], [])
        self.assertTrue(payload["body"].startswith(
            "**Review:** 1 issue, not reproduced locally (unconfirmed).\n\n---\n\n**bug-10**\n"
            "Severity: medium · Not reproduced locally (unconfirmed)"))  # fmt: skip
        shown = re.sub(r"<!--.*?-->", "", payload["body"], flags=re.S)
        for internal in ["F10", "[F", "Claude", "Codex", "claude", "Found by", "<table>"]:
            self.assertNotIn(internal, shown)
        # Hidden: this finding's marker, and the run marker with all ten rows, F10 marked posted.
        self.assertIn('<!-- thorough-review:finding {"v":1,"run":"pr-7-x","f":"F10","sev":"medium","rep":"no","by":[]} -->', payload["body"])
        run = json.loads(re.search(r"<!-- thorough-review:run (\{.*?\}) -->", payload["body"]).group(1))
        self.assertEqual(len(run["rows"]), 10)
        self.assertEqual([r["f"] for r in run["rows"] if r["posted"]], ["F10"])
        self.assertEqual(run["reviewers"]["codex"], {"model": "m", "effort": "e", "state": "ok"})

    def test_posting_some_counts_only_those_and_records_them(self):
        result = self.post("f1", "2,")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out["posted"], ["F1", "F2"])
        self.assertEqual(out["url"], "https://github.com/acme/shop/pull/7#pullrequestreview-777")
        api = next(c for c in self.gh_calls() if c["args"][0] == "api")
        self.assertEqual(api["args"][:5], ["api", "repos/acme/shop/pulls/7/reviews", "--method", "POST", "--input"])
        payload = api["input"]
        self.assertEqual((payload["event"], payload["commit_id"]), ("COMMENT", "a" * 40))
        self.assertTrue(payload["body"].startswith("**Review:** 2 issues, all reproduced locally.\n\n<table>"))
        self.assertEqual(payload["body"].count("<tr>"), 3)  # header + the two posted findings
        self.assertEqual([c["body"].split("\n")[0] for c in payload["comments"]], ["**bug-1**", "**bug-2**"])
        for text in [payload["body"]] + [c["body"] for c in payload["comments"]]:
            shown = re.sub(r"<!--.*?-->", "", text, flags=re.S)
            for internal in ["F1", "F2", "Claude", "Codex", "C1", "X1"]:
                self.assertNotIn(internal, shown)
        rows = self.rows()
        self.assertEqual(rows["F1"]["posted"]["url"], out["url"])
        self.assertEqual(rows["F1"]["posted"]["review_id"], 777)
        self.assertNotIn("posted", rows["F3"])

        # Again: nothing is posted twice, and --all takes only what is left (not refuted F9).
        again = json.loads(self.post("F1").stdout)
        self.assertEqual(again["status"], "nothing")
        self.assertIn("F1 was posted already", again["notes"][0])
        rest = json.loads(self.post("--all").stdout)
        self.assertEqual(rest["posted"], ["F3", "F4", "F5", "F6", "F7", "F8", "F10"])
        last = [c["input"] for c in self.gh_calls() if "input" in c][-1]
        self.assertTrue(last["body"].startswith("**Review:** 7 issues, 6 of 7 reproduced locally."))
        run = json.loads(re.search(r"<!-- thorough-review:run (\{.*?\}) -->", last["body"]).group(1))
        self.assertEqual([r["f"] for r in run["rows"] if not r["posted"]], ["F9"])  # refuted

    def test_dry_run_shows_the_exact_post_and_sends_nothing(self):
        result = self.post("F1", "F10", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.startswith(
            "Would post 2 finding(s) to https://github.com/acme/shop/pull/7 (F1, F10). Nothing posted."))  # fmt: skip
        self.assertIn("**Review:** 2 issues, 1 of 2 reproduced locally.", result.stdout)
        self.assertIn("## F1 → inline on `src/cart.ts`, lines 43-44 (RIGHT side)", result.stdout)
        self.assertEqual(self.gh_calls(), [])
        self.assertNotIn("posted", self.rows()["F1"])

    def draft(self, *findings, comments=(), **over):
        """A draft file as the viewer app writes it."""
        path = self.run_dir / "viewer.json"
        path.write_text(json.dumps({"event": "COMMENT", "summary": "", "findings": list(findings),
                                    "comments": list(comments), **over}))  # fmt: skip
        return str(path)

    def test_a_draft_posts_reworded_findings_and_own_comments_in_one_review(self):
        draft = self.draft(
            {"id": "F1", "body": "Shorter, in my own words."}, {"id": "F2", "body": None},
            comments=[
                {"id": 1, "path": "src/cart.ts", "side": "RIGHT", "start_line": 12, "line": 14,
                 "body": "Why round here?"},
                {"id": 2, "path": "src/gone.ts", "side": "LEFT", "start_line": 2, "line": 2,
                 "body": "Still imported?"},
                {"id": 3, "body": "Please add a changelog entry."},
            ],
            summary="Thanks, close to done.", event="REQUEST_CHANGES",
        )  # fmt: skip
        shown = json.loads(self.post("--draft", draft, "--dry-run").stdout)
        self.assertEqual((shown["status"], shown["event"]), ("preview", "REQUEST_CHANGES"))
        self.assertEqual([c["source"] for c in shown["comments"]], ["F1", "F2", 1, 2])
        self.assertTrue(shown["bodies"]["F2"].startswith("**bug-2**"))
        self.assertEqual(self.gh_calls(), [])

        out = json.loads(self.post("--draft", draft).stdout)
        self.assertEqual((out["status"], out["posted"]), ("posted", ["F1", "F2"]))
        payload = self.posted_payload()
        self.assertEqual(payload["event"], "REQUEST_CHANGES")
        self.assertTrue(payload["body"].startswith(
            "Thanks, close to done.\n\nPlease add a changelog entry.\n\n**Review:** 2 issues"))
        first, second, own, removed = payload["comments"]
        self.assertTrue(first["body"].startswith("Shorter, in my own words.\n\n<!-- "))
        self.assertTrue(second["body"].startswith("**bug-2**"))
        self.assertEqual(own, {"path": "src/cart.ts", "side": "RIGHT", "start_side": "RIGHT",
                               "start_line": 12, "line": 14, "body": "Why round here?"})
        self.assertEqual(removed, {"path": "src/gone.ts", "side": "LEFT", "line": 2,
                                   "body": "Still imported?"})
        # What the preview showed is what went out.
        self.assertEqual([c["body"] for c in shown["comments"]],
                         [re.sub(r"\n*<!--.*?-->", "", c["body"], flags=re.S)
                          for c in payload["comments"]])  # fmt: skip
        self.assertIn("posted", self.rows()["F1"])

    def test_own_comments_can_be_posted_without_any_finding(self):
        (self.run_dir / "review.json").unlink()
        comment = {"id": 1, "path": "src/cart.ts", "side": "LEFT", "start_line": 41, "line": 41,
                   "body": "Keep this."}  # fmt: skip
        out = json.loads(self.post("--draft", self.draft(comments=[comment])).stdout)
        self.assertEqual((out["status"], out["posted"]), ("posted", []))
        payload = self.posted_payload()
        self.assertNotIn("**Review:**", payload["body"])
        self.assertEqual(payload["comments"][0]["side"], "LEFT")
        self.assertFalse((self.run_dir / "review.json").exists())

    def test_a_draft_that_cannot_be_posted_as_it_is_says_why(self):
        off = {"id": 1, "path": "src/cart.ts", "side": "RIGHT", "start_line": 14, "line": 43,
               "body": "Spans two hunks."}  # fmt: skip
        result = self.post("--draft", self.draft(comments=[off]))
        self.assertEqual(json.loads(result.stdout)["problems"],
                         ["The comment on src/cart.ts:14-43 is not on lines of the diff."])
        self.assertIn("F9 was refuted", self.post("--draft", self.draft({"id": "F9"})).stdout)
        nothing = json.loads(self.post("--draft", self.draft()).stdout)
        self.assertEqual(nothing["status"], "nothing")
        mention = self.draft({"id": "F2", "body": "Same as F1."})
        notes = json.loads(self.post("--draft", mention, "--dry-run").stdout)["notes"]
        self.assertIn("the text of F2 mentions F1", notes[0])
        self.assertEqual(self.gh_calls(), [])

    def test_refused_requests_post_nothing(self):
        cases = [
            (("F9",), "F9 was refuted, so it is not a bug: src/cart.ts:40 guards it"),
            (("F11",), "'F11' is not a finding of this review"),
            (("F1", "--all"), "not both"),
            ((), "not both"),
        ]
        for args, expected in cases:
            result = self.post(*args)
            self.assertEqual(result.returncode, 1, args)
            self.assertIn(expected, result.stdout, args)
        self.assertEqual(self.gh_calls(), [])

    def test_refuses_while_the_review_runs_and_without_a_pull_request(self):
        (self.run_dir.parent / "ACTIVE").write_text("pr-7-x\n")
        self.assertIn("still running", self.post("F1").stdout)
        (self.run_dir.parent / "ACTIVE").unlink()
        self.write("context.json", {**self.context, "pr": None, "repo": None, "mode": "local"})
        self.assertIn("no pull request", self.post("F1").stdout)
        self.assertEqual(self.gh_calls(), [])

    def test_text_that_names_another_finding_is_refused(self):
        review = json.loads((self.run_dir / "review.json").read_text())
        review["findings"][1]["fix"] = "Same root cause as F1 and F10; fix that first (F12 is unrelated)."
        self.write("review.json", review)
        result = self.post("F2")
        self.assertEqual(result.returncode, 1)
        self.assertIn("the text of F2 mentions F1, F10.", json.loads(result.stdout)["message"])
        self.assertEqual(self.gh_calls(), [])
        self.assertEqual(json.loads(self.post("F2", "--keep-mentions").stdout)["status"], "posted")

    def test_a_github_refusal_records_nothing(self):
        self.env["STUB_FAIL"] = "1"
        result = self.post("F1")
        self.assertEqual(result.returncode, 1)
        out = json.loads(result.stdout)
        self.assertIn("nothing was posted", out["message"])
        self.assertIn("422", out["details"])
        self.assertNotIn("posted", self.rows()["F1"])

    def test_new_commits_on_the_pr_are_mentioned(self):
        self.env["STUB_HEAD"] = "c" * 40
        out = json.loads(self.post("F2").stdout)
        self.assertEqual(out["status"], "posted")
        self.assertTrue(any("new commits since the review" in n for n in out["notes"]))
        self.assertEqual(self.posted_payload()["commit_id"], "a" * 40)


if __name__ == "__main__":
    unittest.main()
