"""Shared application state: database, settings and the on-disk image cache."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from PIL import Image

from . import config, imaging
from .db import DB

THUMB_PX = 512


class Ctx:
    def __init__(self, home: Path | None = None):
        self.home = Path(home) if home else config.data_dir()
        self.home.mkdir(parents=True, exist_ok=True)
        self.db = DB(self.home / "photosift.db")
        self.settings = config.load_settings()
        self.version = 0  # bumped whenever the library changes, so in-memory caches know to reload
        self._vecs = None

    def bump(self) -> None:
        self.version += 1

    def vectors(self):
        """(ids, matrix) of every embedding for the current model, cached until the library changes."""
        from .embedder import get_embedder

        emb = get_embedder(self.settings.embed.model, self.settings.embed.device)
        if self._vecs is None or self._vecs[0] != (self.version, emb.name):
            ids, mat = self.db.load_embeddings(emb.name)
            self._vecs = ((self.version, emb.name), ids, mat)
        return emb, self._vecs[1], self._vecs[2]

    def save_settings(self) -> None:
        config.save_settings(self.settings)

    # ------------------------------------------------------------ image cache

    def thumb_path(self, photo_id: int) -> Path:
        return self.home / "thumbs" / f"{photo_id % 256:02x}" / f"{photo_id}.jpg"

    def preview_path(self, photo_id: int, px: int) -> Path:
        return self.home / "previews" / str(px) / f"{photo_id % 256:02x}" / f"{photo_id}.jpg"

    def preview(self, photo_id: int, px: int) -> Path:
        """A metadata-free JPEG no larger than `px`, made from the original on first use."""
        p = self.preview_path(photo_id, px)
        if p.exists():
            return p
        row = self.db.one("SELECT path FROM photos WHERE id=?", (photo_id,))
        if row is None:
            raise KeyError(photo_id)
        im, _ = imaging.load_image(Path(row["path"]), max_side=px)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(imaging.jpeg_bytes(im, 86))
        tmp.replace(p)
        return p

    def preview_bytes(self, photo_id: int, px: int) -> bytes:
        return self.preview(photo_id, px).read_bytes()

    # How a photo looks now: with the saved edit applied, if it has one. This is what is shown, and what
    # is judged. `preview` and `thumb_path` stay the untouched photo, which editing and diagnosis work from.

    def recipe(self, photo_id: int) -> dict:
        r = self.db.one("SELECT recipe FROM edits WHERE photo_id=?", (photo_id,))
        return json.loads(r["recipe"]) if r and r["recipe"] else {}

    def look_key(self, photo_id: int) -> str:
        """Names the photo's current look: empty for the untouched photo, else a short code that changes with the edit."""
        recipe = self.recipe(photo_id)
        return hashlib.sha1(json.dumps(recipe, sort_keys=True).encode()).hexdigest()[:10] if recipe else ""

    def _look(self, photo_id: int, px: int, name: str, plain) -> Path:
        from . import editing

        recipe = self.recipe(photo_id)
        if not recipe or editing.is_identity(recipe):
            return plain()
        key = hashlib.sha1(json.dumps(recipe, sort_keys=True).encode()).hexdigest()[:10]
        p = self.home / "looks" / name / f"{photo_id % 256:02x}" / f"{photo_id}-{key}.jpg"
        if p.exists():
            return p
        try:
            # worked from a larger copy than asked for, so a crop does not leave the result short of pixels
            with Image.open(self.preview(photo_id, 2400 if px > 1024 else 1600)) as base:
                out = imaging.resized(editing.render(base, recipe), px)
        except Exception:
            return plain()  # original moved, or an edit that cannot be drawn: the untouched photo beats nothing
        p.parent.mkdir(parents=True, exist_ok=True)
        for old in p.parent.glob(f"{photo_id}-*.jpg"):  # earlier edits of the same photo
            old.unlink(missing_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(imaging.jpeg_bytes(out, 88))
        tmp.replace(p)
        return p

    def look(self, photo_id: int, px: int) -> Path:
        """A JPEG no larger than `px` of the photo as it looks now."""
        return self._look(photo_id, px, str(px), lambda: self.preview(photo_id, px))

    def look_bytes(self, photo_id: int, px: int) -> bytes:
        return self.look(photo_id, px).read_bytes()

    def look_thumb(self, photo_id: int) -> Path:
        """The thumbnail of the photo as it looks now."""
        return self._look(photo_id, THUMB_PX, "thumb", lambda: self.thumb_path(photo_id))

    def drop_cached(self, photo_id: int) -> None:
        self.thumb_path(photo_id).unlink(missing_ok=True)
        root = self.home / "previews"
        if root.exists():
            for d in root.iterdir():
                (d / f"{photo_id % 256:02x}" / f"{photo_id}.jpg").unlink(missing_ok=True)
