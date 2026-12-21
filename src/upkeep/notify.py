"""Desktop notifications. Best effort: never fails a run."""

from __future__ import annotations

import shutil
import subprocess
import sys


def command(
    title: str, message: str, platform: str = sys.platform, path: str | None = None
) -> list[str] | None:
    if platform == "darwin":
        if shutil.which("terminal-notifier", path=path):
            return ["terminal-notifier", "-title", title, "-message", message]
        script = f"display notification {_applescript(message)} with title {_applescript(title)}"
        return ["osascript", "-e", script]
    if shutil.which("notify-send", path=path):
        return ["notify-send", "--app-name=upkeep", title, message]
    return None


def _applescript(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def send(title: str, message: str, path: str | None = None) -> bool:
    """`path` is where to look for the notifier: the job's own PATH is the bare system one."""
    argv = command(title, message, path=path)
    if not argv:
        return False
    try:
        subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return True
