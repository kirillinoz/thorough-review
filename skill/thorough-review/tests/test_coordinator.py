"""Tests for a main agent other than Claude: settings, its hook, and how a review starts with it.

Run: python3 -m unittest discover -s skill/thorough-review/tests
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent

STUB_ORCA = """#!/bin/sh
printf '%s\\n' "$@" > "$STUB_LOG"
echo "$STUB_ANSWER"
"""


class Home(unittest.TestCase):
    """A copy of the skill whose config.json can be changed, and an empty home folder."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(os.path.realpath(self.tmp.name))
        self.skill = base / "skills" / "thorough-review"
        shutil.copytree(SKILL, self.skill, ignore=shutil.ignore_patterns("tests", "__pycache__"))
        self.home = base / "home"
        self.home.mkdir()
        self.repo = base / "repo"
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        stub = base / "orca"
        stub.write_text(STUB_ORCA)
        stub.chmod(0o755)
        self.log = base / "log"
        self.env = {name: value for name, value in os.environ.items()
                    if name != "CODEX_HOME" and not name.startswith("TR_")}  # fmt: skip
        self.env.update(HOME=str(self.home), ORCA_CLI_COMMAND=str(stub), STUB_LOG=str(self.log),
                        STUB_ANSWER='{"ok": true}')  # fmt: skip

    def tearDown(self):
        self.tmp.cleanup()

    def script(self, name, *args):
        result = subprocess.run([sys.executable, str(self.skill / "scripts" / name), *args],
                                cwd=self.repo, capture_output=True, text=True, env=self.env)  # fmt: skip
        self.assertTrue(result.stdout, result.stderr)
        return json.loads(result.stdout)

    def configure(self, **changes):
        path = self.skill / "config.json"
        config = json.loads(path.read_text())
        config.update(changes)
        path.write_text(json.dumps(config))


class GuardHookTest(Home):
    OTHER = {"hooks": [{"type": "command", "command": "status"}]}

    def test_codex_keeps_its_other_hooks_in_their_place(self):
        file = self.home / ".codex" / "hooks.json"
        file.parent.mkdir()
        before = {"hooks": {"Stop": [self.OTHER], "PreToolUse": [self.OTHER]}, "description": "ä"}
        file.write_text(json.dumps(before))
        self.assertEqual(self.script("guard_hook.py", "status", "codex")["status"], "missing")
        self.assertEqual(json.loads(file.read_text()), before)

        answer = self.script("guard_hook.py", "add", "codex")
        self.assertEqual((answer["status"], answer["file"]), ("added", str(file)))
        self.assertIn("/hooks", answer["next"], "Codex skips it until it is trusted")
        after = json.loads(file.read_text())
        self.assertEqual(after["hooks"]["Stop"], [self.OTHER])
        self.assertEqual(after["hooks"]["PreToolUse"][0], self.OTHER)
        guard = after["hooks"]["PreToolUse"][1]
        self.assertEqual(guard["matcher"], "Bash")
        self.assertEqual(guard["hooks"][0]["command"],
                         f'python3 "{self.skill}/scripts/guard_local_only.py"')  # fmt: skip

        self.script("guard_hook.py", "add", "codex")
        self.assertEqual(json.loads(file.read_text()), after, "once is enough")
        self.assertEqual(self.script("guard_hook.py", "remove", "codex")["status"], "missing")
        self.assertEqual(json.loads(file.read_text()), before)

    def test_a_guard_of_an_older_place_is_replaced_where_it_is(self):
        file = self.home / ".codex" / "hooks.json"
        file.parent.mkdir()
        old = {"matcher": "Bash", "hooks": [{"type": "command", "command": "python3 /old/guard_local_only.py"}]}
        file.write_text(json.dumps({"hooks": {"PreToolUse": [old, self.OTHER]}}))
        self.assertEqual(self.script("guard_hook.py", "status", "codex")["status"], "missing")
        self.script("guard_hook.py", "add", "codex")
        groups = json.loads(file.read_text())["hooks"]["PreToolUse"]
        self.assertIn(str(self.skill), groups[0]["hooks"][0]["command"])
        self.assertEqual(groups[1:], [self.OTHER])

    def test_antigravity_gets_a_group_of_its_own(self):
        file = self.home / ".gemini" / "config" / "hooks.json"
        self.assertEqual(self.script("guard_hook.py", "add", "antigravity")["status"], "added")
        group = json.loads(file.read_text())["thorough-review-guard"]
        self.assertEqual(group["PreToolUse"][0]["matcher"], "run_command")
        # Turned off by the user is as good as missing.
        file.write_text(json.dumps({"thorough-review-guard": {**group, "enabled": False}}))
        self.assertEqual(self.script("guard_hook.py", "status", "antigravity")["status"], "missing")

    def test_settings_that_cannot_be_read_are_left_alone(self):
        file = self.home / ".codex" / "hooks.json"
        file.parent.mkdir()
        for text in ('{"hooks": {', "[]", '{"hooks": []}', '{"hooks": {"PreToolUse": {}}}'):
            file.write_text(text)
            answer = self.script("guard_hook.py", "add", "codex")
            self.assertEqual(answer["status"], "error", text)
            self.assertEqual(file.read_text(), text)


