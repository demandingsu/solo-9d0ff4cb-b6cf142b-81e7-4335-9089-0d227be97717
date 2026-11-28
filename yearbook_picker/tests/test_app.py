"""End-to-end tests through the Flask HTTP layer (in-process test client)."""
import io
import json
import os
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image  # noqa: E402

from app.app import create_app  # noqa: E402
from app.storage import Store  # noqa: E402


def png_bytes(color=(120, 160, 220), size=(200, 120)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    buf.seek(0)
    return buf


class AppIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.app = create_app(self.store)
        self.client = self.app.test_client()
        self.token = self.client.get("/api/state").get_json()["token"]
        self.headers = {"X-State-Token": self.token}

    def tearDown(self):
        self.tmp.cleanup()

    def _post_json(self, path, payload):
        return self._follow(self.client.post(
            path, headers={**self.headers, "Content-Type": "application/json"},
            json=payload))

    def _refresh_token(self):
        self.token = self.client.get("/api/state").get_json()["token"]
        self.headers = {"X-State-Token": self.token}

    def _follow(self, res):
        """Adopt the rotated token from a successful mutation response."""
        if res.status_code == 200 and res.get_json().get("token"):
            self.token = res.get_json()["token"]
            self.headers = {"X-State-Token": self.token}
        return res

    def _state(self):
        return self.client.get("/api/state").get_json()

    def _roster(self, members):
        res = self._post_json("/api/roster", {"members": members})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self._refresh_token()
        return self._state()["state"]["roster"]

    def _upload(self, filename="group.png", size=(200, 120)):
        with png_bytes(size=size) as buf:
            res = self.client.post(
                "/api/images", headers=self.headers,
                data={"image": (buf, filename)},
                content_type="multipart/form-data")
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        image_id = res.get_json()["state"]["images"][0]["id"]
        self._refresh_token()
        return image_id

    def _add_face(self, image_id, name, member_id, x, y, w=40, h=50):
        res = self._post_json(f"/api/images/{image_id}/faces",
                              {"name": name, "member_id": member_id,
                               "x": x, "y": y, "w": w, "h": h})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self._refresh_token()
        return res.get_json()["state"]["images"][0]["faces"][-1]["id"]

    # ------------------------------------------------------------------ #
    def test_health_and_index(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("社团年册选片", page.get_data(as_text=True))

    def test_stale_token_is_rejected(self):
        stale_token = self.token
        res = self._post_json("/api/roster", {"members": [{"name": "Alice"}]})
        self.assertEqual(res.status_code, 200)
        stale = self.client.post(
            "/api/roster",
            headers={"X-State-Token": stale_token,
                     "Content-Type": "application/json"},
            json={"members": [{"name": "Bob"}]})
        self.assertEqual(stale.status_code, 409)

    def test_roster_rejects_duplicate_member_and_accepts_groups(self):
        res = self._post_json("/api/roster", {"members": [
            {"name": "Bob", "group": "甲组"},
            {"name": "Bob", "group": "甲组"},
        ]})
        self.assertEqual(res.status_code, 400)
        self.assertIn("重复成员", res.get_json()["error"])
        # same name, different groups is fine
        res = self._post_json("/api/roster", {"members": [
            {"name": "Bob", "group": "甲组"},
            {"name": "Bob", "group": "乙组"},
        ]})
        self.assertEqual(res.status_code, 200)

    def test_legacy_string_roster_still_accepted(self):
        res = self._post_json("/api/roster", {"roster": ["Alice", "Bob"]})
        self.assertEqual(res.status_code, 200)
        roster = res.get_json()["state"]["roster"]
        self.assertEqual([m["name"] for m in roster], ["Alice", "Bob"])
        self.assertTrue(all(m["id"].startswith("mem_") for m in roster))

    def test_bulk_roster_save_keeps_ids_of_unchanged_members(self):
        # member-table style save establishes members with ids and a face
        data = self._post_json("/api/roster", {"members": [
            {"name": "Bob", "group": "甲组"},
            {"name": "Bob", "group": "乙组"},
        ]})
        roster = data.get_json()["state"]["roster"]
        b1, b2 = roster
        image_id = self._upload()
        face_id = self._add_face(image_id, "Bob", b1["id"], 10, 10, 30, 40)
        # bulk textarea style save (no ids): same name+group, plus a new member
        res = self._post_json("/api/roster", {"members": [
            {"name": "Bob", "group": "甲组"},
            {"name": "Bob", "group": "乙组"},
            {"name": "Carol", "group": ""},
        ]})
        self.assertEqual(res.status_code, 200)
        new_roster = res.get_json()["state"]["roster"]
        ids = {(m["name"], m["group"]): m["id"] for m in new_roster}
        # unchanged pairs keep their original ids -> the face stays confirmed
        self.assertEqual(ids[("Bob", "甲组")], b1["id"])
        self.assertEqual(ids[("Bob", "乙组")], b2["id"])
        faces = res.get_json()["state"]["images"][0]["faces"]
        self.assertEqual(next(f for f in faces if f["id"] == face_id)["member_id"],
                         b1["id"])

    def test_full_workflow_upload_solve_preview_download(self):
        members = self._roster([{"name": "Alice"}, {"name": "Bob"}, {"name": "Carol"}])
        ids = {m["name"]: m["id"] for m in members}
        image_id = self._upload()

        # non-PNG rejected
        res = self.client.post("/api/images", headers=self.headers,
                               data={"image": (io.BytesIO(b"gif89a"), "x.gif")},
                               content_type="multipart/form-data")
        self.assertEqual(res.status_code, 400)

        for name, x in (("Alice", 10), ("Bob", 70), ("Carol", 130)):
            self._add_face(image_id, name, ids[name], x, 10)

        # a truncating crop must be flagged invalid
        res = self._post_json(f"/api/images/{image_id}/crops",
                              {"x": 0, "y": 0, "w": 30, "h": 30})
        self.assertEqual(res.status_code, 200)
        bad_crop_id = res.get_json()["state"]["images"][0]["crops"][0]["id"]
        self._refresh_token()
        self.assertEqual(self._state()["solver"]["solvable"], False)
        self.assertEqual(
            self._state()["state"]["images"][0]["crops"][0]["status"], "invalid")

        # valid crop containing every face -> solvable
        res = self._post_json(f"/api/images/{image_id}/crops",
                              {"x": 0, "y": 0, "w": 200, "h": 120})
        self.assertEqual(res.status_code, 200)
        good_crop_id = res.get_json()["state"]["images"][0]["crops"][1]["id"]
        self._refresh_token()
        state = self._state()
        self.assertTrue(state["solver"]["solvable"])
        self.assertEqual(len(state["solver"]["solutions"][0]), 1)

        # crop cap
        self.assertEqual(
            self._post_json(f"/api/images/{image_id}/crops",
                            {"x": 0, "y": 0, "w": 50, "h": 60}).status_code, 200)
        res = self._post_json(f"/api/images/{image_id}/crops",
                              {"x": 0, "y": 0, "w": 10, "h": 10})
        self.assertEqual(res.status_code, 400)

        # preview renders at the exact crop size
        res = self.client.get(f"/api/preview/{self.token}/{image_id}/{good_crop_id}")
        self.assertEqual(res.status_code, 200)
        with Image.open(io.BytesIO(res.data)) as im:
            self.assertEqual(im.size, (200, 120))
        # invalid crop still previews but never participates in solutions
        self.assertEqual(
            self.client.get(f"/api/preview/{self.token}/{image_id}/{bad_crop_id}").status_code,
            200)

        # zip contains crops + a manifest naming every member
        res = self.client.get(f"/api/download/{self.token}")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.mimetype, "application/zip")
        with zipfile.ZipFile(io.BytesIO(res.data)) as zf:
            names = zf.namelist()
            self.assertTrue(any(n.endswith(".png") for n in names))
            self.assertIn("manifest.txt", names)
            manifest = zf.read("manifest.txt").decode("utf-8")
            for name in ("Alice", "Bob", "Carol"):
                self.assertIn(name, manifest)
        self.assertTrue(self.store.zip_path(self.token).exists())

    def test_mutation_invalidates_old_downloads_and_urls(self):
        members = self._roster([{"name": "Alice"}])
        image_id = self._upload("g.png")
        self._add_face(image_id, "Alice", members[0]["id"], 10, 10, 30, 40)
        self._post_json(f"/api/images/{image_id}/crops",
                        {"x": 0, "y": 0, "w": 100, "h": 80})
        self._refresh_token()

        old_token = self.token
        self.assertEqual(self.client.get(f"/api/download/{old_token}").status_code, 200)

        self._post_json("/api/roster", {"members": [{"name": "Alice"}, {"name": "Bob"}]})
        self._refresh_token()
        self.assertFalse(self.store.zip_path(old_token).exists())
        self.assertEqual(self.client.get(f"/api/download/{old_token}").status_code, 410)

        image = self._state()["state"]["images"][0]
        crop_id = image["crops"][0]["id"]
        self.assertEqual(
            self.client.get(f"/api/preview/{old_token}/{image_id}/{crop_id}").status_code,
            410)

    def test_unsolvable_state_blocks_download(self):
        self._roster([{"name": "Alice"}])
        self._refresh_token()
        self.assertEqual(self.client.get(f"/api/download/{self.token}").status_code, 409)

    def test_sample_endpoint_and_reset(self):
        res = self.client.post("/api/sample", headers=self.headers)
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(len(data["state"]["images"]), 3)
        self._refresh_token()

        res = self.client.post("/api/reset", headers=self.headers)
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["state"]["images"], [])
        self.assertEqual(data["state"]["roster"], [])
        self.assertEqual(os.listdir(self.store.uploads_dir), [])

    def test_image_limit_enforced(self):
        for i in range(12):
            res = self.client.post(
                "/api/images", headers=self.headers,
                data={"image": (png_bytes(), f"g{i}.png")},
                content_type="multipart/form-data")
            self.assertEqual(res.status_code, 200)
            self._refresh_token()
        res = self.client.post(
            "/api/images", headers=self.headers,
            data={"image": (png_bytes(), "g12.png")},
            content_type="multipart/form-data")
        self.assertEqual(res.status_code, 400)
        self.assertIn("12", res.get_json()["error"])

    def test_face_and_crop_crud(self):
        members = self._roster([{"name": "Alice"}])
        image_id = self._upload()
        face_id = self._add_face(image_id, "Alice", members[0]["id"], 10, 10, 30, 40)

        # out-of-bounds rectangle rejected
        res = self._post_json(f"/api/images/{image_id}/faces",
                              {"name": "Bob", "member_id": None,
                               "x": 190, "y": 10, "w": 30, "h": 40})
        self.assertEqual(res.status_code, 400)

        # coordinate update keeps the same member link
        res = self._follow(self.client.put(
            f"/api/faces/{face_id}",
            headers={**self.headers, "Content-Type": "application/json"},
            json={"name": "Alice", "member_id": members[0]["id"],
                  "x": 12, "y": 12, "w": 30, "h": 40}))
        self.assertEqual(res.status_code, 200)
        face0 = res.get_json()["state"]["images"][0]["faces"][0]
        self.assertEqual(face0["member_id"], members[0]["id"])
        self.assertEqual(face0["x"], 12)

        # renaming the box while keeping the member id: the stored label is
        # normalized back to the member's name (identity comes from the id)
        res = self._follow(self.client.put(
            f"/api/faces/{face_id}",
            headers={**self.headers, "Content-Type": "application/json"},
            json={"name": "Alicia", "member_id": members[0]["id"],
                  "x": 12, "y": 12, "w": 30, "h": 40}))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.get_json()["state"]["images"][0]["faces"][0]["name"], "Alice")

        # renaming without a member id re-resolves by name; an unknown name
        # becomes an extra (unlinked) face rather than a roster member
        res = self._follow(self.client.put(
            f"/api/faces/{face_id}",
            headers={**self.headers, "Content-Type": "application/json"},
            json={"name": "Zoe", "member_id": None,
                  "x": 12, "y": 12, "w": 30, "h": 40}))
        self.assertEqual(res.status_code, 200)
        face0 = res.get_json()["state"]["images"][0]["faces"][0]
        self.assertEqual(face0["name"], "Zoe")
        self.assertIsNone(face0["member_id"])

        # crop add / update / delete
        res = self._post_json(f"/api/images/{image_id}/crops",
                              {"x": 0, "y": 0, "w": 100, "h": 80})
        crop_id = res.get_json()["state"]["images"][0]["crops"][0]["id"]
        res = self._follow(self.client.put(
            f"/api/crops/{crop_id}",
            headers={**self.headers, "Content-Type": "application/json"},
            json={"x": 0, "y": 0, "w": 120, "h": 90}))
        self.assertEqual(res.status_code, 200)
        res = self._follow(self.client.delete(f"/api/crops/{crop_id}",
                                              headers=self.headers))
        self.assertEqual(res.status_code, 200)
        res = self._follow(self.client.delete(f"/api/faces/{face_id}",
                                              headers=self.headers))
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self.client.delete("/api/faces/nope",
                                            headers=self.headers).status_code, 404)


