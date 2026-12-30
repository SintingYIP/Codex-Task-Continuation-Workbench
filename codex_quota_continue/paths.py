"""Runtime locations that work both from source and inside a frozen build."""

from __future__ import annotations

import os
import sys
from pathlib import Path


APP_NAME = "Codex任务续跑工作台"
APP_SLUG = "CodexQuotaContinue"
AUTHOR = "SintingYip"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def web_assets_dir() -> Path:
    """Return the read-only web assets bundled with the application."""

    if is_frozen():
        bundle = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
        return bundle / "codex_quota_continue" / "web"
    return Path(__file__).resolve().parent / "web"


def default_data_dir() -> Path:
    """Keep writable state out of the read-only installation directory."""

    if is_frozen():
        local = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(local) / APP_SLUG / "data"
    version_root = Path(__file__).resolve().parent.parent
    return version_root.parent / "Runtime" / "data"


def configured_data_dir(explicit: str | os.PathLike[str] | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    override = os.environ.get("CODEX_QUOTA_CONTINUE_DATA")
    if override:
        return Path(override).expanduser()
    return default_data_dir()
