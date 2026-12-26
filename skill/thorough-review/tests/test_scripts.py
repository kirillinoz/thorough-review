"""Tests for the thorough-review scripts. Run: python3 -m unittest discover -s skill/thorough-review/tests"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import common  # noqa: E402
import guard_local_only as guard  # noqa: E402
import render  # noqa: E402
import start_workers  # noqa: E402

DIFF = """\
diff --git a/src/cart.ts b/src/cart.ts
index 1111111..2222222 100644
--- a/src/cart.ts
+++ b/src/cart.ts
@@ -10,6 +10,8 @@ export function total(items) {
   let sum = 0
   for (const item of items) {
-    sum += item.price
+    sum += item.price * item.qty
+    // rounding
+    sum = Math.round(sum)
   }
   return sum
 }
@@ -40,3 +42,4 @@ export function discount(total, percent) {
   if (percent < 0) throw new Error('negative')
-  return total * (1 - percent / 100)
+  const off = percent
+  return total - off
 }
diff --git a/db/schema.sql b/db/schema.sql
index 3333333..4444444 100644
--- a/db/schema.sql
+++ b/db/schema.sql
@@ -1,3 +1,3 @@
 CREATE TABLE cart (
--- old comment
+-- new comment
   id INT
diff --git a/src/gone.ts b/src/gone.ts
deleted file mode 100644
index 5555555..0000000
--- a/src/gone.ts
+++ /dev/null
@@ -1,2 +0,0 @@
-export const a = 1
-export const b = 2
"""


def run_guard(event, *flags):
    """What the hook answers to an agent's event."""
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "guard_local_only.py"), *flags], input=json.dumps(event),
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip


