"""Flask application: roster members, photo / box editing, solving and downloads."""
from __future__ import annotations

import io

from flask import (Flask, abort, jsonify, render_template, request, send_file)
from PIL import Image

from . import imaging
from .solver import (MAX_CROPS_PER_IMAGE, MAX_IMAGES, make_member, summarize,
                     valid_rect)
from .storage import Store, member_label, new_id


def create_app(store: Store | None = None) -> Flask:
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 16 MB request cap
    store = store or Store()

    class ApiError(Exception):
        def __init__(self, message: str, status: int = 400):
            super().__init__(message)
            self.status = status

    @app.errorhandler(ApiError)
    def _api_error(err: ApiError):
        return jsonify({"error": str(err)}), err.status

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _view() -> tuple[dict, str, dict]:
        state = store.load_state()
        token = store.calc_token(state)
        result = summarize(state)
        return state, token, result

    def _json_state(message: str = ""):
        state, token, result = _view()
        payload = {"state": state, "token": token, "solver": result}
        if message:
            payload["message"] = message
        return jsonify(payload)

    def _require_token(req) -> None:
        token = req.headers.get("X-State-Token") or (req.get_json(silent=True) or {}).get("token")
        _, current, _ = _view()
        if not token or token != current:
            raise ApiError("状态已过期：素材、框或名单已被修改，请刷新后重试。", 409)

    def _rect_payload(data: dict, image: dict) -> dict:
        rect = {k: data.get(k) for k in ("x", "y", "w", "h")}
        try:
            rect = {k: int(v) for k, v in rect.items()}
        except (TypeError, ValueError):
            raise ApiError("坐标必须是整数（原图像素）")
        if not valid_rect(rect, image["width"], image["height"]):
            raise ApiError("矩形越界或面积为 0，请按原图像素重新填写")
        return rect

    def _find_face(state: dict, face_id: str) -> tuple[dict | None, dict | None]:
        for image in state["images"]:
            found = next((f for f in image["faces"] if f["id"] == face_id), None)
            if found:
                return image, found
        return None, None

    def _resolve_member_id(state: dict, data: dict, name: str) -> str | None:
        """Resolve the target member for a face write.

        Explicit ``member_id`` wins; otherwise an unambiguously matching
        roster name is used.  An ambiguous same-name match becomes a pending
        box (``None``) so the editor must pick the exact member.
        """
        member_id = data.get("member_id")
        if member_id is not None:
            member_id = str(member_id)
            if store.find_member(state, member_id) is None:
                raise ApiError("所选名单成员不存在，请重新选择")
            return member_id
        matches = [m for m in state["roster"] if m["name"] == name]
        if len(matches) == 1:
            return matches[0]["id"]
        return None  # zero matches -> extra face; several matches -> pending

    # ------------------------------------------------------------------ #
    # pages
    # ------------------------------------------------------------------ #
    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/state")
    def get_state():
        return _json_state()

    # ------------------------------------------------------------------ #
    # roster members
    # ------------------------------------------------------------------ #
    @app.post("/api/roster")
    def set_roster():
        """Replace the whole member list.

        Accepts either the member-based payload
        (``{"members": [{"id", "name", "group", ...}]}``) or the legacy
        string-array payload (``{"roster": ["Alice", ...]}``).  Face boxes
        whose member disappears become pending (if the name is still on the
        roster) or extra faces.
        """
        _require_token(request)
        data = request.get_json(force=True)
        raw_members = data.get("members")
        raw_names = data.get("roster")

        records: list[dict] = []
        if raw_members is not None:
            if not isinstance(raw_members, list):
                raise ApiError("members 必须是数组")
            for item in raw_members:
                if not isinstance(item, dict):
                    raise ApiError("members 数组的每项必须是对象")
                name = str(item.get("name", "")).strip()
                if not name:
                    raise ApiError("姓名不能为空")
                raw_id = str(item.get("id") or "").strip()
                records.append({
                    "id": raw_id,  # filled in below (reuse or fresh)
                    "name": name,
                    "group": str(item.get("group", "")).strip(),
                })
        elif isinstance(raw_names, list):
            if not all(isinstance(n, str) for n in raw_names):
                raise ApiError("roster 必须是字符串数组")
            for raw in raw_names:
                name = raw.strip()
                if name:
                    records.append({"id": "", "name": name, "group": ""})
        else:
            raise ApiError("请求体需要 members（或 roster）字段")

        # Uniqueness: same name allowed only when the groups differ.
        seen: set[tuple[str, str]] = set()
        for rec in records:
            key = (rec["name"], rec["group"])
            if key in seen:
                label = member_label(rec)
                raise ApiError(f"名单中存在重复成员：{label}（同姓名必须用不同组别区分）")
            seen.add(key)

        with store.lock:
            state = store.load_state()
            # Reuse existing member ids for unchanged (name, group) pairs so
            # bulk saves do not break already-confirmed face assignments.
            existing = {(m["name"], m["group"]): m["id"] for m in state["roster"]}
            claimed: set[str] = set()
            for rec in records:
                if rec["id"] and rec["id"] not in claimed:
                    pass  # client-provided id wins
                else:
                    key = (rec["name"], rec["group"])
                    if key in existing and existing[key] not in claimed:
                        rec["id"] = existing[key]
                    else:
                        rec["id"] = new_id("mem")
                claimed.add(rec["id"])
            known_ids = {rec["id"] for rec in records}
            for image in state["images"]:
                for face in image["faces"]:
                    mid = face.get("member_id")
                    if mid is not None and mid not in known_ids:
                        face["member_id"] = None  # member removed -> pending/extra
            state["roster"] = records
            store.save_state(state)
        return _json_state("名单已保存")

    @app.post("/api/members/split")
    def split_member():
        """Split one same-name member into two members with distinct groups.

        Every face box previously linked to the member becomes pending
        (``member_id = null``), so the editor assigns each box individually.
        """
        _require_token(request)
        data = request.get_json(force=True)
        member_id = str(data.get("member_id", "")).strip()
        group_a = str(data.get("group_a", "")).strip()
        group_b = str(data.get("group_b", "")).strip()
        if not group_a or not group_b:
            raise ApiError("请为两位成员分别填写组别")
        if group_a == group_b:
            raise ApiError("两位成员的组别必须不同")

        with store.lock:
            state = store.load_state()
            original = store.find_member(state, member_id)
            if original is None:
                raise ApiError("要拆分的成员不存在", 404)
            name = original["name"]
            existing_groups = {m["group"] for m in state["roster"]
                               if m["name"] == name and m["id"] != member_id}
            if group_a in existing_groups or group_b in existing_groups:
                raise ApiError("该姓名下已有成员使用了相同组别，请换一个组别")

            member_a = make_member(name, group_a)
            member_b = make_member(name, group_b)
            roster = state["roster"]
            idx = next(i for i, m in enumerate(roster) if m["id"] == member_id)
            roster[idx:idx + 1] = [member_a, member_b]

            affected = 0
            for image in state["images"]:
                for face in image["faces"]:
                    if face.get("member_id") == member_id:
                        face["member_id"] = None
                        affected += 1
            store.save_state(state)
        return _json_state(f"已拆分为两位成员，{affected} 个同名框待确认归属")

    # ------------------------------------------------------------------ #
    # images
    # ------------------------------------------------------------------ #
    @app.post("/api/images")
    def upload_image():
        _require_token(request)
        upload = request.files.get("image")
        if upload is None or not upload.filename:
            raise ApiError("缺少图片文件")
        if not upload.filename.lower().endswith(".png"):
            raise ApiError("仅支持 PNG 文件")
        with store.lock:
            state = store.load_state()
            if len(state["images"]) >= MAX_IMAGES:
                raise ApiError(f"最多上传 {MAX_IMAGES} 张照片")
            if any(im["filename"] == upload.filename for im in state["images"]):
                raise ApiError("同名文件已存在")
            blob = upload.read()
            try:
                with Image.open(io.BytesIO(blob)) as im:
                    if im.format != "PNG":
                        raise ApiError("文件不是有效的 PNG 图片")
                    width, height = im.size
            except (OSError, ValueError) as exc:
                raise ApiError(f"无法解析 PNG：{exc}")
            image_id = store.new_id("img")
            store.image_path(image_id).write_bytes(blob)
            state["images"].append({
                "id": image_id, "filename": upload.filename,
                "width": width, "height": height,
                "faces": [], "crops": [],
            })
            store.save_state(state)
        return _json_state("照片已上传")

    @app.delete("/api/images/<image_id>")
    def delete_image(image_id: str):
        _require_token(request)
        with store.lock:
            state = store.load_state()
            image = store.find_image(state, image_id)
            if image is None:
                raise ApiError("图片不存在", 404)
            state["images"] = [im for im in state["images"] if im["id"] != image_id]
            path = store.image_path(image_id)
            if path.exists():
                path.unlink()
            store.save_state(state)
        return _json_state("照片已删除")

    # ------------------------------------------------------------------ #
    # faces
    # ------------------------------------------------------------------ #
    @app.post("/api/images/<image_id>/faces")
    def add_face(image_id: str):
        _require_token(request)
        data = request.get_json(force=True)
        name = str(data.get("name", "")).strip()
        if not name:
            raise ApiError("姓名不能为空")
        with store.lock:
            state = store.load_state()
            image = store.find_image(state, image_id)
            if image is None:
                raise ApiError("图片不存在", 404)
            rect = _rect_payload(data, image)
            member_id = _resolve_member_id(state, data, name)
            if member_id is not None:
                # keep the stored label coherent with the chosen member
                name = store.find_member(state, member_id)["name"]
            image["faces"].append({
                "id": store.new_id("face"), "name": name,
                "member_id": member_id, **rect,
            })
            store.save_state(state)
        return _json_state("人脸框已添加")

    @app.put("/api/faces/<face_id>")
    def update_face(face_id: str):
        _require_token(request)
        data = request.get_json(force=True)
        with store.lock:
            state = store.load_state()
            target_image, found = _find_face(state, face_id)
            if found is None:
                raise ApiError("人脸框不存在", 404)
            if "name" in data:
                name = str(data["name"]).strip()
                if not name:
                    raise ApiError("姓名不能为空")
                found["name"] = name
            rect = _rect_payload(data, target_image)
            found.update(rect)
            # Re-resolve membership whenever the request carries identity data.
            if "member_id" in data or "name" in data:
                member_id = _resolve_member_id(state, data, found["name"])
                found["member_id"] = member_id
                if member_id is not None:
                    found["name"] = store.find_member(state, member_id)["name"]
            store.save_state(state)
        return _json_state("人脸框已更新")

    @app.post("/api/faces/<face_id>/assign")
    def assign_face(face_id: str):
        """Assign a (usually pending) face box to a concrete roster member."""
        _require_token(request)
        data = request.get_json(force=True)
        member_id = data.get("member_id")
        with store.lock:
            state = store.load_state()
            _, found = _find_face(state, face_id)
            if found is None:
                raise ApiError("人脸框不存在", 404)
            if member_id in (None, ""):
                found["member_id"] = None  # move back to pending/extra
            else:
                member = store.find_member(state, str(member_id))
                if member is None:
                    raise ApiError("所选名单成员不存在")
                found["member_id"] = member["id"]
                found["name"] = member["name"]
            store.save_state(state)
        return _json_state("人脸框归属已确认")

    @app.delete("/api/faces/<face_id>")
    def delete_face(face_id: str):
        _require_token(request)
        with store.lock:
            state = store.load_state()
            for image in state["images"]:
                before = len(image["faces"])
                image["faces"] = [f for f in image["faces"] if f["id"] != face_id]
                if len(image["faces"]) != before:
                    break
            else:
                raise ApiError("人脸框不存在", 404)
            store.save_state(state)
        return _json_state("人脸框已删除")

    # ------------------------------------------------------------------ #
    # crops
    # ------------------------------------------------------------------ #
    @app.post("/api/images/<image_id>/crops")
    def add_crop(image_id: str):
        _require_token(request)
        data = request.get_json(force=True)
        with store.lock:
            state = store.load_state()
            image = store.find_image(state, image_id)
            if image is None:
                raise ApiError("图片不存在", 404)
            if len(image["crops"]) >= MAX_CROPS_PER_IMAGE:
                raise ApiError(f"每张原图最多 {MAX_CROPS_PER_IMAGE} 个候选裁切框")
            rect = _rect_payload(data, image)
            image["crops"].append({"id": store.new_id("crop"), **rect})
            store.save_state(state)
        return _json_state("候选裁切框已添加")

    @app.put("/api/crops/<crop_id>")
    def update_crop(crop_id: str):
        _require_token(request)
        data = request.get_json(force=True)
        with store.lock:
            state = store.load_state()
            found = None
            for image in state["images"]:
                found = next((c for c in image["crops"] if c["id"] == crop_id), None)
                if found:
                    target_image = image
                    break
            if found is None:
                raise ApiError("裁切框不存在", 404)
            rect = _rect_payload(data, target_image)
            found.update(rect)
            store.save_state(state)
        return _json_state("预览已刷新")

    @app.delete("/api/crops/<crop_id>")
    def delete_crop(crop_id: str):
        _require_token(request)
        with store.lock:
            state = store.load_state()
            for image in state["images"]:
                before = len(image["crops"])
                image["crops"] = [c for c in image["crops"] if c["id"] != crop_id]
                if len(image["crops"]) != before:
                    break
            else:
                raise ApiError("裁切框不存在", 404)
            store.save_state(state)
        return _json_state("裁切框已删除")

    # ------------------------------------------------------------------ #
    # sample / reset
    # ------------------------------------------------------------------ #
    @app.post("/api/sample")
    def load_sample():
        _require_token(request)
        with store.lock:
            state = imaging.generate_sample(store)
            store.save_state(state)
        return _json_state("已载入合成样例")

    @app.post("/api/reset")
    def reset_all():
        _require_token(request)
        with store.lock:
            for image in store.load_state().get("images", []):
                path = store.image_path(image["id"])
                if path.exists():
                    path.unlink()
            store.save_state({"roster": [], "images": []})
        return _json_state("已清空全部素材")

    # ------------------------------------------------------------------ #
    # preview / download (token-gated: stale tokens are rejected)
    # ------------------------------------------------------------------ #
    def _resolve_token(token: str) -> tuple[dict, str]:
        state = store.load_state()
        current = store.calc_token(state)
        if token != current:
            abort(410, description="该链接已失效：名单、素材或框有改动，请用当前页面重新预览/下载。")
        return state, current

    @app.get("/api/raw/<image_id>")
    def raw_image(image_id):
        state = store.load_state()
        image = store.find_image(state, image_id)
        if image is None:
            abort(404)
        path = store.image_path(image_id)
        if not path.exists():
            abort(404)
        return send_file(path, mimetype="image/png")

    @app.get("/api/preview/<token>/<image_id>/<crop_id>")
    def preview_crop(token, image_id, crop_id):
        state, _ = _resolve_token(token)
        image = store.find_image(state, image_id)
        if image is None:
            abort(404)
        crop = next((c for c in image["crops"] if c["id"] == crop_id), None)
        if crop is None:
            abort(404)
        try:
            png = imaging.render_crop_png(store.image_path(image_id), crop)
        except ValueError:
            abort(400)
        return send_file(io.BytesIO(png), mimetype="image/png")

    @app.get("/api/download/<token>")
    def download_zip(token):
        state, current = _resolve_token(token)
        result = summarize(state)
        if not result["solutions"]:
            abort(409, description="当前状态无解，无法下载。")
        zip_path = store.zip_path(current)
        if not zip_path.exists():
            imaging.build_solution_zip(store, state, result["solutions"][0], current)
        return send_file(zip_path, mimetype="application/zip",
                         as_attachment=True, download_name=f"yearbook_{current[:12]}.zip")

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    return app


def main() -> None:  # pragma: no cover
    create_app().run(host="0.0.0.0", port=8000, debug=False)


if __name__ == "__main__":  # pragma: no cover
    main()
