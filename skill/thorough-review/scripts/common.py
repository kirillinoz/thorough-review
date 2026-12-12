"""Shared helpers for the thorough-review scripts. Standard library only."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
RUNS_DIRNAME = ".thorough-review"
ACTIVE_MARKER = "ACTIVE"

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
    repro.setdefault("agent", "claude")
    repro.setdefault("model", config["main"]["model"])
    repro.setdefault("effort", config["main"]["effort"])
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
    for name, entry in targets.items():
        for field in ("agent", "model", "effort"):
            value = entry.get(field)
            if field == "effort" and name not in ("main", "repro_workers") and not value:
                entry[field] = None  # some models carry their effort in the id
                continue
            if not SAFE_TOKEN.match(str(value or "")):
                raise ValueError(f"config: unsafe or missing {field!r}: {value!r}")
    keys = [w["key"] for w in config["workers"]]
    if len(set(keys)) != len(keys) or len({w["id_prefix"] for w in config["workers"]}) != len(keys):
        raise ValueError("config: each reviewer needs its own key and id_prefix")
    if repro["agent"] != "claude":
        # The local-only guard is a Claude Code hook; another agent would reproduce without it.
        raise ValueError("config: repro_workers.agent must be claude")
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
