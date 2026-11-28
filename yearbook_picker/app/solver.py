"""Domain logic: rectangle validation and exact-cover selection.

Terminology
-----------
* member   -- one roster entry ``{"id", "name", "group"}``.  Two members may
              share a name as long as their groups differ; the member *id* is
              the only identity the solver trusts.
* face box -- a labelled rectangle in *original image pixel* coordinates
              (``{"id", "name", "member_id", "x", "y", "w", "h"}``).  A face
              whose ``member_id`` is null while its name matches one or more
              roster members is *pending confirmation*: an editor must assign
              it to a specific same-name member.
* crop box -- a candidate crop rectangle in the same coordinates.  A crop is
              kept only when it is inside the image, has positive area, does
              not intersect a pending face, and does not *truncate* any
              confirmed face: every confirmed face it intersects must be
              contained in full.

The selection problem is an exact cover: every roster member must appear
exactly once among the chosen crops, and every original image may contribute
at most one crop.  A crop may contain faces that are not on the roster
(extras are ignored for coverage); a crop containing the same roster member
twice cannot cover that member uniquely and is rejected.  Two same-name
members are distinct entries and may both be covered by one crop.
"""
from __future__ import annotations

from typing import Any

from .storage import member_label, new_id

MAX_CROPS_PER_IMAGE = 3
MAX_IMAGES = 12


# --------------------------------------------------------------------------- #
# geometry helpers
# --------------------------------------------------------------------------- #
def valid_rect(rect: dict, img_w: int, img_h: int) -> bool:
    """True if the rect has integer positive size and lies inside the image."""
    try:
        x, y, w, h = (int(rect[k]) for k in ("x", "y", "w", "h"))
    except (KeyError, TypeError, ValueError):
        return False
    if w <= 0 or h <= 0:
        return False
    return x >= 0 and y >= 0 and x + w <= img_w and y + h <= img_h


def _rect(r: dict) -> tuple[int, int, int, int]:
    return int(r["x"]), int(r["y"]), int(r["x"]) + int(r["w"]), int(r["y"]) + int(r["h"])


def intersects(a: dict, b: dict) -> bool:
    ax1, ay1, ax2, ay2 = _rect(a)
    bx1, by1, bx2, by2 = _rect(b)
    return ax1 < bx2 and bx1 < ax2 and ay1 < by2 and by1 < ay2


def contains(outer: dict, inner: dict) -> bool:
    ox1, oy1, ox2, oy2 = _rect(outer)
    ix1, iy1, ix2, iy2 = _rect(inner)
    return ox1 <= ix1 and oy1 <= oy1 and ix2 <= ox2 and iy2 <= oy2


def _face_identity(face: dict, members_by_id: dict, names_on_roster: set[str]):
    """Classify one face and attach transient display/identity fields.

    Returns the enriched face dict with ``valid``, ``pending``,
    ``member_name``, ``member_group`` and ``label``.
    """
    face = dict(face)
    face["valid"] = True
    member_id = face.get("member_id")
    member = members_by_id.get(member_id) if member_id else None
    name = str(face.get("name", "")).strip()
    if member is not None:
        face["pending"] = False
        face["member_name"] = member["name"]
        face["member_group"] = member.get("group", "")
        face["label"] = member_label(member)
    elif member_id is not None:
        # Linked to a member that no longer exists -> needs re-confirmation.
        face["pending"] = True
        face["member_name"] = name
        face["member_group"] = ""
        face["label"] = f"{name}（待确认）" if name else "待确认"
    elif name in names_on_roster:
        # Same-name box not yet assigned to a specific member.
        face["pending"] = True
        face["member_name"] = name
        face["member_group"] = ""
        face["label"] = f"{name}（待确认）"
    else:
        # Non-roster / extra face.
        face["pending"] = False
        face["member_name"] = name
        face["member_group"] = ""
        face["label"] = name or "未命名"
    return face