class StartReviewTest(Home):
    CODEX = {"agent": "codex", "model": "gpt-6.2-sol", "effort": "high"}

    def test_claude_gets_its_command(self):
        answer = self.script("start_review.py", "1234", "--dry-run")
        self.assertEqual((answer["status"], answer["prompt"]), ("ready", "/thorough-review 1234"))
        self.assertFalse(self.log.exists(), "nothing was started")

    def test_codex_is_told_to_read_the_skill_once_it_has_the_guard(self):
        self.configure(main=self.CODEX)
        answer = self.script("start_review.py", "--base", "main")
        self.assertEqual(answer["status"], "error")
        self.assertIn("guard_hook.py add codex", answer["message"])
        self.assertFalse(self.log.exists())

        self.script("guard_hook.py", "add", "codex")
        answer = self.script("start_review.py", "--base", "main")
        self.assertEqual((answer["status"], answer["agent"]), ("started", "codex"))
        started = self.log.read_text().splitlines()
        self.assertEqual(started[started.index("--agent") + 1], "codex")
        self.assertEqual(started[started.index("--effort") + 1], "high")
        prompt = started[started.index("--prompt") + 1]
        self.assertIn(f"{self.skill}/SKILL.md", prompt)
        self.assertTrue(prompt.endswith("ARGUMENTS stands for --base main"), prompt)
        self.assertNotIn("$", prompt, "a shell must not fill anything in")
        self.assertIn("ARGUMENTS is empty", self.script("start_review.py", "--dry-run")["prompt"])

    def test_the_list_of_what_is_known_is_passed_on(self):
        known = self.skill / "what is known.md"
        known.write_text("- **F1**")
        prompt = self.script("start_review.py", "7", "--known", str(known), "--dry-run")["prompt"]
        self.assertEqual(prompt, f"/thorough-review 7 --known '{known.resolve()}'")
        answer = self.script("start_review.py", "7", "--known", str(self.skill / "nowhere.md"))
        self.assertEqual(answer["status"], "error")

    def test_the_chosen_reviewers_are_passed_on(self):
        answer = self.script("start_review.py", "7", "--reviewers", " Codex", "--dry-run")
        self.assertEqual(answer["prompt"], "/thorough-review 7 --reviewers codex")
        for wrong in ("codex,gemini", "", "$(id)"):
            answer = self.script("start_review.py", "7", f"--reviewers={wrong}", "--dry-run")
            self.assertEqual(answer["status"], "error", wrong)
            self.assertIn("config.json has: claude, codex.", answer["message"])

    def test_what_orca_refuses_is_passed_on(self):
        self.env["STUB_ANSWER"] = '{"ok": false, "error": {"message": "no such model"}}'
        answer = self.script("start_review.py")
        self.assertEqual(answer["status"], "error")
        self.assertIn("no such model", answer["message"])

    def test_odd_names_never_reach_a_command_line(self):
        for name in ("a b", "x;rm", "$(id)", "`id`"):
            self.assertEqual(self.script("start_review.py", f"--base={name}")["status"], "error", name)

    def test_an_agent_that_the_guard_does_not_know_cannot_run_the_code(self):
        for job in ("main", "repro_workers"):
            with self.subTest(job=job):
                shutil.copy(SKILL / "config.json", self.skill / "config.json")
                self.configure(**{job: {"agent": "opencode2", "model": "m", "effort": "high"}})
                answer = self.script("start_review.py", "--dry-run")
                self.assertEqual(answer["status"], "error")
                self.assertIn(f"{job}.agent runs the reviewed code", answer["message"])


class ConfigTest(Home):
    def load(self):
        code = "import json, common; print(json.dumps(common.load_config()))"
        env = {**self.env, "PYTHONPATH": str(self.skill / "scripts")}
        out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, check=True)
        return json.loads(out.stdout)

    def test_repro_workers_follow_the_main_agent_unless_they_have_their_own(self):
        codex = StartReviewTest.CODEX
        for left_over in ({}, {"agent": "claude"}):
            self.configure(main=codex, repro_workers={"min_rows": 4, **left_over})
            repro = self.load()["repro_workers"]
            self.assertEqual({name: repro[name] for name in codex}, codex)
        self.configure(repro_workers={"agent": "claude", "model": "claude-opus-5-5"})
        repro = self.load()["repro_workers"]
        self.assertEqual((repro["agent"], repro["effort"]), ("claude", None), "not the effort of Codex")

    def saved(self, project, projects):
        """The reviewers of a project, and what is said about projects.json."""
        if projects is not None:
            (self.skill / "projects.json").write_text(projects)
        code = ("import json, sys, common; found = common.saved_reviewers(common.load_config(), "
                "sys.argv[1] or None); print(json.dumps([[w['key'] for w in found[0]], found[1]]))")  # fmt: skip
        env = {**self.env, "PYTHONPATH": str(self.skill / "scripts")}
        out = subprocess.run([sys.executable, "-c", code, project], capture_output=True, text=True, env=env,
                             check=True)  # fmt: skip
        return json.loads(out.stdout)

    def test_a_project_has_the_reviewers_that_were_saved_for_it(self):
        everyone = ["claude", "codex"]
        self.assertEqual(self.saved("o/r", None), [everyone, None])
        projects = json.dumps({"O/R": ["codex"], "o/none": [], "o/gone": ["gemini"], "o/odd": "codex"})
        self.assertEqual(self.saved("o/r", projects), [["codex"], None])
        for other in ("o/none", "o/gone", "o/odd", "o/else", ""):
            self.assertEqual(self.saved(other, None), [everyone, None], other)

    def test_a_broken_file_of_projects_stops_no_review(self):
        for broken in ("{", "[]"):
            self.assertEqual(self.saved("o/r", broken)[0], ["claude", "codex"])
        self.assertIn("every reviewer takes part", self.saved("o/r", "{")[1])


if __name__ == "__main__":
    unittest.main()