class GuardTest(unittest.TestCase):
    def test_refuses_what_leaves_the_machine(self):
        for command in [
            "git push",
            "git -C /repo push origin HEAD",
            "cd app && git push --force-with-lease",
            "gh pr comment 12 --body hi",
            "gh pr review 12 --approve",
            "gh pr merge 12",
            "gh issue create --title x",
            "gh api repos/o/r/pulls/1/reviews --method POST --input comments.json",
            "gh api repos/o/r/issues/1/comments -f body=hi",
            "gh workflow run deploy.yml",
            "npm publish",
            "docker push ghcr.io/o/app:1",
            "terraform apply -auto-approve",
            "vercel --prod",
            "fly deploy",
            "ssh deploy@prod.example.com uptime",
            "aws s3 ls s3://bucket",
            "kubectl apply -f k8s/",
            "psql postgres://app:pw@db.prod.example.com:5432/app -c 'select 1'",
            "psql -h 10.0.4.12 -U app app",
            "curl -X POST https://api.example.com/v1/orders -d '{}'",
            "curl --data '{}' https://staging.example.com/hook",
            "orca slack post --channel dev --text hi",
        ]:
            with self.subTest(command=command):
                self.assertIsNotNone(guard.violation(command))

    def test_allows_local_work_and_reads(self):
        for command in [
            "git status --short",
            "git stash push -m x",  # local, and SKILL.md forbids it by instruction, not here
            "git fetch origin main",
            "git diff abc..def",
            "gh pr view 12 --json title",
            "gh pr diff 12",
            "gh api repos/o/r/pulls/12/files --paginate",
            "gh api -X GET search/code -f q=foo",
            "npx vitest run src/cart.test.ts",
            "npm ci",
            "pnpm install --frozen-lockfile",
            "uv run pytest tests/test_cart.py -k discount",
            "docker compose up -d db",
            "docker compose down",
            "psql postgres://app:pw@localhost:5432/app -c 'select 1'",
            "psql -h 127.0.0.1 -U app app",
            "psql -h db -U app app",
            "curl -X POST http://localhost:3000/api/cart -d '{}'",
            "curl -s https://registry.npmjs.org/vitest",
            "aws --endpoint-url http://localhost:4566 s3 ls",
            "kubectl --context kind-dev apply -f k8s/",
            "kubectl get pods",
            "npx playwright test --project=chromium",
            "python3 scripts/render.py .thorough-review/pr-1 --final",
            "orca orchestration worker-start --spec-file s.md --agent codex",
            "ls ~/.ssh",
        ]:
            with self.subTest(command=command):
                self.assertIsNone(guard.violation(command))

    def test_hook_is_silent_without_an_active_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            event = {"tool_name": "Bash", "tool_input": {"command": "git push"}, "cwd": tmp}
            run = lambda: subprocess.run(  # noqa: E731
                [sys.executable, str(SCRIPTS / "guard_local_only.py")],
                input=json.dumps(event), capture_output=True, text=True, check=True,
            ).stdout  # fmt: skip
            self.assertEqual(run(), "")
            marker = Path(tmp) / ".thorough-review"
            marker.mkdir()
            (marker / "ACTIVE").write_text("pr-1\n")
            decision = json.loads(run())["hookSpecificOutput"]
            self.assertEqual(decision["permissionDecision"], "deny")
            self.assertIn("git push", decision["permissionDecisionReason"])

    def test_antigravity_is_refused_in_its_own_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            runs = Path(tmp) / ".thorough-review"
            runs.mkdir()
            (runs / "ACTIVE").write_text("pr-1\n")

            def hook(command, name="run_command", **where):
                call = {"name": name, "args": {"CommandLine": command}}
                return run_guard({"toolCall": call, "hookEventName": "PreToolUse", **where})

            for where in ({"cwd": tmp}, {"cwd": "", "workspacePaths": [tmp]}):
                answer = json.loads(hook("git push", **where))
                self.assertEqual(answer["decision"], "deny")
                self.assertIn("git push", answer["reason"])
            self.assertEqual(hook("git status", cwd=tmp), "")
            self.assertEqual(hook("git push", name="view_file", cwd=tmp), "")

    def test_strange_input_is_ignored(self):
        for event in ([], {}, {"toolCall": {"name": "run_command"}}, {"tool_name": "Bash"}):
            with self.subTest(event=event):
                self.assertEqual(run_guard(event), "")

    def test_a_mark_counts_once_and_not_forever(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            start = f"python3 {SCRIPTS}/prepare.py 7"
            self.assertFalse(common.guard_ran(tmp))
            run_guard({"tool_name": "Bash", "tool_input": {"command": "python3 prepare.py"}, "cwd": tmp})
            self.assertFalse(common.guard_ran(tmp), "a prepare.py of the project itself")
            run_guard({"tool_name": "Bash", "tool_input": {"command": start}, "cwd": tmp})
            self.assertTrue(common.guard_ran(tmp))
            self.assertFalse(common.guard_ran(tmp))
            for text in (str(time.time() - common.GUARD_MARK_LASTS_S - 1), str(time.time() + 99), "x"):
                common.guard_mark(tmp).write_text(text)
                self.assertFalse(common.guard_ran(tmp), text)
            self.assertFalse(common.guard_ran(os.path.dirname(os.path.realpath(tmp))))


class AnchorTest(unittest.TestCase):
    def setUp(self):
        self.files = render.parse_diff(DIFF)

    def test_parses_hunks_and_ignores_sql_comment_lines_that_look_like_headers(self):
        self.assertEqual(sorted(self.files), ["db/schema.sql", "src/cart.ts", "src/gone.ts"])
        first, second = self.files["src/cart.ts"]
        self.assertEqual(first["right"], [10, 11, 12, 13, 14, 15, 16, 17])
        self.assertEqual(first["added"], {12, 13, 14})
        self.assertEqual(second["right"], [42, 43, 44, 45])
        self.assertEqual(self.files["db/schema.sql"][0]["right"], [1, 2, 3])
        self.assertEqual(self.files["db/schema.sql"][0]["added"], {2})

    def test_inline_range_inside_one_hunk_is_exact(self):
        anchor = render.resolve_anchor(self.files, "src/cart.ts", 43, 44)
        self.assertEqual(anchor, {"kind": "inline", "line": 44, "exact": True, "start_line": 43})
        self.assertEqual(render.resolve_anchor(self.files, "src/cart.ts", 12),
                         {"kind": "inline", "line": 12, "exact": True})  # fmt: skip

    def test_range_running_out_of_the_hunk_pins_one_line_without_suggestion(self):
        anchor = render.resolve_anchor(self.files, "src/cart.ts", 16, 30)
        self.assertEqual(anchor, {"kind": "inline", "line": 16, "exact": False})

    def test_line_outside_the_diff_pins_to_the_nearest_changed_line(self):
        anchor = render.resolve_anchor(self.files, "src/cart.ts", 30)
        self.assertEqual(anchor["kind"], "nearest")
        self.assertEqual(anchor["line"], 42)
        self.assertEqual(anchor["distance"], 12)
        self.assertFalse(anchor["exact"])

    def test_file_outside_the_diff_or_deleted_is_a_general_comment(self):
        self.assertEqual(render.resolve_anchor(self.files, "src/other.ts", 5), {"kind": "general"})
        self.assertEqual(render.resolve_anchor(self.files, "src/gone.ts", 1), {"kind": "general"})
        self.assertEqual(render.resolve_anchor(self.files, None, None), {"kind": "general"})


def finding(**over):
    base = {
        "id": "F1", "title": "discount subtracts the percentage as an amount", "severity": "high",
        "file": "src/cart.ts", "line": 43, "end_line": 44,
        "found_by": {"claude": ["C1"], "codex": ["X2"]},
        "reproduced": "yes", "evidence": "vitest: expected 180, received 190",
        "problem": "discount(200, 10) returns 190 instead of 180.",
        "severity_reason": "Every order with a percentage coupon is overcharged.",
        "repro": "`npx vitest run src/cart.repro.test.ts`", "fix": "Multiply by (1 - percent / 100).",
        "suggestion": "  return total * (1 - percent / 100)",
        "cause": "introduced", "cause_reason": "discount is new here.", "fix_size": "small",
    }  # fmt: skip
    return {**base, **over}


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp.name) / ".thorough-review" / "pr-7-x"
        self.run_dir.mkdir(parents=True)
        (self.run_dir / "diff.patch").write_text(DIFF)
        (self.run_dir / "status-before.txt").write_text("")
        (self.run_dir.parent / "ACTIVE").write_text("pr-7-x\n")
        self.context = {
            "mode": "pr", "run_dir": str(self.run_dir), "repo_root": self.tmp.name,
            "repo": "acme/shop", "branch": "feat/cart", "head": "a" * 40, "base_ref": "origin/main",
            "merge_base": "b" * 40, "diff_cmd": "git diff -M b a",
            "pr": {"number": 7, "title": "Cart totals", "url": "https://github.com/acme/shop/pull/7"},
            "diff": {"files": 3, "additions": 6, "deletions": 4, "patch_lines": 40},
            "workers": [
                {"key": "claude", "label": "Claude", "model": "claude-opus-5-5", "effort": "xhigh"},
                {"key": "codex", "label": "Codex", "model": "gpt-6.2-sol", "effort": "xhigh"},
            ],
            "warnings": [],
        }  # fmt: skip
        self.write("context.json", self.context)
        self.write("findings-claude.json", {"findings": [{"id": "C1"}, {"id": "C2"}]})
        self.write("findings-codex.json", {"findings": [{"id": "X1"}, {"id": "X2"}]})

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, value):
        (self.run_dir / name).write_text(json.dumps(value))

    def render(self, *flags):
        return subprocess.run([sys.executable, str(SCRIPTS / "render.py"), str(self.run_dir), *flags],
                              capture_output=True, text=True)  # fmt: skip

    def full_review(self):
        return {"reviewers": {"claude": "ok", "codex": "ok"}, "findings": [
            finding(),
            finding(id="F2", title="total rounds inside the loop", severity="medium", line=14,
                    end_line=14, found_by={"claude": ["C2"], "codex": []}, reproduced="no",
                    evidence="3 inputs tried, sums matched", suggestion=""),
            finding(id="F3", title="schema comment | pipe", severity="low", file="src/cart.ts",
                    line=30, end_line=30, found_by={"claude": [], "codex": ["X1"]},
                    reproduced="refuted", evidence="src/cart.ts:28 guards it", suggestion=""),
        ]}  # fmt: skip

    def test_refuses_to_drop_a_worker_finding(self):
        review = self.full_review()
        review["findings"].pop()  # X1 is now in no row
        self.write("review.json", review)
        result = self.render()
        self.assertEqual(result.returncode, 1)
        self.assertIn("Codex findings not in the matrix: X1", result.stderr)

    def test_refuses_pending_and_missing_evidence_unless_draft(self):
        review = self.full_review()
        review["findings"][0].update(reproduced="pending", evidence="")
        review["findings"][1]["evidence"] = ""
        self.write("review.json", review)
        result = self.render()
        self.assertEqual(result.returncode, 1)
        self.assertIn("F1: reproduction is still pending", result.stderr)
        self.assertIn("F2: `evidence` is empty", result.stderr)
        review["findings"][1]["evidence"] = "tried"
        self.write("review.json", review)
        draft = self.render("--draft")
        self.assertEqual(draft.returncode, 0, draft.stderr)
        self.assertIn("⏳ pending", draft.stdout)
        self.assertNotIn("Draft PR comments", draft.stdout)

    def test_each_severity_is_explained_and_so_is_a_change_from_the_reviewers_rating(self):
        self.write("findings-claude.json", {"findings": [{"id": "C1", "severity": "medium"},
                                                         {"id": "C2", "severity": "low"}]})  # fmt: skip
        self.write("findings-codex.json", {"findings": [{"id": "X1", "severity": "low"},
                                                        {"id": "X2", "severity": "Medium"}]})  # fmt: skip
        review = self.full_review()  # F1 high (both rated medium), F2 medium (rated low), F3 refuted
        review["findings"][0].pop("severity_reason")
        self.write("review.json", review)
        refused = self.render()
        self.assertEqual(refused.returncode, 1)
        self.assertIn("F1: `severity_reason` is empty: why high?", refused.stderr)
        self.assertIn("F1: the reviewers rated it medium and the row says high: say why in "
                      "`severity_change`", refused.stderr)  # fmt: skip
        self.assertIn("F2: the reviewers rated it low and the row says medium", refused.stderr)
        self.assertNotIn("F3", refused.stderr)  # refuted: its severity no longer matters

        draft = self.render("--draft")  # the matrix shows the change before any reason exists
        self.assertEqual(draft.returncode, 0, draft.stderr)
        self.assertIn("| high ↑ |", draft.stdout)
        self.assertIn("↑ / ↓: rated more / less severe than the reviewers did.", draft.stdout)

        review["findings"][0].update(severity_reason="Every order with a percentage coupon is "
                                     "overcharged.", severity_change="The repro overcharged every "
                                     "coupon order, not only stacked coupons.")  # fmt: skip
        review["findings"][1].update(severity="low", severity_reason="Off by one cent above 1000.")
        self.write("review.json", review)
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        report = result.stdout
        self.assertIn("| high ↑ |", report)
        self.assertIn("| F2 | total rounds inside the loop | low |", report)  # agrees: no arrow
        self.assertIn("- **Found by:** Claude (C1, rated medium), Codex (X2, rated medium)", report)
        self.assertIn("- **Why high:** Every order with a percentage coupon is overcharged.", report)
        self.assertIn("- **Raised from medium:** The repro overcharged every coupon order", report)
        self.assertIn("- **Why low:** Off by one cent above 1000.", report)
        self.assertEqual(report.count("Raised from"), 1)
        self.assertIn("see the finding for why.", report)
        posted = (self.run_dir / "comments.json").read_text()  # for the user only, never posted
        self.assertNotIn("overcharged", posted)
        self.assertNotIn("↑", posted)

    def test_each_finding_says_whether_the_change_caused_it_and_how_much_its_fix_takes(self):
        review = self.full_review()
        for field in ("cause", "cause_reason", "fix_size"):
            review["findings"][0].pop(field)
            review["findings"][2].pop(field)  # refuted: there is no bug that could have a cause
        review["findings"][1].update(cause_reason=" ", fix_size="tiny", broken_by_fix="yes")
        self.write("review.json", review)
        refused = self.render()
        self.assertEqual(refused.returncode, 1)
        self.assertIn("F1: `cause` must be one of introduced, exposed, older", refused.stderr)
        self.assertIn("F1: `fix_size` must be one of small, large", refused.stderr)
        self.assertIn("F2: `cause_reason` is empty: what shows that it is introduced?", refused.stderr)
        self.assertIn("F2: `fix_size` must be one of small, large", refused.stderr)
        self.assertIn("F2: `broken_by_fix` must be true or false", refused.stderr)
        self.assertNotIn("F3", refused.stderr)
        self.assertEqual(self.render("--draft").returncode, 0)  # the matrix does not wait for it

        review["findings"][0].update(cause="older", cause_reason="The same line is at the merge base.",
                                     fix_size="large")  # fmt: skip
        review["findings"][1].update(cause="introduced", cause_reason="The fix of the empty cart moved "
                                     "the rounding.", fix_size="small", broken_by_fix=True)  # fmt: skip
        self.write("review.json", review)
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("- **Cause:** it happens in the same way without this change — The same line is "
                      "at the merge base.", result.stdout)  # fmt: skip
        self.assertIn("- **Suggested fix (large):** Multiply", result.stdout)
        self.assertIn("- **Cause:** this change brought it in; it comes from the fix of an earlier "
                      "finding — The fix of the empty cart moved the rounding.", result.stdout)  # fmt: skip
        posted = (self.run_dir / "comments.json").read_text()  # for the user only, never posted
        self.assertNotIn("merge base", posted)
        self.assertNotIn("moved the rounding", posted)

    def test_renders_matrix_drafts_and_payload_then_lifts_the_guard(self):
        self.write("review.json", self.full_review())
        result = self.render("--final")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        # The matrix is for the user: who found what, with the review's F-numbers.
        self.assertIn("| ID | Finding | Severity | Location | Claude analysis | Codex analysis | Reproduced |", out)
        self.assertIn("| F1 | discount subtracts the percentage as an amount | high | `src/cart.ts:43-44` | ✅ C1 | ✅ X2 | ✅ yes |", out)
        self.assertIn("| F2 | total rounds inside the loop | medium | `src/cart.ts:14` | ✅ C2 | — | ❌ no |", out)
        self.assertIn("schema comment \\| pipe", out)
        self.assertIn("3 findings · both 1 · Claude only 1 · Codex only 1 · reproduced 1 · not reproduced 1 · refuted 1", out)
        self.assertIn("### F1 → inline on `src/cart.ts`, lines 43-44 (RIGHT side)", out)
        self.assertIn("No comment for F3 (refuted).", out)
        self.assertIn("post.py", out)
        self.assertNotIn("gh api", out)

        payload = json.loads((self.run_dir / "comments.json").read_text())
        self.assertEqual(payload["event"], "COMMENT")
        self.assertEqual(payload["commit_id"], "a" * 40)
        first, second = payload["comments"]
        self.assertEqual((first["path"], first["start_line"], first["line"], first["side"]),
                         ("src/cart.ts", 43, 44, "RIGHT"))  # fmt: skip
        # Title and its facts stay together; every section after them is its own paragraph.
        self.assertTrue(first["body"].startswith(
            "**discount subtracts the percentage as an amount**\n"
            "Severity: high · Reproduced locally ✅\n\n**Problem:** discount(200, 10)"))  # fmt: skip
        for section in ["**Repro:**", "**Suggested fix:**", "```suggestion"]:
            self.assertIn(f"\n\n{section}", first["body"])
            self.assertNotIn(f"\n{section}", first["body"].replace(f"\n\n{section}", ""))
        self.assertIn("```suggestion\n  return total * (1 - percent / 100)\n```", first["body"])
        self.assertEqual(second["line"], 14)
        self.assertNotIn("start_line", second)
        self.assertIn("Severity: medium · Not reproduced locally (unconfirmed)", second["body"])
        self.assertTrue((self.run_dir / "report.md").exists())
        self.assertFalse((self.run_dir.parent / "ACTIVE").exists())

    def test_nothing_visible_on_the_pr_names_a_reviewer_or_an_f_number(self):
        self.write("review.json", self.full_review())
        self.assertEqual(self.render().returncode, 0)
        payload = json.loads((self.run_dir / "comments.json").read_text())
        texts = [payload["body"]] + [c["body"] for c in payload["comments"]]
        for text in texts:
            shown = re.sub(r"<!--.*?-->", "", text, flags=re.S)
            for internal in ["Claude", "Codex", "Found by", "analysis", "[F1]", "F1", "F2", "C1", "X2", "claude"]:
                self.assertNotIn(internal, shown)

    def test_every_posted_text_carries_a_hidden_statistics_marker(self):
        self.write("review.json", self.full_review())
        self.assertEqual(self.render().returncode, 0)
        payload = json.loads((self.run_dir / "comments.json").read_text())

        def markers(text):
            found = re.findall(r"<!-- thorough-review:(\w+) (\{.*?\}) -->", text)
            return [(kind, json.loads(data)) for kind, data in found]

        first, second = payload["comments"]
        self.assertTrue(first["body"].endswith("```\n\n" + first["body"].rsplit("\n\n", 1)[1]))
        self.assertEqual(markers(first["body"]), [("finding", {
            "v": 1, "run": None, "f": "F1", "sev": "high", "rep": "yes", "by": ["claude", "codex"]})])
        self.assertEqual(markers(second["body"])[0][1]["by"], ["claude"])
        (kind, run), = markers(payload["body"])
        self.assertEqual(kind, "run")
        self.assertEqual(run["pr"], 7)
        self.assertEqual(run["reviewers"]["claude"], {"model": "claude-opus-5-5", "state": "ok", "effort": "xhigh"})
        # The whole matrix, refuted and unposted rows included, without any of their text.
        self.assertEqual(run["rows"], [
            {"f": "F1", "sev": "high", "rep": "yes", "by": ["claude", "codex"], "posted": True},
            {"f": "F2", "sev": "medium", "rep": "no", "by": ["claude"], "posted": True},
            {"f": "F3", "sev": "low", "rep": "refuted", "by": ["codex"], "posted": False}])
        self.assertNotIn("schema comment", payload["body"])

    def test_a_marker_never_contains_a_double_dash(self):
        context = {"run_id": "pr-1--2", "workers": []}
        text = render.hidden("finding", {"run": context["run_id"]})
        self.assertNotIn("--", text[4:-3])
        self.assertEqual(json.loads(text.split(" ", 2)[2][:-4]), {"run": "pr-1--2"})

    def test_github_summary_counts_and_lists_only_what_is_posted(self):
        self.write("review.json", self.full_review())
        self.assertEqual(self.render().returncode, 0)
        body = json.loads((self.run_dir / "comments.json").read_text())["body"]
        # F3 is refuted, so the post covers F1 and F2 only.
        self.assertTrue(body.startswith("**Review:** 2 issues, 1 of 2 reproduced locally.\n\n<table>"))
        self.assertIn("<tr><th>Finding</th><th nowrap>Severity</th><th nowrap>Reproduced</th></tr>", body)
        self.assertIn(
            '<tr><td>discount subtracts the percentage as an amount<br>'
            f'<a href="https://github.com/acme/shop/blob/{"a" * 40}/src/cart.ts#L43-L44" '
            'title="src/cart.ts"><code>cart.ts:43-44</code></a></td><td nowrap>high</td>'
            '<td nowrap>✅ yes</td></tr>', body)  # fmt: skip
        self.assertIn("<td nowrap>medium</td><td nowrap>❌ no</td></tr>", body)
        self.assertNotIn("schema comment", body)
        # GitHub's code style turns wrapping back on, so a nowrap cell must not hold code.
        for cell in re.findall(r"<t[dh] nowrap>(.*?)</t[dh]>", body):
            self.assertNotIn("<code>", cell)
        self.assertNotIn("\n\n", body.split("<table>")[1].split("</table>")[0])  # one HTML block

    def test_summary_wording_follows_the_posted_findings(self):
        def body(*rows):
            return render.public_summary([dict(r) for r in rows], {"repo": None}, any_inline=True)

        yes, no = {"title": "a", "severity": "low", "reproduced": "yes"}, \
            {"title": "b", "severity": "low", "reproduced": "no"}  # fmt: skip
        self.assertEqual(body(yes), "**Review:** 1 issue, reproduced locally. Details inline.")
        self.assertEqual(body(no), "**Review:** 1 issue, not reproduced locally (unconfirmed). Details inline.")
        self.assertTrue(body(yes, yes).startswith("**Review:** 2 issues, all reproduced locally.\n\n<table>"))
        self.assertTrue(body(no, no).startswith("**Review:** 2 issues, not reproduced locally (unconfirmed)."))

    def test_html_cells_escape_text_and_keep_code_spans(self):
        self.assertEqual(render.html_text("a <b> & `x < y`\n  z"),
                         "a &lt;b&gt; &amp; <code>x &lt; y</code> z")  # fmt: skip
        findings = [{"file": "a/src/index.ts"}, {"file": "b/src/index.ts"}, {"file": "b/x.py"}, {}]
        self.assertEqual(render.short_paths(findings),
                         {"a/src/index.ts": "a/src/index.ts", "b/src/index.ts": "b/src/index.ts",
                          "b/x.py": "x.py"})  # fmt: skip

    def test_failed_reviewer_shows_as_failed_and_local_mode_has_no_payload(self):
        (self.run_dir / "findings-codex.json").unlink()
        self.context.update(pr=None, mode="local", repo=None)
        self.write("context.json", self.context)
        review = {"reviewers": {"claude": "ok", "codex": "failed: agent did not start"}, "findings": [
            finding(found_by={"claude": ["C1", "C2"], "codex": []}, line=30, end_line=30),
        ]}  # fmt: skip
        self.write("review.json", review)
        result = self.render()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| ✅ C1, C2 | ⚠️ failed | ✅ yes |", result.stdout)
        self.assertIn("nearest changed line, 12 lines from the actual location", result.stdout)
        self.assertIn("**Location:** `src/cart.ts:30` (pinned to the nearest changed line)", result.stdout)
        self.assertIn("```ts\n  return total", result.stdout)  # not a suggestion block off the diff
        self.assertFalse((self.run_dir / "comments.json").exists())

    def test_missing_findings_file_must_be_declared_failed(self):
        (self.run_dir / "findings-codex.json").unlink()
        self.write("review.json", {"reviewers": {}, "findings": [
            finding(found_by={"claude": ["C1", "C2"], "codex": []})]})  # fmt: skip
        result = self.render()
        self.assertEqual(result.returncode, 1)
        self.assertIn("findings-codex.json is missing", result.stderr)


