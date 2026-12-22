#!/usr/bin/env python3
"""First step of a repro worker that is not Claude: turns the local-only guard on in its workspace.

Usage: repro_guard.py     (in the worker's workspace, as a command of its own)

A Claude worker gets the guard from the skill it loads. The guard of any other agent is a hook in
that agent's settings, and it only acts where a marker says that a review runs. This writes that
marker, after making sure that the hook really ran for this very command.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import NO_GUARD, REPRO_MARKER, RUNS_DIRNAME, emit, git_out, guard_ran  # noqa: E402


def main():
    root = git_out(None, "rev-parse", "--show-toplevel")
    if not root or not guard_ran(root):
        emit({
            "status": "unguarded",
            "message": NO_GUARD,
            "next": "Without the guard, run nothing from this project. Hand back every row "
                    "(`handback`) with the reason that the local-only guard does not run in this "
                    "agent, write the result file, and report done.",
        })  # fmt: skip
        sys.exit(1)
    folder = Path(root) / RUNS_DIRNAME
    folder.mkdir(exist_ok=True)
    (folder / ".gitignore").write_text("*\n")
    (folder / REPRO_MARKER).write_text("The local-only guard is active in this workspace.\n")
    emit({"status": "guarded"})


if __name__ == "__main__":
    main()
