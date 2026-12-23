#!/usr/bin/env python3
"""Starts a review with the coordinator from config.json, in the Orca workspace it is called from.

Usage: start_review.py [<pr-number> | <pr-url>] [--base <ref>] [--reviewers <key>,…]
                       [--known <file>] [--dry-run]

In Claude Code `/thorough-review` does the same. Codex and Antigravity have no such command: they
are told to read SKILL.md instead. --dry-run starts nothing and only prints what would be started;
the Reven app uses it to get the prompt.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guard_hook  # noqa: E402
from common import (  # noqa: E402
    GUARDED_AGENTS,
    SKILL_DIR,
    effort_flags,
    emit,
    git_out,
    load_config,
    named_reviewers,
    orca_cli,
    sh,
    start_prompt,
)

# Part of a prompt that ends up on a command line.
PLAIN = re.compile(r"^#?[A-Za-z0-9][A-Za-z0-9._:/@~^#?=&%+-]*$")


def fail(message):
    emit({"status": "error", "message": message})
    sys.exit(1)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("target", nargs="?", help="a pull request's number or address")
    parser.add_argument("--base", help="review this workspace against that branch or commit")
    parser.add_argument("--known", help="a file with what earlier reviews of this change found")
    parser.add_argument("--reviewers", help="only these, by their key in config.json: claude,codex")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    for text in filter(None, (args.target, args.base)):
        if not PLAIN.match(text):
            fail(f"{text!r} is not a pull request or the name of a branch or commit.")
    if args.known and not (Path(args.known).is_file() and args.known.isprintable()):
        fail(f"{args.known!r} is not a file.")
    try:
        config = load_config()
        wanted = named_reviewers(config, args.reviewers) if args.reviewers is not None else []
    except ValueError as error:
        fail(str(error))
    main_agent = config["main"]
    agent, name = main_agent["agent"], GUARDED_AGENTS[main_agent["agent"]]
    if agent != "claude":
        path = guard_hook.settings_file(agent)
        try:
            added = guard_hook.is_added(agent, guard_hook.read(path), path)
        except guard_hook.Refused as error:
            fail(str(error))
        if not added:
            fail(f"{name} does not have the local-only guard yet, and it would run the reviewed "
                 f"code. Add it with: python3 {SKILL_DIR}/scripts/guard_hook.py add {agent}")  # fmt: skip

    arguments = [args.target] if args.target else []
    arguments += ["--base", args.base] if args.base else []
    arguments += ["--known", shlex.quote(str(Path(args.known).resolve()))] if args.known else []
    arguments += ["--reviewers", shlex.quote(",".join(w["key"] for w in wanted))] if wanted else []
    arguments = " ".join(arguments)
    prompt = start_prompt(agent, "/thorough-review", arguments)
    answer = {"agent": agent, "model": main_agent["model"], "effort": main_agent["effort"],
              "prompt": prompt}  # fmt: skip
    if args.dry_run:
        emit({"status": "ready", **answer})
        return
    root, cli = git_out(None, "rev-parse", "--show-toplevel"), orca_cli()
    if not root or not cli:
        fail("Run this in an Orca workspace." if cli else "The orca CLI is not on PATH.")
    argv = [cli, "agent", "launch", "--worktree", f"path:{root}", "--agent", agent, "--model",
            main_agent["model"], *effort_flags(main_agent), "--prompt", prompt, "--focus",
            "--json"]  # fmt: skip
    code, out, err = sh(argv, cwd=root, timeout=300)
    try:
        reply = json.loads(out)
    except ValueError:
        reply = {}
    if code != 0 or reply.get("ok") is False:
        error = reply.get("error") or {}
        why = error.get("message") if isinstance(error, dict) else error
        fail(f"Orca could not start {name}: {why or err.strip() or out.strip()}")
    emit({"status": "started", **answer})


if __name__ == "__main__":
    main()
