"""Shared helpers for the thorough-review scripts. Standard library only."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
RUNS_DIRNAME = ".thorough-review"
ACTIVE_MARKER = "ACTIVE"
REPRO_MARKER = "REPRO"

# The agents that can run the reviewed code: those the local-only guard is known to work in.
GUARDED_AGENTS = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity"}
GUARD_MARK = "thorough-review-guard"
# The guard runs just before the script, but the user may have to allow the command in between.
GUARD_MARK_LASTS_S = 600

SAFE_TOKEN = re.compile(r"^[A-Za-z0-9._:/@\[\]-]+$")


def sh(args, cwd=None, timeout=120):
    """Run a command without a shell. Returns (exit_code, stdout, stderr); never raises."""
    try:
        proc = subprocess.run(
            args, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError:
        return 127, "", f"{args[0]}: command not found"
    except subprocess.TimeoutExpired:
        return 124, "", f"{' '.join(args[:3])}…: timed out after {timeout}s"


def git(root, *args, timeout=120):
    return sh(["git", *args], cwd=root, timeout=timeout)


def git_out(root, *args):
    """stdout of a git command, stripped; None when it fails."""
    code, out, _ = git(root, *args)
    return out.strip() if code == 0 else None


def orca_cli():
    """The Orca executable for this session, or None when Orca is not installed."""
    return os.environ.get("ORCA_CLI_COMMAND") or shutil.which("orca")


def guard_mark(folder):
    """Where the guard leaves its mark: in Git's own folder, which no reviewed commit can fill."""
    git_dir = git_out(folder or None, "rev-parse", "--absolute-git-dir")
    return Path(git_dir) / GUARD_MARK if git_dir else None


def leave_guard_mark(folder):
    mark = guard_mark(folder)
    if mark:
        try:
            mark.write_text(str(time.time()))
        except OSError:
            pass  # then the script refuses, which is the safe side


def guard_ran(root):
    """Whether the guard saw the command that started this script. Each mark counts once."""
    mark = guard_mark(root)
    if not mark:
        return False
    try:
        age = time.time() - float(mark.read_text())
    except (OSError, ValueError):
        return False
    try:
        mark.unlink()
    except OSError:
        pass  # a sandbox may forbid it; the mark runs out by itself
    return 0 <= age <= GUARD_MARK_LASTS_S


NO_GUARD = (
    "The local-only guard did not run for this command, so nothing would stop a `git push` or a "
    "deploy while the reviewed code runs. Run the command once more, from the workspace this chat "
    "was started in. If you get this answer again, stop and tell the user what is missing. In "
    "Claude Code: the skill has to be loaded with the Skill tool, and hooks must not be turned "
    f"off. In Codex and Antigravity: `python3 {SKILL_DIR}/scripts/guard_hook.py add codex` (or "
    "`antigravity`) adds the guard, and Codex runs it only after the user has trusted it with "
    "`/hooks`. That is for the user to do, not for you."
)


def start_prompt(agent, command, arguments):
    """The first message of a coordinator. Only Claude Code knows this skill as a slash command."""
    if agent == "claude":
        return f"{command} {arguments}".strip()
    stands = f"ARGUMENTS stands for {arguments}" if arguments else "ARGUMENTS is empty"
    return (
        f"Read {SKILL_DIR}/SKILL.md in full and follow it from start to end. "
        f"In that file, CLAUDE_SKILL_DIR stands for {SKILL_DIR} and {stands}"
    )


def effort_flags(entry):
    """`--effort`, unless the model has no choice or carries it in its id."""
    return ["--effort", entry["effort"]] if entry.get("effort") else []


def load_config():
    """config.json, with optional per-machine overrides from TR_* environment variables."""
    config = json.loads((SKILL_DIR / "config.json").read_text())
    # TR_<KEY>_MODEL / TR_<KEY>_EFFORT for every reviewer key, e.g. TR_CODEX_MODEL.
    overrides = {
        "main": ("TR_MAIN_MODEL", "TR_MAIN_EFFORT"),
        "repro_workers": ("TR_REPRO_MODEL", "TR_REPRO_EFFORT"),
        **{w["key"]: (f"TR_{w['key'].upper()}_MODEL", f"TR_{w['key'].upper()}_EFFORT")
           for w in config["workers"]},
    }  # fmt: skip
    repro = config.setdefault("repro_workers", {})
    repro.setdefault("min_rows", 6)
    repro.setdefault("max_workers", 3)
    main = config["main"]
    main.setdefault("agent", "claude")
    if not repro.get("model"):
        # Without a model of its own it is the main agent once more, whatever `agent` still says.
        repro.update(agent=main["agent"], model=main["model"])
    if repro.setdefault("agent", main["agent"]) == main["agent"]:
        repro.setdefault("effort", main.get("effort"))
    for field, var in (("min_rows", "TR_REPRO_MIN_ROWS"), ("max_workers", "TR_REPRO_MAX_WORKERS")):
        if os.environ.get(var):
            repro[field] = int(os.environ[var])
    targets = {"main": config["main"], "repro_workers": repro,
               **{w["key"]: w for w in config["workers"]}}  # fmt: skip
    for key, (model_var, effort_var) in overrides.items():
        if key in targets:
            if os.environ.get(model_var):
                targets[key]["model"] = os.environ[model_var]
            if os.environ.get(effort_var):
                targets[key]["effort"] = os.environ[effort_var]
    for entry in targets.values():
        for field in ("agent", "model", "effort"):
            value = entry.get(field)
            if field == "effort" and not value:
                entry[field] = None  # some models carry their effort in the id
                continue
            if not SAFE_TOKEN.match(str(value or "")):
                raise ValueError(f"config: unsafe or missing {field!r}: {value!r}")
    keys = [w["key"] for w in config["workers"]]
    if len(set(keys)) != len(keys) or len({w["id_prefix"] for w in config["workers"]}) != len(keys):
        raise ValueError("config: each reviewer needs its own key and id_prefix")
    for name in ("main", "repro_workers"):
        if targets[name]["agent"] not in GUARDED_AGENTS:
            raise ValueError(
                f"config: {name}.agent runs the reviewed code, so it must be one the local-only "
                f"guard works in: {', '.join(GUARDED_AGENTS)}"
            )
    if repro["min_rows"] < 2 or not 1 <= repro["max_workers"] <= 6:
        raise ValueError("config: repro_workers needs min_rows >= 2 and max_workers 1-6")
    return config


def read_json(path):
    return json.loads(Path(path).read_text())


def write_json(path, value):
    Path(path).write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def emit(value):
    """Print the script's single JSON answer."""
    print(json.dumps(value, indent=2, ensure_ascii=False))
