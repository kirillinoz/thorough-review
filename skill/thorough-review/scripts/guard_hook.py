#!/usr/bin/env python3
"""Puts the local-only guard into the hooks of a coordinator that is not Claude Code.

Usage: guard_hook.py status|add|remove codex|antigravity

Claude Code gets the guard from the skill itself. Codex and Antigravity know no such thing, so
their own settings have to name it. It is in the user's settings then, but does nothing outside a
review: it looks for the marker that prepare.py writes.

Prints one JSON object: `status` is `added`, `missing` or `error`. Only the user runs this, or an
app on the user's click; an agent never does it on its own.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import GUARDED_AGENTS, emit  # noqa: E402

GUARD = Path(__file__).resolve().with_name("guard_local_only.py")
# Antigravity gives each group of hooks a name.
GROUP = "thorough-review-guard"
EVENT = "PreToolUse"
TIMEOUT_S = 10
TRUST = ("Codex skips a new hook until you trust it: start `codex` once, type /hooks and trust the "
         "one that runs guard_local_only.py.")  # fmt: skip


class Refused(Exception):
    """The settings are not in a shape this script can change safely."""


def settings_file(agent):
    if agent == "codex":
        home = os.environ.get("CODEX_HOME") or Path.home() / ".codex"
        return Path(home) / "hooks.json"
    return Path.home() / ".gemini" / "config" / "hooks.json"


def entry(matcher):
    command = {"type": "command", "command": f'python3 "{GUARD}"', "timeout": TIMEOUT_S}
    return {"matcher": matcher, "hooks": [command]}


def read(path):
    try:
        text = path.read_text()
    except FileNotFoundError:
        return {}
    except OSError as error:
        raise Refused(f"Can't read {path}: {error.strerror}") from error
    try:
        settings = json.loads(text) if text.strip() else {}
    except ValueError as error:
        raise Refused(f"{path} is not valid JSON, so it was left alone: {error}") from error
    if not isinstance(settings, dict):
        raise Refused(f"{path} has an unexpected shape, so it was left alone.")
    return settings


def write(path, settings):
    """In one step, so an agent that starts right now never reads half a file."""
    path = path.resolve()  # keep a link that leads to the user's dotfiles
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    handle, part = tempfile.mkstemp(dir=path.parent, prefix=path.name)
    try:
        with os.fdopen(handle, "w") as file:
            json.dump(settings, file, indent=2, ensure_ascii=False)
            file.write("\n")
        os.chmod(part, mode)
        os.replace(part, path)
    except BaseException:
        os.unlink(part)
        raise


def is_ours(group):
    hooks = group.get("hooks") if isinstance(group, dict) else None
    return isinstance(hooks, list) and any(
        isinstance(hook, dict) and GUARD.name in str(hook.get("command")) for hook in hooks
    )


def codex_groups(settings, path):
    hooks = settings.setdefault("hooks", {})
    groups = hooks.setdefault(EVENT, []) if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        raise Refused(f"{path} has an unexpected shape, so it was left alone.")
    return groups


def is_added(agent, settings, path):
    if agent == "codex":
        return entry("Bash") in codex_groups(settings, path)
    return settings.get(GROUP) == {EVENT: [entry("run_command")]}


def add(agent, settings, path):
    if agent != "codex":
        settings[GROUP] = {EVENT: [entry("run_command")]}
        return
    # At the end, or in the place of an older one: Codex ties the user's trust to a hook's place.
    groups = codex_groups(settings, path)
    places = [place for place, group in enumerate(groups) if is_ours(group)]
    if places:
        groups[places[0]] = entry("Bash")
    else:
        groups.append(entry("Bash"))


def remove(agent, settings, path):
    if agent == "codex":
        groups = codex_groups(settings, path)
        groups[:] = [group for group in groups if not is_ours(group)]
    else:
        settings.pop(GROUP, None)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["status", "add", "remove"])
    parser.add_argument("agent", choices=[agent for agent in GUARDED_AGENTS if agent != "claude"])
    args = parser.parse_args()
    path = settings_file(args.agent)
    try:
        settings = read(path)
        added = is_added(args.agent, settings, path)
        if args.command == "add" and not added:
            add(args.agent, settings, path)
            write(path, settings)
            added = True
        elif args.command == "remove":
            before = json.dumps(settings)
            remove(args.agent, settings, path)
            if json.dumps(settings) != before:
                write(path, settings)
            added = False
    except (Refused, OSError) as error:
        emit({"status": "error", "message": str(error)})
        sys.exit(1)
    answer = {"status": "added" if added else "missing", "agent": args.agent, "file": str(path)}
    if added and args.agent == "codex":
        answer["next"] = TRUST
    emit(answer)


if __name__ == "__main__":
    main()
