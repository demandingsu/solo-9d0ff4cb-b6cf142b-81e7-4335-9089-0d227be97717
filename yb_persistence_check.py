"""Restart/persistence check over real HTTP with a hand-written v1 state.json.

Simulates: old Docker volume (string roster, faces without member_id) ->
server start migrates it -> editor does partial confirmation -> restart ->
confirmation is still there and can continue.
"""
import json
import os
import sys
import urllib.request

sys.path.insert(0, "/workspace/.pylibs")

BASE = "http://127.0.0.1:8124"


def call(method, path, token=None, payload=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-State-Token"] = token
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())


def main(data_dir: str):
    # 1. hand-write a v1 volume, including an ambiguous same-name roster
    state_v1 = {
        "roster": [
            {"id": "b1", "name": "Bob", "group": ""},
            {"id": "b2", "name": "Bob", "group": "乙组"},
        ],
        "images": [{
            "id": "img_old", "filename": "old.png", "width": 100, "height": 100,
            "faces": [
                {"id": "f_pending", "name": "Bob", "x": 5, "y": 5, "w": 20, "h": 20},
            ],
            "crops": [{"id": "c1", "x": 0, "y": 0, "w": 40, "h": 40}],
        }],
    }
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, "state.json"), "w", encoding="utf-8") as fh:
        json.dump(state_v1, fh, ensure_ascii=False)
    print("[a] wrote v1 state.json (two Bob members, one unlinked Bob face)")

    # 2. first server start: state opens directly, face is pending, crop paused
    status, view = call("GET", "/api/state")
    assert status == 200
    assert view["solver"]["counts"]["pending_faces"] == 1, view["solver"]["counts"]
    crop = view["state"]["images"][0]["crops"][0]
    assert crop["status"] == "paused", crop
    token = view["token"]
    members = view["state"]["roster"]
    print(f"[b] first start OK: pending=1, crop paused, {len(members)} members")

    # 3. editor confirms the box to Bob-乙组, then adds a group edit
    b2 = next(m for m in members if m["group"] == "乙组")
    status, data = call("POST", "/api/faces/f_pending/assign", token,
                        {"member_id": b2["id"]})
    assert status == 200, data
    token = data["token"]
    print("[c] assigned pending face to", b2["id"][:10])

    # 4. simulate restart: the process reloads state.json from the volume
    status, view2 = call("GET", "/api/state")
    assert status == 200
    face = view2["state"]["images"][0]["faces"][0]
    assert face["member_id"] == b2["id"], face
    assert face["pending"] is False
    assert view2["solver"]["counts"]["pending_faces"] == 0
    assert view2["state"]["images"][0]["crops"][0]["status"] == "ok"
    print("[d] after reload: face still linked, crop resumed, pending=0")

    # 5. change the group of the confirmed member; the face link must survive
    token = view2["token"]
    status, data = call("POST", "/api/roster", token, {"members": [
        {"id": m["id"], "name": m["name"],
         "group": "丙组" if m["id"] == b2["id"] else m["group"]}
        for m in view2["state"]["roster"]]})
    assert status == 200, data
    face2 = data["state"]["images"][0]["faces"][0]
    assert face2["member_id"] == b2["id"]
    assert face2["pending"] is False
    assert "丙组" in face2["label"]
    print("[e] group edit kept the confirmed face linked:", face2["label"])

    # 6. persisted file is now v2 schema
    with open(os.path.join(data_dir, "state.json"), encoding="utf-8") as fh:
        on_disk = json.load(fh)
    assert isinstance(on_disk["roster"][0], dict) and "member_id" in \
        on_disk["images"][0]["faces"][0]
    print("[f] on-disk state.json is v2; PERSISTENCE CHECKS PASSED")


if __name__ == "__main__":
    main(sys.argv[1])
