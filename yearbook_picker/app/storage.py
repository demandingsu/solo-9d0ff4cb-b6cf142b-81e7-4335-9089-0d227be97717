"""Persistence layer: JSON state, image files, download invalidation.

On-disk layout (``DATA_DIR`` defaults to ``./instance``)::

    state.json
    uploads/<image_id>.png
    downloads/<token>.zip        # stale zips are removed on every mutation

State schema (v2)
-----------------
* ``roster`` is a list of members: ``{"id", "name", "group"}``.  Two members
  may share a name as long as their groups differ; faces are linked to a
  member through ``face["member_id"]``.  A face with ``member_id = null``
  whose name still exists on the roster is *pending confirmation*: the editor
  must say which same-name member it belongs to.
* Legacy v1 state (string roster, faces without ``member_id``) is migrated
  transparently in :meth:`Store.load_state`, so old data volumes open
  directly and confirmation can continue after a restart.

The *download token* is the SHA-256 of the canonical JSON of the whole
state.  Any change to the roster, an image, a face box or a crop box changes
the token, so previously issued preview / download URLs stop working.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import threading
import uuid
from pathlib import Path

# Annotation-only keys, never persisted (and excluded from state tokens).
TRANSIENT_CROP_KEYS = {"status", "reason", "extra_names", "names", "member_ids"}
TRANSIENT_FACE_KEYS = {"valid", "pending", "member_name", "member_group", "label"}


def default_data_dir() -> Path:
    return Path(os.environ.get("YEARBOOK_DATA_DIR", Path(__file__).resolve().parent.parent / "instance"))


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def member_label(member: dict) -> str:
    """Display label for a member: ``姓名`` or ``姓名（组别）``."""
    name = str(member.get("name", "")).strip()
    group = str(member.get("group", "")).strip()
    return f"{name}（{group}）" if group else name


def migrate_state(state: dict) -> dict:
    """Bring legacy / partial state up to the member-based schema in place.

    * string roster -> one member per distinct name (empty group);
    * faces of a uniquely-matched roster name are linked to that member;
    * faces of an ambiguous (duplicated) roster name become pending
      (``member_id = null``) so the editor assigns them one by one;
    * faces of non-roster names stay unlinked (treated as extra faces).
    """
    state.setdefault("roster", [])
    state.setdefault("images", [])

    roster = state["roster"]
    if roster and isinstance(roster[0], dict):
        # Already v2: just make sure every member has all keys.
        for member in roster:
            member.setdefault("id", new_id("mem"))
            member.setdefault("name", str(member.get("name", "")).strip())
            member.setdefault("group", str(member.get("group", "")).strip())
    else:
        old_names: list[str] = []
        seen: set[str] = set()
        for raw in roster:
            name = str(raw).strip()
            if name and name not in seen:
                seen.add(name)
                old_names.append(name)
        state["roster"] = [{"id": new_id("mem"), "name": name, "group": ""}
                           for name in old_names]

    # Resolve face -> member links.  A face whose name matches exactly one
    # roster member is linked to them; matching several members makes it
    # pending; non-roster names remain extra faces.  Existing valid links are
    # preserved (so confirmed boxes stay confirmed across group edits).
    name_to_ids: dict[str, list[str]] = {}
    for member in state["roster"]:
        name_to_ids.setdefault(member["name"], []).append(member["id"])
    valid_member_ids = {m["id"] for m in state["roster"]}
    for image in state.get("images", []):
        for face in image.get("faces", []):
            name = str(face.get("name", "")).strip()
            ids = name_to_ids.get(name, [])
            existing = face.get("member_id")
            if existing and existing in valid_member_ids:
                continue
            face["member_id"] = ids[0] if len(ids) == 1 else None
    return state


class Store:
    """File-backed store with a process-wide re-entrant write lock."""

    def __init__(self, data_dir: str | os.PathLike | None = None):
        self.data_dir = Path(data_dir) if data_dir else default_data_dir()
        self.uploads_dir = self.data_dir / "uploads"
        self.downloads_dir = self.data_dir / "downloads"
        self.state_path = self.data_dir / "state.json"
        self.lock = threading.RLock()
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.downloads_dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------ #
    # state
    # ------------------------------------------------------------------ #
    @staticmethod
    def clean_state(state: dict) -> dict:
        """Strip annotation keys so only user-authored data is persisted."""
        state = copy.deepcopy(state)
        for image in state.get("images", []):
            for face in image.get("faces", []):
                for key in TRANSIENT_FACE_KEYS:
                    face.pop(key, None)
            for crop in image.get("crops", []):
                for key in TRANSIENT_CROP_KEYS:
                    crop.pop(key, None)
        return state

    def load_state(self) -> dict:
        if not self.state_path.exists():
            return {"roster": [], "images": []}
        with self.state_path.open("r", encoding="utf-8") as fh:
            raw = json.load(fh)
        raw.setdefault("roster", [])
        raw.setdefault("images", [])
        is_legacy = bool(raw["roster"]) and not isinstance(raw["roster"][0], dict)
        state = migrate_state(self.clean_state(raw))
        if is_legacy:
            # Persist the migrated v2 schema once so member ids stay stable
            # across requests/restarts (old data volumes open directly).
            with self.lock:
                tmp = self.state_path.with_suffix(".json.tmp")
                with tmp.open("w", encoding="utf-8") as fh:
                    json.dump(self.clean_state(state), fh, ensure_ascii=False, indent=2)
                os.replace(tmp, self.state_path)
        return state

    def save_state(self, state: dict) -> str:
        """Persist the state, invalidate old downloads, return new token."""
        with self.lock:
            state = self.clean_state(state)
            tmp = self.state_path.with_suffix(".json.tmp")
            with tmp.open("w", encoding="utf-8") as fh:
                json.dump(state, fh, ensure_ascii=False, indent=2)
            os.replace(tmp, self.state_path)
            self.invalidate_downloads()
            return self.calc_token(state)

    @staticmethod
    def calc_token(state: dict) -> str:
        canonical = json.dumps(Store.clean_state(state),
                               ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # ------------------------------------------------------------------ #
    # downloads
    # ------------------------------------------------------------------ #
    def invalidate_downloads(self) -> None:
        """Remove every previously generated zip (old downloads die on change)."""
        for path in self.downloads_dir.glob("*.zip"):
            try:
                path.unlink()
            except OSError:
                pass

    def zip_path(self, token: str) -> Path:
        return self.downloads_dir / f"{token}.zip"

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    @staticmethod
    def new_id(prefix: str) -> str:
        return new_id(prefix)

    def image_path(self, image_id: str) -> Path:
        # ids are generated locally; keep the lookup confined to uploads_dir
        safe = Path(image_id).name
        return self.uploads_dir / f"{safe}.png"

    def find_image(self, state: dict, image_id: str) -> dict | None:
        return next((im for im in state.get("images", []) if im["id"] == image_id), None)

    @staticmethod
    def find_member(state: dict, member_id: str) -> dict | None:
        return next((m for m in state.get("roster", []) if m.get("id") == member_id), None)