# --------------------------------------------------------------------------- #
# crop validation
# --------------------------------------------------------------------------- #
def evaluate_crop(crop: dict, faces: list[dict], img_w: int, img_h: int) -> dict:
    """Return an evaluation record for one candidate crop.

    ``status`` is ``"ok"``, ``"paused"`` (intersects a pending face box) or
    ``"invalid"`` (geometry / truncation / empty problems).  Paused and
    invalid crops never reach the solver; both carry a human-readable reason.
    """
    empty = {"names": [], "extra_names": [], "member_ids": []}
    if not valid_rect(crop, img_w, img_h):
        return {"status": "invalid", "reason": "裁切框越界或面积为 0", **empty}

    member_ids: list[str | None] = []
    labels: list[str] = []
    extra_labels: list[str] = []
    for face in faces:
        if not intersects(crop, face):
            continue
        if face.get("pending"):
            return {"status": "paused",
                    "reason": f"与待确认人脸框「{face.get('name', '?')}」相交："
                              "请先在人脸框表指定该框归属，再启用此裁切框",
                    **empty}
        if not contains(crop, face):
            return {"status": "invalid",
                    "reason": f"截断人脸：{face.get('label', face.get('name', '?'))} "
                              "的人脸框未被完整包含",
                    **empty}
        label = str(face.get("label", face.get("name", "")))
        labels.append(label)
        member_id = face.get("member_id")
        member_ids.append(member_id)
        if member_id is None:
            extra_labels.append(label)

    if not labels:
        return {"status": "invalid", "reason": "裁切框内没有任何完整人脸", **empty}

    return {"status": "ok", "reason": "", "names": labels,
            "extra_names": extra_labels, "member_ids": member_ids}


def annotate(state: dict) -> dict:
    """Return *state* with evaluation data attached.

    Faces get identity/pending flags; crops get ``status/reason/names/
    extra_names/member_ids``.  The returned object is JSON serializable.
    """
    roster = state.get("roster") or []
    members_by_id = {m["id"]: m for m in roster}
    names_on_roster = {str(m.get("name", "")).strip() for m in roster}
    images = state.get("images") or []

    for image in images:
        iw, ih = int(image["width"]), int(image["height"])
        kept_faces = []
        for face in image.get("faces", []):
            face = dict(face)
            if not valid_rect(face, iw, ih):
                face["valid"] = False
                face["pending"] = bool(face.get("member_id") is None
                                        and str(face.get("name", "")).strip() in names_on_roster)
                face.setdefault("member_name", str(face.get("name", "")).strip())
                face.setdefault("member_group", "")
                face["label"] = f"{face.get('name', '?')}（坐标越界）"
            else:
                face = _face_identity(face, members_by_id, names_on_roster)
            kept_faces.append(face)
        image["faces"] = kept_faces

        for crop in image.get("crops", []):
            ev = evaluate_crop(crop, [f for f in kept_faces if f["valid"]], iw, ih)
            crop.update(ev)
            if ev["status"] == "ok":
                # A crop that repeats one roster member cannot cover it uniquely.
                roster_hits = [mid for mid in ev["member_ids"] if mid in members_by_id]
                if len(roster_hits) != len(set(roster_hits)):
                    crop["status"] = "invalid"
                    crop["reason"] = "同一名单成员在框内出现多次，无法唯一覆盖"
    return state


def pending_face_count(state: dict) -> int:
    """Number of pending (unassigned same-name) face boxes across images."""
    return sum(1 for image in state.get("images", [])
               for face in image.get("faces", []) if face.get("pending"))


# --------------------------------------------------------------------------- #
# exact-cover solver
# --------------------------------------------------------------------------- #
def _eligible_crops(state: dict) -> list[dict]:
    member_ids = {m["id"] for m in state.get("roster") or []}
    members_by_id = {m["id"]: m for m in state.get("roster") or []}
    out = []
    for image in state.get("images") or []:
        for crop in image.get("crops") or []:
            if crop.get("status") != "ok":
                continue
            hits = [mid for mid in crop.get("member_ids", []) if mid in member_ids]
            if not hits:
                continue
            unique_ids = tuple(sorted(set(hits)))
            out.append({
                "image_id": image["id"],
                "crop_id": crop["id"],
                "member_ids": unique_ids,
                "names": tuple(member_label(members_by_id[mid]) for mid in unique_ids),
            })
    return out


