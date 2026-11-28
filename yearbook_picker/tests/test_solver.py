"""Unit tests for member-based exact-cover solver and rectangle rules."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.imaging import generate_sample, sample_spec  # noqa: E402
from app.solver import (annotate, evaluate_crop, make_member, pending_face_count,  # noqa: E402
                        solve, summarize, valid_rect)
from app.storage import Store, migrate_state  # noqa: E402


def member(name, group=""):
    return make_member(name, group)


def face(fid, member_id, name, x, y, w=10, h=10):
    return {"id": fid, "name": name, "member_id": member_id,
            "x": x, "y": y, "w": w, "h": h}


def pending_face(fid, name, x, y, w=10, h=10):
    return {"id": fid, "name": name, "member_id": None,
            "x": x, "y": y, "w": w, "h": h}


def crop(cid, x, y, w, h):
    return {"id": cid, "x": x, "y": y, "w": w, "h": h}


class GeometryTests(unittest.TestCase):
    def test_valid_rect_bounds(self):
        self.assertTrue(valid_rect({"x": 0, "y": 0, "w": 10, "h": 10}, 10, 10))
        self.assertFalse(valid_rect({"x": 1, "y": 0, "w": 10, "h": 10}, 10, 10))
        self.assertFalse(valid_rect({"x": 0, "y": 0, "w": 0, "h": 10}, 10, 10))
        self.assertFalse(valid_rect({"x": 0, "y": 0, "w": -1, "h": 10}, 10, 10))
        self.assertFalse(valid_rect({"x": "a", "y": 0, "w": 1, "h": 1}, 10, 10))


class CropEvaluationTests(unittest.TestCase):
    def _face(self, fid, name, x=5, y=5, w=10, h=10, mid="m1", pending=False):
        f = face(fid, None if pending else mid, name, x, y, w, h)
        if pending:
            f["pending"] = True
            f["label"] = f"{name}（待确认）"
        else:
            f["pending"] = False
            f["label"] = name
        f["valid"] = True
        return f

    def test_full_containment_ok(self):
        ev = evaluate_crop(crop("c1", 0, 0, 30, 30),
                           [self._face("f1", "A")], 100, 100)
        self.assertEqual(ev["status"], "ok")
        self.assertEqual(ev["member_ids"], ["m1"])

    def test_truncated_face_is_rejected(self):
        ev = evaluate_crop(crop("c1", 0, 0, 10, 10),
                           [self._face("f1", "A")], 100, 100)
        self.assertEqual(ev["status"], "invalid")
        self.assertIn("截断人脸", ev["reason"])

    def test_pending_face_pauses_crop_with_reason(self):
        ev = evaluate_crop(crop("c1", 0, 0, 30, 30),
                           [self._face("f1", "Bob", pending=True)], 100, 100)
        self.assertEqual(ev["status"], "paused")
        self.assertIn("待确认", ev["reason"])
        self.assertEqual(ev["member_ids"], [])

    def test_non_intersecting_face_ignored(self):
        ev = evaluate_crop(
            crop("c1", 0, 0, 20, 20),
            [self._face("f1", "A"), self._face("f2", "B", x=80, y=80, mid="m2")],
            100, 100)
        self.assertEqual(ev["status"], "ok")
        self.assertEqual(ev["member_ids"], ["m1"])

    def test_empty_crop_invalid(self):
        ev = evaluate_crop(crop("c1", 40, 40, 5, 5),
                           [self._face("f1", "A")], 100, 100)
        self.assertEqual(ev["status"], "invalid")
        self.assertIn("没有任何完整人脸", ev["reason"])

    def test_out_of_bounds_crop_invalid(self):
        ev = evaluate_crop(crop("c1", 90, 90, 20, 20),
                           [self._face("f1", "A", x=92, y=92)], 100, 100)
        self.assertEqual(ev["status"], "invalid")


class MigrationTests(unittest.TestCase):
    def test_v1_string_roster_migrates_and_links_unique_faces(self):
        legacy = {"roster": ["Alice", "Bob"], "images": [{
            "id": "i1", "filename": "i.png", "width": 100, "height": 100,
            "faces": [{"id": "f1", "name": "Alice", "x": 1, "y": 1, "w": 5, "h": 5},
                      {"id": "f2", "name": "Zoe", "x": 8, "y": 8, "w": 5, "h": 5}],
            "crops": [],
        }]}
        migrated = migrate_state(legacy)
        members = migrated["roster"]
        self.assertEqual([m["name"] for m in members], ["Alice", "Bob"])
        self.assertTrue(all(m["id"].startswith("mem_") for m in members))
        alice_id = members[0]["id"]
        self.assertEqual(migrated["images"][0]["faces"][0]["member_id"], alice_id)
        # non-roster face stays unlinked (extra), not pending
        self.assertIsNone(migrated["images"][0]["faces"][1]["member_id"])
        result = summarize(migrated)
        self.assertEqual(result["counts"]["pending_faces"], 0)

    def test_v1_ambiguous_same_name_becomes_pending(self):
        legacy = {"roster": [
            {"id": "b1", "name": "Bob", "group": ""},
            {"id": "b2", "name": "Bob", "group": "乙组"},
        ], "images": [{
            "id": "i1", "filename": "i.png", "width": 100, "height": 100,
            "faces": [{"id": "f1", "name": "Bob", "x": 1, "y": 1, "w": 5, "h": 5}],
            "crops": [],
        }]}
        migrated = migrate_state(legacy)
        result = summarize(migrated)
        self.assertEqual(result["counts"]["pending_faces"], 1)
        self.assertEqual(pending_face_count(migrated), 1)

    def test_old_data_volume_round_trip_through_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            # hand-write a v1 state.json like an old Docker volume would hold
            import json
            (store.state_path).write_text(json.dumps({
                "roster": ["Alice"],
                "images": [{"id": "i1", "filename": "g.png", "width": 50, "height": 50,
                            "faces": [{"id": "f1", "name": "Alice",
                                       "x": 1, "y": 1, "w": 5, "h": 5}],
                            "crops": []}],
            }), encoding="utf-8")
            state = store.load_state()  # migrates in memory
            store.save_state(state)     # persists as v2
            # a brand-new store (simulated restart) opens the volume directly
            reopened = Store(tmp).load_state()
            self.assertEqual(reopened["roster"][0]["name"], "Alice")
            self.assertIn("group", reopened["roster"][0])
            self.assertEqual(reopened["images"][0]["faces"][0]["member_id"],
                             reopened["roster"][0]["id"])


class SolverTests(unittest.TestCase):
    def _state(self):
        mA, mB, mC = member("A"), member("B"), member("C")
        return {"roster": [mA, mB, mC], "images": [
            {"id": "i1", "filename": "i1.png", "width": 100, "height": 100,
             "faces": [face("f1", mA["id"], "A", 5, 5),
                       face("f2", mB["id"], "B", 30, 5)],
             "crops": [crop("c1", 0, 0, 20, 20), crop("c2", 0, 0, 50, 20)]},
            {"id": "i2", "filename": "i2.png", "width": 100, "height": 100,
             "faces": [face("f3", mC["id"], "C", 5, 5)],
             "crops": [crop("c3", 0, 0, 20, 20), crop("c4", 0, 0, 8, 8)]},
        ]}

    def test_solver_picks_one_crop_per_image_and_covers_all(self):
        state = self._state()
        result = solve(annotate(state))
        self.assertTrue(result["solvable"])
        sol = result["solutions"][0]
        ids = {(e["image_id"], e["crop_id"]) for e in sol}
        self.assertEqual(ids, {("i1", "c2"), ("i2", "c3")})
        covered = sorted(mid for e in sol for mid in e["member_ids"])
        self.assertEqual(covered, sorted(m["id"] for m in state["roster"]))

    def test_truncating_crop_is_excluded(self):
        state = self._state()
        annotate(state)
        i2 = state["images"][1]
        self.assertEqual(i2["crops"][0]["status"], "ok")
        self.assertEqual(i2["crops"][1]["status"], "invalid")

    def test_unsolvable_when_member_uncoverable(self):
        state = self._state()
        state["roster"].append(member("Z"))
        result = solve(annotate(state))
        self.assertFalse(result["solvable"])
        self.assertIn("Z", result["diagnosis"])

    def test_image_one_crop_constraint_creates_conflict(self):
        mA, mB = member("A"), member("B")
        state = {"roster": [mA, mB], "images": [{
            "id": "i1", "filename": "i.png", "width": 100, "height": 100,
            "faces": [face("f1", mA["id"], "A", 5, 5),
                      face("f2", mB["id"], "B", 60, 5)],
            "crops": [crop("c1", 0, 0, 20, 20), crop("c2", 55, 0, 20, 20)],
        }]}
        result = solve(annotate(state))
        self.assertFalse(result["solvable"])
        self.assertIn("每图至多一框", result["diagnosis"])

    def test_extra_non_roster_face_is_allowed(self):
        mA = member("A")
        state = {"roster": [mA], "images": [{
            "id": "i1", "filename": "i.png", "width": 100, "height": 100,
            "faces": [face("f1", mA["id"], "A", 5, 5),
                      pending_face("f2", "X", 30, 5)],
            "crops": [crop("c1", 0, 0, 50, 20)],
        }]}
        result = summarize(state)
        self.assertTrue(result["solvable"])
        self.assertEqual(state["images"][0]["crops"][0]["extra_names"], ["X"])

    def test_duplicate_member_in_one_crop_rejected(self):
        mA = member("A")
        state = {"roster": [mA], "images": [{
            "id": "i1", "filename": "i.png", "width": 100, "height": 100,
            "faces": [face("f1", mA["id"], "A", 5, 5),
                      face("f2", mA["id"], "A", 30, 5)],
            "crops": [crop("c1", 0, 0, 50, 20)],
        }]}
        summarize(state)
        self.assertEqual(state["images"][0]["crops"][0]["status"], "invalid")

    def test_empty_roster_reports_reason(self):
        result = solve({"roster": [], "images": []})
        self.assertFalse(result["solvable"])
        self.assertIn("名单为空", result["diagnosis"])

    def test_multiple_solutions_enumerated(self):
        mA = member("A")
        state = {"roster": [mA], "images": [
            {"id": "i1", "filename": "a.png", "width": 100, "height": 100,
             "faces": [face("f1", mA["id"], "A", 5, 5)],
             "crops": [crop("c1", 0, 0, 20, 20)]},
            {"id": "i2", "filename": "b.png", "width": 100, "height": 100,
             "faces": [face("f2", mA["id"], "A", 5, 5)],
             "crops": [crop("c2", 0, 0, 20, 20)]},
        ]}
        result = solve(annotate(state))
        self.assertTrue(result["solvable"])
        self.assertEqual(len(result["solutions"]), 2)

    def test_solution_limit_truncation_flag(self):
        images = []
        mA = member("A")
        for i in range(5):
            images.append({
                "id": f"i{i}", "filename": f"{i}.png", "width": 100, "height": 100,
                "faces": [face(f"f{i}", mA["id"], "A", 5, 5)],
                "crops": [crop(f"c{i}", 0, 0, 20, 20)],
            })
        state = {"roster": [mA], "images": images}
        result = solve(annotate(state), limit=3)
        self.assertTrue(result["solvable"])
        self.assertEqual(len(result["solutions"]), 3)
        self.assertTrue(result["truncated"])
        full = solve(annotate(state))
        self.assertEqual(len(full["solutions"]), 5)
        self.assertFalse(full["truncated"])


class SameNameMemberTests(unittest.TestCase):
    def _split_state(self):
        """Two same-name members (different groups), one pending Bob box."""
        b1 = member("Bob", "甲组")
        b2 = member("Bob", "乙组")
        mA = member("Alice")
        return b1, b2, mA, {"roster": [mA, b1, b2], "images": [
            {"id": "i1", "filename": "g.png", "width": 200, "height": 120,
             "faces": [
                 face("fA", mA["id"], "Alice", 5, 5, 20, 20),
                 pending_face("fP", "Bob", 40, 5, 20, 20),
             ],
             "crops": [
                 crop("cPaused", 35, 0, 40, 40),   # intersects pending Bob
                 crop("cAlice", 0, 0, 30, 30),      # Alice only, unaffected
             ]},
        ]}

    def test_pending_box_pauses_intersecting_crop_but_others_still_solve(self):
        b1, b2, mA, state = self._split_state()
        result = summarize(state)
        cPaused, cAlice = state["images"][0]["crops"]
        self.assertEqual(cPaused["status"], "paused")
        self.assertIn("待确认", cPaused["reason"])
        self.assertEqual(cAlice["status"], "ok")
        self.assertEqual(result["counts"]["pending_faces"], 1)
        self.assertEqual(result["counts"]["paused_crops"], 1)
        # Alice can still be covered; the two Bobs are currently uncoverable.
        self.assertFalse(result["solvable"])
        self.assertIn("Bob", result["diagnosis"])

    def test_assigning_pending_box_resumes_crop_and_solves(self):
        b1, b2, mA, state = self._split_state()
        # assign the pending box to Bob-甲组; the formerly paused crop
        # (35,0,40,40) now covers Bob-甲组 only
        state["images"][0]["faces"][1]["member_id"] = b1["id"]
        # Alice gets her own photo so i1's crop can be used for Bob-甲组
        state["images"].append({
            "id": "i2", "filename": "a.png", "width": 100, "height": 100,
            "faces": [face("fA2", mA["id"], "Alice", 5, 5, 20, 20)],
            "crops": [crop("cA2", 0, 0, 30, 30)],
        })
        # Bob-乙组 on yet another photo
        state["images"].append({
            "id": "i3", "filename": "h.png", "width": 100, "height": 100,
            "faces": [face("fB2", b2["id"], "Bob", 5, 5, 20, 20)],
            "crops": [crop("cB2", 0, 0, 30, 30)],
        })
        result = summarize(state)
        self.assertEqual(state["images"][0]["crops"][0]["status"], "ok")
        self.assertTrue(result["solvable"], result["diagnosis"])
        covered = sorted(mid for e in result["solutions"][0] for mid in e["member_ids"])
        self.assertEqual(covered, sorted(m["id"] for m in state["roster"]))

    def test_two_same_name_members_can_share_one_crop(self):
        b1 = member("Bob", "甲组")
        b2 = member("Bob", "乙组")
        state = {"roster": [b1, b2], "images": [{
            "id": "i1", "filename": "g.png", "width": 200, "height": 100,
            "faces": [face("f1", b1["id"], "Bob", 5, 5, 20, 20),
                      face("f2", b2["id"], "Bob", 40, 5, 20, 20)],
            "crops": [crop("c1", 0, 0, 80, 40)],
        }]}
        result = summarize(state)
        self.assertTrue(result["solvable"], result["diagnosis"])
        entry = result["solutions"][0][0]
        self.assertEqual(sorted(entry["member_ids"]), sorted([b1["id"], b2["id"]]))
        # labels carry the groups
        self.assertTrue(any("甲组" in n for n in entry["names"]))
        self.assertTrue(any("乙组" in n for n in entry["names"]))

    def test_group_edit_keeps_confirmed_face_with_original_member(self):
        b1 = member("Bob", "甲组")
        state = {"roster": [b1], "images": [{
            "id": "i1", "filename": "g.png", "width": 100, "height": 100,
            "faces": [face("f1", b1["id"], "Bob", 5, 5, 20, 20)],
            "crops": [crop("c1", 0, 0, 30, 30)],
        }]}
        annotate(state)
        # editor changes the group; the member id (and thus face link) survives
        state["roster"][0]["group"] = "丙组"
        annotate(state)
        f1 = state["images"][0]["faces"][0]
        self.assertEqual(f1["member_id"], b1["id"])
        self.assertFalse(f1["pending"])
        self.assertIn("丙组", f1["label"])
        self.assertTrue(solve(state)["solvable"])

    def test_ambiguous_name_without_member_id_is_pending(self):
        b1 = member("Bob", "甲组")
        b2 = member("Bob", "乙组")
        state = {"roster": [b1, b2], "images": [{
            "id": "i1", "filename": "g.png", "width": 100, "height": 100,
            "faces": [pending_face("f1", "Bob", 5, 5, 20, 20)],
            "crops": [crop("c1", 0, 0, 30, 30)],
        }]}
        result = summarize(state)
        self.assertEqual(result["counts"]["pending_faces"], 1)
        self.assertEqual(state["images"][0]["crops"][0]["status"], "paused")


class SampleTests(unittest.TestCase):
    def test_synthetic_sample_structure(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            state = generate_sample(store)
            # one Bob in roster, three Bob-labelled faces
            self.assertEqual([m["name"] for m in state["roster"]].count("Bob"), 1)
            bob_faces = [f for im in state["images"] for f in im["faces"]
                         if f["name"] == "Bob"]
            self.assertEqual(len(bob_faces), 3)
            # deliberately truncating crops exist and are rejected
            result = summarize(state)
            invalid = [c for im in state["images"] for c in im["crops"]
                       if c["status"] == "invalid"]
            self.assertTrue(invalid)
            # pre-split the duplicate Bob makes the exact cover impossible
            self.assertFalse(result["solvable"])
            for im in state["images"]:
                self.assertTrue(store.image_path(im["id"]).exists())

    def test_sample_full_split_and_assign_flow_is_solvable(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(tmp)
            state = generate_sample(store)
            summarize(state)
            bob = next(m for m in state["roster"] if m["name"] == "Bob")
            b1 = make_member("Bob", "甲组")
            b2 = make_member("Bob", "乙组")
            idx = state["roster"].index(bob)
            state["roster"][idx:idx + 1] = [b1, b2]
            bob_faces = [f for im in state["images"] for f in im["faces"]
                         if f["name"] == "Bob"]
            for f in bob_faces:
                self.assertIsNotNone(f["member_id"])  # still linked pre-migration
                f["member_id"] = None                 # split -> all pending
            result = summarize(state)
            self.assertEqual(result["counts"]["pending_faces"], 3)
            self.assertGreaterEqual(result["counts"]["paused_crops"], 1)
            # editor assigns: group1 Bob -> b1; group2 two Bobs -> b1 + b2
            g1, g2, g3 = state["images"]
            g1_faces = [f for f in g1["faces"] if f["name"] == "Bob"]
            g2_faces = [f for f in g2["faces"] if f["name"] == "Bob"]
            g1_faces[0]["member_id"] = b1["id"]
            g2_faces[0]["member_id"] = b1["id"]
            g2_faces[1]["member_id"] = b2["id"]
            result = summarize(state)
            self.assertEqual(result["counts"]["pending_faces"], 0)
            self.assertTrue(result["solvable"], result["diagnosis"])
            # every member exactly once, one crop max per image
            member_ids = [m["id"] for m in state["roster"]]
            for sol in result["solutions"]:
                covered = sorted(mid for e in sol for mid in e["member_ids"])
                self.assertEqual(covered, sorted(member_ids))
                used = [e["image_id"] for e in sol]
                self.assertEqual(len(used), len(set(used)))

    def test_sample_spec_dimensions(self):
        spec = sample_spec()
        self.assertEqual(len(spec["photos"]), 3)
        self.assertLessEqual(len(spec["photos"]), 12)
        for photo in spec["photos"]:
            self.assertLessEqual(len(photo["crops"]), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