class PrepareTest(unittest.TestCase):
    def git(self, *args):
        subprocess.run(["git", "-C", self.repo, *args], check=True, capture_output=True)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.extra_env = {}
        self.repo = os.path.realpath(self.tmp.name)
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "T")
        Path(self.repo, "a.txt").write_text("one\ntwo\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("checkout", "-qb", "feat/x")
        Path(self.repo, "a.txt").write_text("one\nTWO\nthree\n")
        self.git("commit", "-qam", "change")

    def tearDown(self):
        self.tmp.cleanup()

    def prepare(self, *args, guarded=True, scripts=SCRIPTS):
        if guarded:  # as in an agent whose hook runs before each command
            command = f"python3 {SCRIPTS}/prepare.py"
            run_guard({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": self.repo})
        env = {**os.environ, "ORCA_CLI_COMMAND": "/nonexistent/orca", "TR_VIEWER": "off",
               **self.extra_env}  # fmt: skip
        result = subprocess.run([sys.executable, str(scripts / "prepare.py"), *args], cwd=self.repo,
                                capture_output=True, text=True, env=env)  # fmt: skip
        return result.returncode, json.loads(result.stdout)

    def test_local_mode_creates_a_self_ignored_run_directory(self):
        code, out = self.prepare("--base", "main")
        self.assertEqual(code, 0, out)
        self.assertEqual((out["status"], out["mode"], out["base_ref"]), ("ready", "local", "main"))
        self.assertEqual(out["diff"]["files"], 1)
        self.assertEqual((out["diff"]["additions"], out["diff"]["deletions"]), (2, 1))
        run_dir = Path(out["run_dir"])
        self.assertIn("+TWO", (run_dir / "diff.patch").read_text())
        self.assertEqual((run_dir / "files.txt").read_text().strip(), "M\ta.txt")
        self.assertEqual((run_dir.parent / "ACTIVE").read_text().strip(), run_dir.name)
        status = subprocess.run(["git", "-C", self.repo, "status", "--porcelain"],
                                capture_output=True, text=True).stdout  # fmt: skip
        self.assertEqual(status, "")  # the run directory ignores itself
        self.assertEqual([w["key"] for w in out["workers"]], ["claude", "codex"])

    def test_nothing_starts_in_an_agent_without_the_guard(self):
        code, out = self.prepare("--base", "main", guarded=False)
        self.assertEqual((code, out["status"]), (1, "unguarded"))
        self.assertIn("guard_hook.py add codex", out["message"])
        self.assertFalse(Path(self.repo, ".thorough-review").exists())

    def test_the_viewer_app_is_told_about_a_new_run_and_nothing_else(self):
        with tempfile.TemporaryDirectory() as outside:
            log, viewer = Path(outside, "log"), Path(outside, "reven")
            viewer.write_text(f'#!/bin/sh\necho "$@" > "{log}.part"; mv "{log}.part" "{log}"\n')
            viewer.chmod(0o755)
            self.extra_env = {"TR_VIEWER": str(viewer), "ORCA_AGENT_SESSION_ID": "chat-1"}
            _, out = self.prepare("--base", "HEAD")
            self.assertEqual(out["status"], "empty")
            _, out = self.prepare("--base", "main")
            self.assertTrue(out["viewer"])
            context = json.loads(Path(out["run_dir"], "context.json").read_text())
            self.assertEqual(context["orca_session"], "chat-1")
            deadline = time.monotonic() + 10
            while not log.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertEqual(log.read_text().strip(), f"started {out['run_dir']}")

    def test_the_review_starts_without_the_viewer_app(self):
        self.extra_env = {"TR_VIEWER": "/nonexistent/reven"}
        code, out = self.prepare("--base", "main")
        self.assertEqual((code, out["status"], out["viewer"]), (0, "ready", False))

    def pull_request(self, tools, **fields):
        """A `gh` that knows one pull request, 7, from feat/x to main."""
        pr = {"number": 7, "title": "Change", "url": "https://github.com/o/r/pull/7", "body": "",
              "author": {"login": "a"}, "baseRefName": "main", "headRefName": "feat/x",
              "isCrossRepository": False, "isDraft": False, "state": "OPEN", **fields}  # fmt: skip
        Path(tools, "pr.json").write_text(json.dumps(pr))
        gh = Path(tools, "gh")
        gh.write_text(f'#!/bin/sh\ncat "{tools}/pr.json"\n')
        gh.chmod(0o755)
        self.extra_env["PATH"] = f"{tools}{os.pathsep}{os.environ['PATH']}"

    def commit(self, ref="HEAD"):
        return subprocess.run(["git", "-C", self.repo, "rev-parse", ref], check=True,
                              capture_output=True, text=True).stdout.strip()  # fmt: skip

    def test_newer_commits_of_the_pr_are_taken_in_before_a_run_exists(self):
        Path(self.repo, "a.txt").write_text("one\nTWO\nthree\nfour\n")
        self.git("commit", "-qam", "newer")
        newer = self.commit()
        self.git("branch", "pushed")
        self.git("reset", "-q", "--hard", "HEAD~1")
        runs = Path(self.repo, ".thorough-review")
        with tempfile.TemporaryDirectory() as tools:
            self.pull_request(tools, headRefOid=newer)
            code, out = self.prepare("7")
            self.assertEqual((code, out["status"]), (0, "behind"), out)
            self.assertFalse(runs.exists(), "nothing for the viewer app to show")

            _, out = self.prepare("7", "--local-head")
            self.assertEqual((out["status"], out["diff"]["additions"]), ("ready", 2))
            self.assertIn("behind", out["warnings"][0])

            _, out = self.prepare("7")
            subprocess.run(out["update"].split(), cwd=self.repo, check=True, capture_output=True)
            _, out = self.prepare("7")
            self.assertEqual((out["status"], out["head"], out["warnings"]), ("ready", newer, []))
            self.assertEqual(out["diff"]["additions"], 3)

    def test_uncommitted_edits_are_never_mixed_with_newer_commits(self):
        self.git("commit", "-q", "--allow-empty", "-m", "newer")
        newer = self.commit()
        self.git("reset", "-q", "--hard", "HEAD~1")
        Path(self.repo, "a.txt").write_text("mine\n")
        with tempfile.TemporaryDirectory() as tools:
            self.pull_request(tools, headRefOid=newer)
            _, out = self.prepare("7")
        self.assertEqual(out["status"], "ready")
        self.assertIn("behind", out["warnings"][0])

    def test_a_review_continues_elsewhere_with_the_command_it_was_started_with(self):
        with tempfile.TemporaryDirectory() as tools:
            self.pull_request(tools, headRefOid="0" * 40, headRefName="other")
            self.git("remote", "add", "origin", "https://github.com/o/r.git")
            _, out = self.prepare("7")
            self.assertEqual(out["status"], "missing")
            self.assertIn("--prompt '/thorough-review 7'", out["handoff"][1])
            _, out = self.prepare("7", "--command", "/reven")
            self.assertIn("--prompt '/reven 7'", out["handoff"][1])
            known = Path(self.repo) / "known.md"
            known.write_text("- **F1**")
            _, out = self.prepare("7", "--known", str(known))
            self.assertIn(f"--prompt '/thorough-review 7 --known {known.resolve()}'", out["handoff"][1])
            _, out = self.prepare("7", "--reviewers", "codex")
            self.assertIn("--prompt '/thorough-review 7 --reviewers codex'", out["handoff"][1])

    def test_only_the_chosen_reviewers_are_in_the_run(self):
        _, out = self.prepare("--base", "main", "--reviewers", "codex")
        saved = json.loads(Path(out["run_dir"], "context.json").read_text())
        for context in (out, saved):
            self.assertEqual([w["key"] for w in context["workers"]], ["codex"])
        code, out = self.prepare("--base", "main", "--reviewers", "gemini")
        self.assertEqual((code, out["status"]), (1, "error"))
        self.assertIn("There is no reviewer 'gemini'", out["message"])

    def test_a_project_is_known_by_the_address_of_its_remote(self):
        for address in ("git@github.com:o/r.git", "https://github.com/o/r", "https://github.com/o/r.git/",
                        "ssh://git@github.com/o/r.git"):  # fmt: skip
            self.assertEqual(common.project_name(address), "o/r", address)
        for other in (None, "", "r"):
            self.assertIsNone(common.project_name(other), other)

    def test_the_reviewers_saved_for_a_project_review_it_unless_others_are_named(self):
        with tempfile.TemporaryDirectory() as folder:
            skill = Path(folder, "skill")
            ignored = shutil.ignore_patterns("tests", "__pycache__")
            shutil.copytree(SCRIPTS.parent, skill, ignore=ignored)
            Path(skill, "projects.json").write_text('{"o/r": ["codex"]}')
            keys = lambda out: [w["key"] for w in out["workers"]]  # noqa: E731
            run = lambda *args: self.prepare("--base", "main", *args, scripts=skill / "scripts")[1]  # noqa: E731
            self.assertEqual(keys(run()), ["claude", "codex"], "a repository without a remote")
            self.git("remote", "add", "origin", "git@github.com:O/R.git")
            self.assertEqual(keys(run()), ["codex"])
            self.assertEqual(keys(run("--reviewers", "codex,claude")), ["claude", "codex"])

    def test_what_is_known_goes_into_the_run_and_along_with_a_handoff(self):
        known = Path(self.repo) / "list of known.md"
        known.write_text("- **F1**: rounds twice")
        _, out = self.prepare("--base", "main", "--known", str(known))
        self.assertEqual(out["known"], str(Path(out["run_dir"]) / "known.md"))
        self.assertEqual(Path(out["known"]).read_text(), "- **F1**: rounds twice")
        _, out = self.prepare("--base", "main")
        self.assertIsNone(out["known"])

        code, out = self.prepare("--base", "main", "--known", str(Path(self.repo) / "nowhere.md"))
        self.assertEqual((code, out["status"]), (1, "error"))
        self.assertIn("can't be read", out["message"])

    def test_only_a_later_review_is_told_what_is_known(self):
        template = (SCRIPTS.parent / "worker-spec.md").read_text()
        worker = {"key": "claude-2", "label": "Claude 2", "id_prefix": "L", "model": "m"}
        _, context = self.prepare("--base", "main")
        run_dir = Path(context["run_dir"])
        first = start_workers.build_spec(template, context, worker, run_dir)
        later = start_workers.build_spec(template, {**context, "known": "/run/known.md"}, worker, run_dir)
        self.assertNotIn("known", first)
        self.assertIn("lists what was found then", later)
        self.assertIn("`/run/known.md`", later)
        for spec in (first, later):
            self.assertNotIn("{{", spec)
            self.assertNotIn("\n\n\n", spec)
            self.assertIn("Read nothing in it but the files named here", spec)

    def test_default_base_is_found_and_empty_diff_is_reported(self):
        code, out = self.prepare()
        self.assertEqual((code, out["status"], out["base_ref"]), (0, "ready", "main"))
        self.git("checkout", "-q", "main")
        self.git("checkout", "-qb", "same")
        code, out = self.prepare("--base", "main")
        self.assertEqual(out["status"], "empty")

    def test_bad_target_is_an_error(self):
        code, out = self.prepare("not-a-pr")
        self.assertEqual((code, out["status"]), (1, "error"))
        self.assertIn("Cannot read", out["message"])


if __name__ == "__main__":
    unittest.main()
