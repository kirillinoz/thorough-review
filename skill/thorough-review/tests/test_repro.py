"""Tests for the overlap bookkeeping (render.py --status, pending reviewers) and repro_workers.py.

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

import repro_workers  # noqa: E402

STUB_ORCA = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
args = sys.argv[1:]
with open(os.environ["STUB_LOG"], "a") as log:
    log.write(json.dumps(args) + "\n")
if args[:2] == ["orchestration", "worker-start"]:
    name = args[args.index("--name") + 1] if "--name" in args else args[args.index("--agent") + 1]
    if name.endswith(os.environ.get("STUB_FAIL_SUFFIX", "\0")):
        print(json.dumps({"ok": False, "error": {"code": "agent_readiness", "message": "timed out"}}))
        sys.exit(1)
    path = os.path.join(os.environ["STUB_TREES"], name)
    os.makedirs(path, exist_ok=True)
    print(json.dumps({"ok": True, "result": {"dispatchId": "ctx_" + name, "state": "ready",
                                             "workspace": "repo-id::" + path}}))
elif args[:2] == ["orchestration", "worker-show"]:
    print(json.dumps({"ok": True, "result": {"state": os.environ.get("STUB_WORKER_STATE", "succeeded")}}))
elif args[:2] == ["orchestration", "worker-release"]:
    print(json.dumps({"ok": True, "result": {}}))
elif args[:2] == ["worktree", "rm"]:
    path = args[args.index("--worktree") + 1][len("path:"):]
    subprocess.run(["git", "worktree", "remove", "--force", path], cwd=os.environ["STUB_REPO"],
                   check=True, capture_output=True)
    print(json.dumps({"ok": True, "result": {}}))
'''

WORKERS = [
    {"key": "claude", "label": "Claude", "model": "claude-opus-5-5", "effort": "xhigh"},
    {"key": "codex", "label": "Codex", "model": "gpt-6.2-sol", "effort": "xhigh"},
]


def row(rid, file, **over):
    base = {"id": rid, "title": f"bug {rid}", "severity": "medium", "file": file, "line": 3,
            "found_by": {"claude": [], "codex": []}, "reproduced": "pending", "evidence": "",
            "problem": f"problem {rid}", "fix": f"fix {rid}", "severity_reason": f"why {rid}",
            "cause": "introduced", "cause_reason": f"new {rid}", "fix_size": "small"}  # fmt: skip
    return {**base, **over}


class Run(unittest.TestCase):
    """A git repository with one reviewed commit and a run folder, plus a stub orca CLI."""

    def git(self, *args, cwd=None):
        return subprocess.run(["git", "-C", cwd or self.repo, *args], check=True,
                              capture_output=True, text=True).stdout.strip()  # fmt: skip

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(os.path.realpath(self.tmp.name))
        self.repo = str(base / "repo")
        subprocess.run(["git", "init", "-q", "-b", "main", self.repo], check=True)
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "T")
        Path(self.repo, "a.ts").write_text("export const a = 1\n")
        self.git("add", ".")
        self.git("commit", "-qm", "head")
        self.head = self.git("rev-parse", "HEAD")
        self.run_dir = Path(self.repo) / ".thorough-review" / "pr-9-x"
        self.run_dir.mkdir(parents=True)
        (self.run_dir.parent / ".gitignore").write_text("*\n")
        self.trees = base / "trees"
        self.trees.mkdir()
        self.log = base / "orca.log"
        stub = base / "orca"
        stub.write_text(STUB_ORCA)
        stub.chmod(0o755)
        self.env = {**os.environ, "ORCA_CLI_COMMAND": str(stub), "STUB_LOG": str(self.log),
                    "STUB_TREES": str(self.trees), "STUB_REPO": self.repo,
                    "TR_REPRO_MIN_ROWS": "4", "TR_REPRO_MAX_WORKERS": "3"}  # fmt: skip
        self.write("context.json", {
            "run_id": "pr-9-x", "run_dir": str(self.run_dir), "repo_root": self.repo,
            "repo": "acme/shop", "branch": "feat", "head": self.head, "base_ref": "origin/main",
            "merge_base": self.head, "diff_cmd": "git diff",
            "pr": {"number": 9, "title": "Cart", "url": "https://github.com/acme/shop/pull/9"},
            "diff": {"files": 1, "additions": 1, "deletions": 0, "patch_lines": 5},
            "workers": WORKERS, "warnings": [],
        })  # fmt: skip
        (self.run_dir / "diff.patch").write_text("")
        (self.run_dir / "status-before.txt").write_text("")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, name, value):
        (self.run_dir / name).write_text(json.dumps(value))

    def read(self, name):
        return json.loads((self.run_dir / name).read_text())

    def script(self, name, *args):
        result = subprocess.run([sys.executable, str(SCRIPTS / name), *args], capture_output=True,
                                text=True, env=self.env)  # fmt: skip
        return result

    def repro(self, command):
        result = self.script("repro_workers.py", command, str(self.run_dir))
        return result.returncode, json.loads(result.stdout or "{}"), result.stderr

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]


class OverlapTest(Run):
    """Phase 2: rows from the first report while the second reviewer is still running."""

    def test_draft_shows_the_running_reviewer_and_final_refuses_it(self):
        self.write("findings-claude.json", {"findings": [{"id": "C1"}]})
        self.write("review.json", {"reviewers": {"claude": "ok", "codex": "pending"}, "findings": [
            row("F1", "a.ts", found_by={"claude": ["C1"], "codex": []}, reproduced="yes",
                evidence="ran it")]})  # fmt: skip
        draft = self.script("render.py", str(self.run_dir), "--draft")
        self.assertEqual(draft.returncode, 0, draft.stderr)
        self.assertIn("| ✅ C1 | ⏳ running | ✅ yes |", draft.stdout)
        final = self.script("render.py", str(self.run_dir))
        self.assertEqual(final.returncode, 1)
        self.assertIn("reviewers.codex is still pending", final.stderr)

    def test_status_says_when_the_second_report_is_in_and_what_to_merge(self):
        self.write("findings-claude.json", {"findings": [{"id": "C1"}]})
        self.write("review.json", {"reviewers": {"claude": "ok", "codex": "pending"}, "findings": [
            row("F1", "a.ts", found_by={"claude": ["C1"]}),
            row("F2", "b.ts", found_by={"claude": []}, needs_services=True)]})  # fmt: skip
        status = json.loads(self.script("render.py", str(self.run_dir), "--status").stdout)
        self.assertEqual(status["reviewers"]["codex"],
                         {"state": "pending", "report": "not yet", "findings": 0, "unmerged": []})
        self.assertEqual(status["todo"], [])
        self.assertEqual(status["pending_rows"], 2)
        self.assertEqual(status["needs_services"], ["F2"])

        self.write("findings-codex.json", {"findings": [{"id": "X1"}, {"id": "X2"}]})
        status = json.loads(self.script("render.py", str(self.run_dir), "--status").stdout)
        self.assertEqual(status["reviewers"]["codex"]["report"], "arrived")
        self.assertEqual(status["todo"], ['merge X1, X2 from findings-codex.json into rows, then '
                                          'set reviewers.codex to "ok"'])  # fmt: skip

    def test_status_works_before_review_json_exists(self):
        self.write("findings-codex.json", {"findings": [{"id": "X1"}]})
        status = json.loads(self.script("render.py", str(self.run_dir), "--status").stdout)
        self.assertEqual(status["rows"], {})
        self.assertEqual(status["reviewers"]["codex"]["unmerged"], ["X1"])
        self.assertFalse(status["setup_notes"])

    def test_unknown_reviewer_state_is_refused(self):
        self.write("findings-claude.json", {"findings": []})
        self.write("findings-codex.json", {"findings": []})
        self.write("review.json", {"reviewers": {"claude": "ok", "codex": "done"}, "findings": []})
        result = self.script("render.py", str(self.run_dir), "--draft")
        self.assertEqual(result.returncode, 1)
        self.assertIn("reviewers.codex must be", result.stderr)


class PlanTest(unittest.TestCase):
    def test_rows_on_one_file_or_group_stay_together_and_bins_are_balanced(self):
        rows = [row("F1", "a.ts"), row("F2", "a.ts"), row("F3", "a.ts"), row("F4", "b.ts"),
                row("F5", "c.ts"), row("F6", "d.ts", repro_group="g"), row("F7", "e.ts", repro_group="g"),
                row("F8", None)]  # fmt: skip
        groups = repro_workers.plan_groups(rows, 3)
        self.assertEqual(len(groups), 3)
        self.assertIn(["F1", "F2", "F3"], groups)
        self.assertTrue(any({"F6", "F7"} <= set(g) for g in groups))
        self.assertEqual(sorted(i for g in groups for i in g), sorted(r["id"] for r in rows))
        self.assertLessEqual(max(map(len, groups)) - min(map(len, groups)), 1)

    def test_only_pending_rows_without_services_or_handback_can_move(self):
        review = {"findings": [row("F1", "a.ts"), row("F2", "b.ts", reproduced="yes"),
                               row("F3", "c.ts", needs_services=True),
                               row("F4", "d.ts", handback_reason="needs redis"), row("F5", "e.ts")]}  # fmt: skip
        self.assertEqual([r["id"] for r in repro_workers.candidate_rows(review)], ["F1", "F5"])
        settings = {"min_rows": 3, "max_workers": 3}
        groups, reason = repro_workers.decide(review, settings)
        self.assertIsNone(groups)
        self.assertIn("2 rows can go to workers, fewer than min_rows (3)", reason)
        settings["min_rows"] = 2
        self.assertEqual(repro_workers.decide(review, settings)[0], [["F1"], ["F5"]])
        same_file = {"findings": [row("F1", "a.ts"), row("F2", "a.ts")]}
        groups, reason = repro_workers.decide(same_file, settings)
        self.assertIsNone(groups)
        self.assertIn("one file", reason)


class ReproWorkersTest(Run):
    def review(self):
        self.write("findings-claude.json", {"findings": [
            {"id": "C1", "description": "desc C1", "failure_scenario": "fs C1", "repro_hint": "hint C1"}]})
        self.write("findings-codex.json", {"findings": [{"id": "X1", "description": "desc X1"}]})
        self.write("review.json", {"reviewers": {"claude": "ok", "codex": "ok"}, "findings": [
            row("F1", "a.ts", found_by={"claude": ["C1"], "codex": ["X1"]}),
            row("F2", "a.ts"), row("F3", "b.ts"), row("F4", "c.ts"),
            row("F5", "d.ts", needs_services=True), row("F6", "e.ts", reproduced="yes", evidence="x"),
        ]})  # fmt: skip
        (self.run_dir / "setup.md").write_text("Install: `npm ci`. One test: `npx vitest run <file>`.")

    def test_start_needs_setup_notes_and_stays_alone_below_the_threshold(self):
        self.review()
        (self.run_dir / "setup.md").unlink()
        code, out, _ = self.repro("start")
        self.assertEqual((code, out["status"]), (1, "error"))
        self.assertIn("setup.md", out["message"])
        (self.run_dir / "setup.md").write_text("notes")
        self.env["TR_REPRO_MIN_ROWS"] = "5"
        code, out, _ = self.repro("start")
        self.assertEqual((code, out["status"]), (0, "alone"))
        self.assertEqual(self.calls(), [])

    def test_start_launches_one_worker_per_group_in_new_workspaces_at_the_head(self):
        self.review()
        code, plan, _ = self.repro("plan")
        self.assertEqual(plan["status"], "parallel")
        self.assertEqual(plan["groups"], {"r1": ["F1", "F2"], "r2": ["F3"], "r3": ["F4"]})
        self.assertEqual(plan["stays_with_main"], ["F5"])

        code, out, err = self.repro("start")
        self.assertEqual(code, 0, err)
        self.assertEqual(out["status"], "started")
        starts = [c for c in self.calls() if c[:2] == ["orchestration", "worker-start"]]
        self.assertEqual(len(starts), 3)
        first = starts[0] if "pr-9-x-r1" in starts[0] else next(c for c in starts if "pr-9-x-r1" in c)
        for flag, value in [("--worktree", "new-child"), ("--base-branch", self.head),
                            ("--agent", "claude"), ("--name", "pr-9-x-r1"),
                            ("--display-name", "Repro F1, F2")]:  # fmt: skip
            self.assertEqual(first[first.index(flag) + 1], value)
        spec = (self.run_dir / "repro-r1.spec.md").read_text()
        self.assertIn("load the `thorough-review-repro` skill", spec)
        self.assertIn(f"commit `{self.head}`", spec)
        self.assertIn("Install: `npm ci`.", spec)
        rows = json.loads(spec.split("```json\n", 1)[1].split("\n```", 1)[0])
        self.assertEqual([r["id"] for r in rows], ["F1", "F2"])
        self.assertEqual(rows[0]["reviewer_reports"],
                         [{"description": "desc C1", "failure_scenario": "fs C1", "repro_hint": "hint C1"},
                          {"description": "desc X1"}])  # fmt: skip
        self.assertNotIn("Claude", json.dumps(rows))  # workers do not learn who reported what
        state = self.read("repro-workers.json")
        self.assertEqual([(g["name"], g["rows"], g["state"]) for g in state["groups"]],
                         [("r1", ["F1", "F2"], "started"), ("r2", ["F3"], "started"),
                          ("r3", ["F4"], "started")])  # fmt: skip
        self.assertEqual(state["groups"][0]["worktree"], str(self.trees / "pr-9-x-r1"))
        code, out, _ = self.repro("start")
        self.assertEqual((code, out["status"]), (1, "error"))  # never twice

    def test_a_worker_that_is_not_claude_turns_its_guard_on_first(self):
        action = repro_workers.first_action("codex")
        self.assertIn(f"python3 {SCRIPTS}/repro_guard.py", action)
        self.assertIn("thorough-review-repro/SKILL.md", action)
        self.assertNotIn("Skill tool", action)

    def test_a_failed_start_is_reported_and_its_rows_stay_pending(self):
        self.review()
        self.env["STUB_FAIL_SUFFIX"] = "-r2"
        code, out, _ = self.repro("start")
        self.assertEqual((code, out["status"]), (0, "check"))
        failed = [g for g in out["groups"] if g["state"] == "failed"]
        self.assertEqual([(g["name"], g["rows"]) for g in failed], [("r2", ["F3"])])
        self.assertIn("timed out", failed[0]["error"])

    def worker_result(self, name, value):
        out = self.trees / f"pr-9-x-{name}" / ".thorough-review"
        out.mkdir(parents=True, exist_ok=True)
        (out / "repro.json").write_text(json.dumps(value) if isinstance(value, dict) else value)

    def test_collect_merges_verdicts_only_into_pending_rows(self):
        self.review()
        self.assertEqual(self.repro("start")[0], 0)
        self.worker_result("r1", {"group": "r1", "results": [
            {"id": "F1", "reproduced": "yes", "evidence": "vitest: expected 1, got 2",
             "repro": "npx vitest run a.repro.test.ts", "notes": "only for qty > 1"},
            {"id": "F2", "reproduced": "handback", "handback_reason": "needs postgres"},
            {"id": "F9", "reproduced": "yes", "evidence": "not my row"},
        ], "new_findings": [{"title": "off by one", "file": "a.ts", "line": 9}]})  # fmt: skip
        self.worker_result("r2", {"group": "r2", "results": [
            {"id": "F3", "reproduced": "maybe", "evidence": "?"}]})  # fmt: skip
        code, out, _ = self.repro("collect")
        self.assertEqual(out["status"], "waiting")
        self.assertEqual(out["waiting"], ["r3"])
        self.assertEqual(out["collected"], ["r1", "r2"])
        self.assertEqual(out["handed_back"], ["F2"])
        self.assertIn("r1: F9 is not one of its rows", out["problems"])
        self.assertIn("F3: no valid verdict with evidence from r2", out["problems"])
        self.assertEqual(out["new_findings"], [{"from": "r1", "title": "off by one", "file": "a.ts", "line": 9}])
        rows = {r["id"]: r for r in self.read("review.json")["findings"]}
        self.assertEqual((rows["F1"]["reproduced"], rows["F1"]["reproduced_by"]), ("yes", "r1"))
        self.assertEqual(rows["F1"]["repro"], "npx vitest run a.repro.test.ts")
        self.assertEqual(rows["F1"]["repro_notes"], "only for qty > 1")
        self.assertEqual((rows["F2"]["reproduced"], rows["F2"]["handback_reason"]),
                         ("pending", "needs postgres"))  # fmt: skip
        self.assertEqual(rows["F3"]["reproduced"], "pending")
        self.assertTrue((self.run_dir / "repro-r1.json").exists())

        # The main agent settles F4 itself before r3 reports: r3's later verdict does not overwrite it.
        review = self.read("review.json")
        next(r for r in review["findings"] if r["id"] == "F4").update(reproduced="refuted", evidence="c.ts:2")
        self.write("review.json", review)
        self.worker_result("r3", {"group": "r3", "results": [{"id": "F4", "reproduced": "yes", "evidence": "y"}]})
        code, out, _ = self.repro("collect")
        self.assertEqual(out["status"], "done")
        self.assertEqual(out["pending_rows"], ["F2", "F3", "F5"])
        rows = {r["id"]: r for r in self.read("review.json")["findings"]}
        self.assertEqual(rows["F4"]["reproduced"], "refuted")

    def test_report_names_the_repro_worker_behind_a_verdict(self):
        self.review()
        review = self.read("review.json")
        for r in review["findings"]:
            r.update(reproduced="yes", evidence="ran it")
        review["findings"][2]["reproduced_by"] = "r2"
        self.write("review.json", review)
        result = self.script("render.py", str(self.run_dir))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Reproduction: main agent and repro workers r2, on this machine only", result.stdout)
        self.assertIn("- **Reproduced:** ✅ yes (repro worker r2) — ran it", result.stdout)

    def test_cleanup_removes_finished_workspaces_and_their_branches_only(self):
        trees = {}
        for name in ("r1", "r2", "r3"):
            path = self.trees / f"pr-9-x-{name}"
            self.git("worktree", "add", "-q", "-b", f"repro-{name}", str(path), self.head)
            trees[name] = path
        Path(trees["r2"], "b.ts").write_text("x\n")
        self.git("add", ".", cwd=str(trees["r2"]))
        self.git("commit", "-qm", "someone committed here", cwd=str(trees["r2"]))
        self.write("review.json", {"reviewers": {}, "findings": []})
        self.write("repro-workers.json", {"head": self.head, "groups": [
            {"name": n, "rows": [], "state": s, "dispatch_id": f"ctx_{n}", "worktree": str(trees[n])}
            for n, s in (("r1", "collected"), ("r2", "collected"), ("r3", "started"))]})  # fmt: skip
        code, out, _ = self.repro("cleanup")
        self.assertEqual(out["status"], "partial")
        self.assertIn("r1: workspace removed", out["report"])
        self.assertTrue(any(line.startswith("r2:") and "1 commit(s)" in line for line in out["report"]))
        self.assertIn("r3: not collected yet; run collect first (kept)", out["report"])
        self.assertFalse(trees["r1"].exists())
        self.assertTrue(trees["r2"].exists() and trees["r3"].exists())
        branches = self.git("branch", "--list", "repro-*")
        self.assertNotIn("repro-r1", branches)
        self.assertIn("repro-r2", branches)
        self.assertIn(["orchestration", "worker-release", "--dispatch", "ctx_r1", "--json"], self.calls())

    def test_cleanup_keeps_a_workspace_whose_worker_still_runs(self):
        path = self.trees / "pr-9-x-r1"
        self.git("worktree", "add", "-q", "-b", "repro-r1", str(path), self.head)
        self.write("review.json", {"reviewers": {}, "findings": []})
        self.write("repro-workers.json", {"head": self.head, "groups": [
            {"name": "r1", "rows": [], "state": "collected", "dispatch_id": "ctx_r1", "worktree": str(path)}]})
        self.env["STUB_WORKER_STATE"] = "running"
        code, out, _ = self.repro("cleanup")
        self.assertEqual(out["report"], ["r1: worker is still running (kept)"])
        self.assertTrue(path.exists())


class ReproGuardTest(Run):
    """A repro worker that is not Claude, in a workspace where no review is active."""

    def start(self, guarded):
        command = f"python3 {SCRIPTS}/repro_guard.py"
        if guarded:
            self.hook(command)
        result = subprocess.run([sys.executable, str(SCRIPTS / "repro_guard.py")], cwd=self.repo,
                                capture_output=True, text=True)  # fmt: skip
        return result.returncode, json.loads(result.stdout)

    def hook(self, command):
        event = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": self.repo})
        return subprocess.run([sys.executable, str(SCRIPTS / "guard_local_only.py")], input=event,
                              capture_output=True, text=True, check=True).stdout  # fmt: skip

    def test_the_guard_acts_from_the_first_step_on(self):
        self.assertEqual(self.hook("git push"), "")
        self.assertEqual(self.start(guarded=True), (0, {"status": "guarded"}))
        self.assertIn("deny", self.hook("git push"))

    def test_a_worker_without_the_guard_hands_everything_back(self):
        code, out = self.start(guarded=False)
        self.assertEqual((code, out["status"]), (1, "unguarded"))
        self.assertIn("Hand back every row", out["next"])
        self.assertFalse((Path(self.repo) / ".thorough-review" / "REPRO").exists())


class ThreeReviewersTest(Run):
    """A third reviewer (Antigravity, whose effort is part of its model id) end to end."""

    WORKERS3 = WORKERS + [{"key": "antigravity", "label": "Antigravity", "agent": "antigravity",
                           "model": "gemini-4-hydrogen-xhigh", "effort": None, "id_prefix": "A"}]

    def setUp(self):
        super().setUp()
        context = self.read("context.json")
        context["workers"] = [dict(w, agent=w.get("agent", w["key"]), id_prefix=w.get("id_prefix", w["key"][0].upper()))
                              for w in self.WORKERS3]  # fmt: skip
        self.write("context.json", context)

    def test_all_reviewers_start_at_once_and_effort_is_left_out_when_the_model_carries_it(self):
        result = self.script("start_workers.py", str(self.run_dir))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "started")
        starts = {c[c.index("--agent") + 1]: c for c in self.calls() if c[:2] == ["orchestration", "worker-start"]}
        self.assertEqual(sorted(starts), ["antigravity", "claude", "codex"])
        agy = starts["antigravity"]
        self.assertEqual(agy[agy.index("--model") + 1], "gemini-4-hydrogen-xhigh")
        self.assertNotIn("--effort", agy)
        self.assertEqual(starts["codex"][starts["codex"].index("--effort") + 1], "xhigh")
        spec = (self.run_dir / "spec-antigravity.md").read_text()
        self.assertIn("one of several reviewers", spec)
        self.assertIn("findings-antigravity.json", spec)
        self.assertIn('"id": "A1"', spec)

    def test_matrix_and_totals_cover_three_reviewers(self):
        self.write("findings-claude.json", {"findings": [{"id": "C1"}, {"id": "C2"}]})
        self.write("findings-codex.json", {"findings": [{"id": "X1"}]})
        self.write("findings-antigravity.json", {"findings": [{"id": "A1"}, {"id": "A2"}]})
        done = dict(reproduced="yes", evidence="ran it")
        self.write("review.json", {"reviewers": {"claude": "ok", "codex": "ok", "antigravity": "ok"}, "findings": [
            row("F1", "a.ts", found_by={"claude": ["C1"], "codex": ["X1"], "antigravity": ["A1"]}, **done),
            row("F2", "a.ts", found_by={"claude": ["C2"], "codex": [], "antigravity": ["A2"]}, **done),
            row("F3", "a.ts", found_by={"claude": [], "codex": [], "antigravity": []}, **done)]})  # fmt: skip
        result = self.script("render.py", str(self.run_dir), "--draft")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("| Claude analysis | Codex analysis | Antigravity analysis | Reproduced |", result.stdout)
        self.assertIn("| ✅ C2 | — | ✅ A2 | ✅ yes |", result.stdout)
        self.assertIn("3 findings · all 3 1 · 2 of 3 1 · Claude only 0 · Codex only 0 · Antigravity only 0 · "
                      "found during reproduction 1 · reproduced 3", result.stdout)
        self.assertIn("Antigravity analysis: `gemini-4-hydrogen-xhigh` · Reproduction", result.stdout)

    def test_a_missing_third_report_is_pending_in_status(self):
        self.write("findings-claude.json", {"findings": []})
        self.write("findings-codex.json", {"findings": []})
        self.write("review.json", {"reviewers": {"claude": "ok", "codex": "ok", "antigravity": "pending"},
                                   "findings": []})  # fmt: skip
        status = json.loads(self.script("render.py", str(self.run_dir), "--status").stdout)
        self.assertEqual(status["reviewers"]["antigravity"]["report"], "not yet")
        final = self.script("render.py", str(self.run_dir))
        self.assertIn("reviewers.antigravity is still pending", final.stderr)


class GuardAlwaysTest(unittest.TestCase):
    def test_always_mode_guards_without_an_active_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["git", "init", "-q", tmp], check=True)
            event = json.dumps({"tool_name": "Bash", "tool_input": {"command": "git push"}, "cwd": tmp})
            run = lambda *flags: subprocess.run(  # noqa: E731
                [sys.executable, str(SCRIPTS / "guard_local_only.py"), *flags], input=event,
                capture_output=True, text=True, check=True).stdout  # fmt: skip
            self.assertEqual(run(), "")
            decision = json.loads(run("--always"))["hookSpecificOutput"]
            self.assertEqual(decision["permissionDecision"], "deny")


if __name__ == "__main__":
    unittest.main()