class SameNameFlowTests(unittest.TestCase):
    """End-to-end behaviour of the same-name split feature."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(self.tmp.name)
        self.client = create_app(self.store).test_client()
        self._refresh()

    def tearDown(self):
        self.tmp.cleanup()

    def _refresh(self):
        self.token = self.client.get("/api/state").get_json()["token"]
        self.headers = {"X-State-Token": self.token}

    def _post(self, path, payload):
        res = self.client.post(
            path, headers={**self.headers, "Content-Type": "application/json"},
            json=payload)
        if res.status_code == 200 and res.get_json().get("token"):
            self._refresh()
        return res

    def _upload(self):
        with png_bytes(size=(300, 200)) as buf:
            res = self.client.post(
                "/api/images", headers=self.headers,
                data={"image": (buf, "g.png")},
                content_type="multipart/form-data")
        self.assertEqual(res.status_code, 200)
        self._refresh()
        return res.get_json()["state"]["images"][0]["id"]

    def test_split_assign_pause_resume_and_download_labels(self):
        # one Bob in the roster, two Bob-labelled faces
        roster = self._post("/api/roster", {"members": [
            {"name": "Alice"}, {"name": "Bob"}, {"name": "Carol"},
        ]}).get_json()["state"]["roster"]
        alice, bob, carol = (next(m for m in roster if m["name"] == n)
                             for n in ("Alice", "Bob", "Carol"))
        image_id = self._upload()

        def add_face(name, member_id, x):
            res = self._post(f"/api/images/{image_id}/faces",
                             {"name": name, "member_id": member_id,
                              "x": x, "y": 10, "w": 40, "h": 50})
            self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
            return res.get_json()["state"]["images"][0]["faces"][-1]["id"]

        f_alice = add_face("Alice", alice["id"], 10)
        f_bob1 = add_face("Bob", bob["id"], 80)
        f_bob2 = add_face("Bob", bob["id"], 150)
        f_carol = add_face("Carol", carol["id"], 220)

        # crop over both Bobs (and nothing else truncating)
        res = self._post(f"/api/images/{image_id}/crops",
                         {"x": 70, "y": 0, "w": 130, "h": 90})
        self.assertEqual(res.status_code, 200)
        # pre-split the crop is invalid: the same member appears twice
        state = self.client.get("/api/state").get_json()
        self.assertEqual(state["state"]["images"][0]["crops"][0]["status"], "invalid")

        # split Bob with two distinct groups
        res = self._post("/api/members/split",
                         {"member_id": bob["id"], "group_a": "甲组", "group_b": "乙组"})
        self.assertEqual(res.status_code, 200, res.get_data(as_text=True))
        self.assertIn("待确认", res.get_json()["message"])
        # same groups rejected
        bad = self.client.post(
            "/api/members/split",
            headers={**self.headers, "Content-Type": "application/json"},
            json={"member_id": alice["id"], "group_a": "x", "group_b": "x"})
        self.assertEqual(bad.status_code, 400)

        view = self.client.get("/api/state").get_json()
        bobs = [m for m in view["state"]["roster"] if m["name"] == "Bob"]
        self.assertEqual(len(bobs), 2)
        self.assertEqual({m["group"] for m in bobs}, {"甲组", "乙组"})
        # every former Bob face is now pending and the crop is paused
        self.assertEqual(view["solver"]["counts"]["pending_faces"], 2)
        crop_view = view["state"]["images"][0]["crops"][0]
        self.assertEqual(crop_view["status"], "paused")
        self.assertIn("待确认", crop_view["reason"])

        # other crops on the image keep participating while this one is paused:
        # an Alice-only crop that does not touch the pending Bob boxes stays ok
        res = self._post(f"/api/images/{image_id}/crops",
                         {"x": 0, "y": 0, "w": 60, "h": 90})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.get_json()["state"]["images"][0]["crops"][1]["status"], "ok")
        # a full-width crop covering everyone makes the whole roster solvable
        # once the two Bob boxes are assigned
        res = self._post(f"/api/images/{image_id}/crops",
                         {"x": 0, "y": 0, "w": 270, "h": 90})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.get_json()["state"]["images"][0]["crops"][2]["status"], "paused")

        # assign the two pending boxes to different members
        b1, b2 = bobs
        for face_id, member in ((f_bob1, b1), (f_bob2, b2)):
            res = self._post(f"/api/faces/{face_id}/assign",
                             {"member_id": member["id"]})
            self.assertEqual(res.status_code, 200)
        view = self.client.get("/api/state").get_json()
        self.assertEqual(view["solver"]["counts"]["pending_faces"], 0)
        # paused crops resume; both Bobs can share one crop now
        statuses = {c["id"]: c["status"] for c in view["state"]["images"][0]["crops"]}
        self.assertTrue(all(s == "ok" for s in statuses.values()))
        self.assertTrue(view["solver"]["solvable"], view["solver"]["diagnosis"])
        sol = view["solver"]["solutions"][0]
        covered = sorted(mid for e in sol for mid in e["member_ids"])
        self.assertEqual(covered, sorted(m["id"] for m in view["state"]["roster"]))

        # download manifest and filenames carry name + group
        res = self.client.get(f"/api/download/{self.token}")
        self.assertEqual(res.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(res.data)) as zf:
            manifest = zf.read("manifest.txt").decode("utf-8")
            self.assertIn("Bob（甲组）", manifest)
            self.assertIn("Bob（乙组）", manifest)
            pngs = [n for n in zf.namelist() if n.endswith(".png")]
            self.assertTrue(any("Bob" in n for n in pngs))

    def test_new_same_name_face_requires_explicit_member(self):
        roster = self._post("/api/roster", {"members": [
            {"name": "Bob", "group": "甲组"},
            {"name": "Bob", "group": "乙组"},
        ]}).get_json()["state"]["roster"]
        image_id = self._upload()
        # no member_id and an ambiguous name -> face is stored as pending
        res = self._post(f"/api/images/{image_id}/faces",
                         {"name": "Bob", "x": 10, "y": 10, "w": 30, "h": 40})
        self.assertEqual(res.status_code, 200)
        face0 = res.get_json()["state"]["images"][0]["faces"][0]
        self.assertIsNone(face0["member_id"])
        self.assertTrue(face0["pending"])
        # explicit member id links it directly
        res = self._post(f"/api/images/{image_id}/faces",
                         {"name": "Bob", "member_id": roster[0]["id"],
                          "x": 80, "y": 10, "w": 30, "h": 40})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(
            res.get_json()["state"]["images"][0]["faces"][1]["member_id"],
            roster[0]["id"])
        # unknown member id is rejected
        res = self._post(f"/api/images/{image_id}/faces",
                         {"name": "Bob", "member_id": "mem_nope",
                          "x": 10, "y": 60, "w": 30, "h": 30})
        self.assertEqual(res.status_code, 400)

    def test_group_edit_keeps_confirmed_face_linked(self):
        roster = self._post("/api/roster", {"members": [
            {"name": "Bob", "group": "甲组"},
        ]}).get_json()["state"]["roster"]
        image_id = self._upload()
        face_id = self._post(
            f"/api/images/{image_id}/faces",
            {"name": "Bob", "member_id": roster[0]["id"],
             "x": 10, "y": 10, "w": 30, "h": 40}).get_json()[
            "state"]["images"][0]["faces"][0]["id"]
        # rename the group only; member id stays the same
        res = self._post("/api/roster", {"members": [
            {"id": roster[0]["id"], "name": "Bob", "group": "丙组"},
        ]})
        self.assertEqual(res.status_code, 200)
        view = self.client.get("/api/state").get_json()
        face0 = view["state"]["images"][0]["faces"][0]
        self.assertEqual(face0["id"], face_id)
        self.assertEqual(face0["member_id"], roster[0]["id"])
        self.assertFalse(face0["pending"])
        self.assertIn("丙组", face0["label"])

    def test_removing_member_marks_its_faces_pending_or_extra(self):
        roster = self._post("/api/roster", {"members": [
            {"name": "Alice"}, {"name": "Bob"},
        ]}).get_json()["state"]["roster"]
        alice, bob = roster
        image_id = self._upload()
        self._post(f"/api/images/{image_id}/faces",
                   {"name": "Alice", "member_id": alice["id"],
                    "x": 10, "y": 10, "w": 30, "h": 40})
        self._post(f"/api/images/{image_id}/faces",
                   {"name": "Bob", "member_id": bob["id"],
                    "x": 80, "y": 10, "w": 30, "h": 40})
        # keep only Alice: Bob's box loses its link but the name is gone from
        # the roster, so it becomes an extra face rather than pending
        res = self._post("/api/roster",
                         {"members": [{"id": alice["id"], "name": "Alice", "group": ""}]})
        self.assertEqual(res.status_code, 200)
        faces = res.get_json()["state"]["images"][0]["faces"]
        by_name = {f["name"]: f for f in faces}
        self.assertEqual(by_name["Alice"]["member_id"], alice["id"])
        self.assertIsNone(by_name["Bob"]["member_id"])
        self.assertFalse(by_name["Bob"]["pending"])


class PersistenceTests(unittest.TestCase):
    def test_v1_volume_opens_and_confirmation_survives_restart(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        store = Store(tmp.name)
        # write an old-schema state.json + a real PNG upload
        client = create_app(store).test_client()
        with png_bytes() as buf:
            # bootstrap through the API while the schema is already v2, then
            # hand-rewrite state.json to v1 to mimic an old data volume
            token = client.get("/api/state").get_json()["token"]
            up = client.post("/api/images", headers={"X-State-Token": token},
                             data={"image": (buf, "g.png")},
                             content_type="multipart/form-data")
            image_id = up.get_json()["state"]["images"][0]["id"]
        v1 = {
            "roster": ["Alice", "Bob"],
            "images": [{
                "id": image_id, "filename": "g.png", "width": 200, "height": 120,
                "faces": [{"id": "f1", "name": "Alice",
                           "x": 10, "y": 10, "w": 30, "h": 40}],
                "crops": [],
            }],
        }
        (store.state_path).write_text(json.dumps(v1), encoding="utf-8")

        # "restart": a brand-new app/store over the same data directory
        store2 = Store(tmp.name)
        client2 = create_app(store2).test_client()
        view = client2.get("/api/state").get_json()
        self.assertEqual([m["name"] for m in view["state"]["roster"]],
                         ["Alice", "Bob"])
        alice = view["state"]["roster"][0]
        self.assertEqual(
            view["state"]["images"][0]["faces"][0]["member_id"], alice["id"])
        self.assertEqual(view["solver"]["counts"]["pending_faces"], 0)
        token2 = view["token"]
        # persisted back to v2 on first write, then reopen again
        res = client2.post(
            "/api/roster", headers={"X-State-Token": token2,
                                    "Content-Type": "application/json"},
            json={"members": [{"id": alice["id"], "name": "Alice", "group": "一班"},
                               {"name": "Bob", "group": ""}]})
        self.assertEqual(res.status_code, 200)
        token3 = res.get_json()["token"]
        view3 = create_app(Store(tmp.name)).test_client().get("/api/state").get_json()
        self.assertEqual(view3["state"]["roster"][0]["group"], "一班")
        self.assertEqual(
            view3["state"]["images"][0]["faces"][0]["member_id"], alice["id"])
        self.assertEqual(view3["token"], token3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
