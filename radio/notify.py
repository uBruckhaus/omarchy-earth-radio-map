"""Desktop notifications through ``notify-send`` (argv list, never a shell) for scheduled starts."""

from __future__ import annotations

import shutil
import subprocess
import threading
from typing import Callable

from .station import sanitize_text

APP_NAME = "Earth Radio Map"


def _escape(text: str) -> str:
    # notification daemons may render a little markup in the body: show it as plain text
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def notification_argv(summary: str, body: str = "", exe: str = "notify-send") -> list[str]:
    argv = [exe, f"--app-name={APP_NAME}", "--icon=audio-x-generic", "--expire-time=8000", "--"]
    argv.append(_escape(sanitize_text(summary, 160)) or APP_NAME)
    clean_body = _escape(sanitize_text(body, 300))
    if clean_body:
        argv.append(clean_body)
    return argv


def _run(argv: list[str]) -> None:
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
        pass


def send(summary: str, body: str = "", *, runner: Callable[[list[str]], None] | None = None,
         background: bool = True) -> bool:
    """Shows one notification; False when ``notify-send`` is not installed."""
    if runner is not None:
        runner(notification_argv(summary, body))
        return True
    exe = shutil.which("notify-send")
    if not exe:
        return False
    argv = notification_argv(summary, body, exe)
    if background:
        threading.Thread(target=_run, args=(argv,), daemon=True).start()
    else:
        _run(argv)
    return True