def solve(state: dict, limit: int = 1000) -> dict:
    """Find exact covers of the roster members.

    Returns ``{"solvable", "solutions", "truncated", "diagnosis"}``.  Each
    solution is a list of ``{"image_id", "crop_id", "member_ids", "names"}``
    entries.  Enumeration stops after *limit* solutions; ``truncated`` is set
    in that case.
    """
    roster = state.get("roster") or []
    if not roster:
        return {"solvable": False, "solutions": [], "truncated": False,
                "diagnosis": "名单为空：请先录入名单。"}

    candidates = _eligible_crops(state)
    if not candidates:
        return {"solvable": False, "solutions": [], "truncated": False,
                "diagnosis": "没有可用的裁切框：请处理待确认人脸框、修改裁切框"
                             "（避免截断人脸）或补充照片。"}

    roster_ids = [m["id"] for m in roster]
    roster_set = set(roster_ids)
    members_by_id = {m["id"]: m for m in roster}

    # Members that no valid crop can cover -> impossible, with a precise hint.
    coverable: set[str] = set()
    for cand in candidates:
        coverable.update(cand["member_ids"])
    missing = sorted(roster_set - coverable)
    if missing:
        return {
            "solvable": False, "solutions": [], "truncated": False,
            "diagnosis": "以下名单成员没有任何有效裁切框能完整覆盖："
                         + "、".join(member_label(members_by_id[mid]) for mid in missing)
                         + "。请补照片，或修改/新增裁切框。",
        }

    # Index candidates by the roster members they cover.
    by_member: dict[str, list[int]] = {mid: [] for mid in roster_ids}
    for idx, cand in enumerate(candidates):
        for mid in cand["member_ids"]:
            by_member[mid].append(idx)

    solutions: list[list[dict]] = []
    chosen: list[int] = []
    used_images: set[str] = set()
    covered: set[str] = set()

    def backtrack() -> None:
        if len(solutions) >= limit:
            return
        if len(covered) == len(roster_set):
            solutions.append([
                {"image_id": candidates[i]["image_id"],
                 "crop_id": candidates[i]["crop_id"],
                 "member_ids": list(candidates[i]["member_ids"]),
                 "names": list(candidates[i]["names"])}
                for i in chosen
            ])
            return
        # MRV: extend from the member with the fewest still-feasible crops.
        target = min(
            (mid for mid in roster_ids if mid not in covered),
            key=lambda mid: sum(
                1 for i in by_member[mid]
                if candidates[i]["image_id"] not in used_images
                and not (set(candidates[i]["member_ids"]) & covered)
            ),
        )
        for idx in by_member[target]:
            cand = candidates[idx]
            if cand["image_id"] in used_images:
                continue
            ids = set(cand["member_ids"])
            if ids & covered:
                continue
            chosen.append(idx)
            used_images.add(cand["image_id"])
            covered.update(ids)
            backtrack()
            covered.difference_update(ids)
            used_images.discard(cand["image_id"])
            chosen.pop()
            if len(solutions) >= limit:
                return

    backtrack()
    truncated = len(solutions) >= limit
    if solutions:
        return {"solvable": True, "solutions": solutions,
                "truncated": truncated, "diagnosis": ""}
    return {
        "solvable": False, "solutions": [], "truncated": False,
        "diagnosis": "现有有效裁切框无法在「每图至多一框」的约束下恰好覆盖整个名单"
                     "（可能存在互斥：覆盖某人的框与覆盖另一人的框来自同一张图）。"
                     "请调整裁切框或补充照片。",
    }


def summarize(state: dict, solution_limit: int = 1000) -> dict[str, Any]:
    """Annotate *state* and run the solver; returns the full view payload."""
    annotate(state)
    result = solve(state, limit=solution_limit)
    image_count = len(state.get("images") or [])
    crop_count = sum(len(im.get("crops") or []) for im in state.get("images") or [])
    paused_count = sum(1 for im in state.get("images") or []
                       for c in im.get("crops") or [] if c.get("status") == "paused")
    result["counts"] = {"images": image_count,
                        "crops": crop_count,
                        "roster": len(state.get("roster") or []),
                        "pending_faces": pending_face_count(state),
                        "paused_crops": paused_count}
    return result


def make_member(name: str, group: str = "") -> dict:
    """Create a new member record with a fresh id."""
    return {"id": new_id("mem"), "name": str(name).strip(),
            "group": str(group).strip()}
