"""
core/filesystem_photos.py

Filesystem-based Photos API for MPD v2 — vendor-neutral, reads directly
from the album folders under PHOTO_PATH_SHARED / personal paths.

Implements the three methods that router handlers expect:
  list_folders()              → list of {id, name}
  list_photos(folder_id)      → list of {id, filename, additional}
  list_items(folder_id, type) → list of {id, filename, additional}

Vorschaubilder erzeugt dieses Modul nicht mehr. Bis 3.0.540 gab es hier
eine zweite, aeltere Erzeugung (JPEG, 200/400/1200 px, Ordner
THUMB_CACHE_DIR/fs/) fuer /api/memories-thumb; seither liefert auch diese
Route aus core/thumb_pipeline. Ein noch vorhandener Ordner fs/ ist
Altbestand und wird von nichts mehr gelesen.
"""

import logging
from pathlib import Path
from typing import List, Dict, Optional

from core.media_types import (PHOTO_EXTS as _PHOTO_EXTS,
                              VIDEO_EXTS as _VIDEO_EXTS,
                              MEDIA_EXTS as _MEDIA_EXTS)

logger = logging.getLogger(__name__)


class FilesystemPhotosAPI:

    def __init__(self, base: Path):
        self.base = Path(base).resolve()

    # ── Listing ───────────────────────────────────────────────────

    def list_folders(self) -> List[Dict]:
        """Top-level subdirectories of base/, sorted by name. Hidden dirs
        (`.something`) are skipped so backup/system folders never surface."""
        if not self.base.is_dir():
            return []
        out = []
        for entry in sorted(self.base.iterdir()):
            if entry.is_dir() and not entry.name.startswith("."):
                out.append({"id": entry.name, "name": entry.name})
        return out

    def list_photos(self, folder_id) -> List[Dict]:
        """Photo files (still images) inside one album folder."""
        return self._list(folder_id, _PHOTO_EXTS)

    def list_items(self, folder_id, item_type: Optional[str] = None) -> List[Dict]:
        """All media (photos + videos) by default; filter via item_type."""
        if item_type == "photo":
            return self._list(folder_id, _PHOTO_EXTS)
        if item_type == "video":
            return self._list(folder_id, _VIDEO_EXTS)
        return self._list(folder_id, _MEDIA_EXTS)

    def _list(self, folder_id, exts: set) -> List[Dict]:
        """Files in one album folder filtered by extension set. Goes through
        `_safe_subdir`, so any caller-supplied path-traversal attempt
        ('../foo', '/etc/passwd') yields an empty list, never an exception."""
        folder = self._safe_subdir(str(folder_id))
        if folder is None:
            return []
        items = []
        for f in sorted(folder.iterdir()):
            if not f.is_file():
                continue
            if f.suffix.lower() not in exts:
                continue
            items.append({
                "id"      : f"{folder.name}/{f.name}",
                "filename": f.name,
                "additional": {
                    "thumbnail": {"cache_key": ""},
                },
            })
        return items

    # ── Path-traversal protection ─────────────────────────────────

    def _safe_subdir(self, name: str) -> Optional[Path]:
        """Allows only subdirectories directly under base."""
        candidate = (self.base / name).resolve()
        if not candidate.is_relative_to(self.base):
            logger.warning("Path-traversal attempt (folder): %s", name)
            return None
        if not candidate.is_dir():
            return None
        if candidate == self.base:
            return None
        return candidate
