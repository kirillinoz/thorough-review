"""Shows a review in the Reven desktop app, when that is installed.

The app follows the run directory by itself: it draws the map of the change, explains it step by
step, and lets the user edit, add and post comments. The review never depends on it, so nothing
here may fail or take time.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

APP = "Reven.app/Contents/MacOS/reven"


def find_viewer():
    """The app's executable, or None. TR_VIEWER names another one, or `off`."""
    chosen = os.environ.get("TR_VIEWER")
    if chosen:
        return chosen if os.access(chosen, os.X_OK) else None
    for folder in (Path.home() / "Applications", Path("/Applications")):
        if os.access(folder / APP, os.X_OK):
            return str(folder / APP)
    return shutil.which("reven")


def show(run_dir):
    """Tells the app about a new run. Whether it opens a window is one of the app's settings.
    Returns whether the app was started."""
    viewer = find_viewer()
    if not viewer:
        return False
    try:
        # A session of its own: the app outlives this script and the agent's shell.
        subprocess.Popen(
            [viewer, "started", str(run_dir)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )  # fmt: skip
    except OSError:
        return False
    return True
