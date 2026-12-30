#!/usr/bin/env python3
"""Project-local launcher for Codex Task Continuation Workbench."""

from __future__ import annotations

import ctypes
import os
import sys

from codex_quota_continue.cli import main


def _prepare_console() -> None:
    """Keep Chinese diagnostics readable in cmd, PowerShell and redirected pipes."""

    if os.name == "nt":
        try:
            kernel = ctypes.WinDLL("kernel32")
            kernel.SetConsoleOutputCP(65001)
            kernel.SetConsoleCP(65001)
        except Exception:
            pass
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


if __name__ == "__main__":
    _prepare_console()
    raise SystemExit(main())
