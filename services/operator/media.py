"""Local attachments for operator-submitted posts."""
from __future__ import annotations

import json
import stat
from pathlib import Path

from services.common.db import ROOT
from services.intelligence.gate import lint_media_post

MEDIA_DIR = ROOT / "data" / "media"


def local_directory() -> bool:
    return not (MEDIA_DIR.parent.is_symlink() or MEDIA_DIR.is_symlink())


def file_ready(path: Path) -> bool:
    if path.parent != MEDIA_DIR:
        return False
    try:
        if not local_directory():
            return False
        info = path.lstat()
    except (OSError, ValueError):
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size > 0


def post_paths(value: str | None, action_type: str, caption: str | None) -> list[str]:
    if value is None:
        return []
    try:
        paths = json.loads(value) if isinstance(value, str) else None
    except (ValueError, RecursionError):
        raise ValueError("invalid media post") from None
    if (action_type != "post" or not isinstance(paths, list) or lint_media_post(caption, paths)
            or any(not isinstance(p, str) or "\0" in p or str(Path(p)) != p or not file_ready(Path(p))
                   for p in paths)):
        raise ValueError("invalid media post")
    return paths
