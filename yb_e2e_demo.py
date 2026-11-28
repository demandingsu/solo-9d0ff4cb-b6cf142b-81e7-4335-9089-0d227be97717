"""End-to-end demo driver: exercises the same-name split flow over real HTTP."""
import io
import json
import sys
import urllib.request
import zipfile

sys.path.insert(0, "/workspace/.pylibs")

from PIL import Image  # noqa: E402

BASE = "http://127.0.0.1:8123"


def call(method, path, token=None, payload=None, files=None):
    headers = {}
    if token:
        headers["X-State-Token"] = token
    data = None
    if files is not None:
        boundary = "----ybboundary7d"
        lines = []
        for field, (filename, blob, ctype) in files.items():
            lines.append(f"--{boundary}".encode())
            lines.append(
                f'Content-Disposition: form-data; name="{field}"; filename="{filename}"'.encode())
            lines.append(f"Content-Type: {ctype}".encode())
            lines.append(b"")
            lines.append(blob)
        lines.append(f"--{boundary}--".encode())
        data = b"\r\n".join(lines)
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            body = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(body) if "json" in ctype else body)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw[:120]}


def main():
    ok = True
    status, view = call("GET", "/api/state")
    token = view["token"]
    print(f"[1] GET /api/state -> {status}; roster={view['state']['roster']}")

    # load the synthetic sample via the same endpoint the page button uses
    status, data = call("POST", "/api/sample", token)
    assert status == 200, data
    token = data["token"]
    solver = data["solver"]
    print(f"[2] load sample -> {status}; images={solver['counts']['images']}, "
          f"roster={solver['counts']['roster']}, solvable={solver['solvable']}")
    assert solver["solvable"] is False, "pre-split duplicate Bob must be unsolvable"

    state = data["state"]
    bob = next(m for m in state["roster"] if m["name"] == "Bob")
    bob_faces = [f for im in state["images"] for f in im["faces"] if f["name"] == "Bob"]
    print(f"[3] one Bob member {bob['id'][:10]}... but {len(bob_faces)} Bob-labelled faces")
    assert len(bob_faces) == 3

    # same groups must be rejected
    status, err = call("POST", "/api/members/split", token,
                       {"member_id": bob["id"], "group_a": "x", "group_b": "x"})
    print(f"[4] split with identical groups -> {status} {err.get('error')}")
    assert status == 400

    # split Bob into two members
    status, data = call("POST", "/api/members/split", token,
                        {"member_id": bob["id"], "group_a": "甲组", "group_b": "乙组"})
    assert status == 200, data
    token = data["token"]
    print(f"[5] split -> {status}: {data['message']}")
    bobs = [m for m in data["state"]["roster"] if m["name"] == "Bob"]
    assert len(bobs) == 2 and {m["group"] for m in bobs} == {"甲组", "乙组"}
    assert data["solver"]["counts"]["pending_faces"] == 3
    paused = data["solver"]["counts"]["paused_crops"]
    print(f"    pending faces={data['solver']['counts']['pending_faces']}, "
          f"paused crops={paused}")
    assert paused >= 1

    # every intersecting crop is paused; non-intersecting crops stay ok
    for im in data["state"]["images"]:
        for c in im["crops"]:
            if c["status"] == "paused":
                assert "待确认" in c["reason"]
    paused_crops = [(im["id"], c["id"], c["reason"])
                    for im in data["state"]["images"] for c in im["crops"]
                    if c["status"] == "paused"]
    ok_crops = [c["id"] for im in data["state"]["images"] for c in im["crops"]
                if c["status"] == "ok"]
    print(f"[6] paused crops: {len(paused_crops)} (other {len(ok_crops)} keep participating)")
    assert paused_crops and ok_crops

    # editor assigns each pending Bob box: g1 Bob -> 甲组; g2 Bobs -> 甲/乙
    g1, g2, g3 = data["state"]["images"]
    g1_bob = next(f for f in g1["faces"] if f["name"] == "Bob")
    g2_bobs = [f for f in g2["faces"] if f["name"] == "Bob"]
    b1 = next(m for m in bobs if m["group"] == "甲组")
    b2 = next(m for m in bobs if m["group"] == "乙组")
    plan = [(g1_bob["id"], b1["id"]), (g2_bobs[0]["id"], b1["id"]),
            (g2_bobs[1]["id"], b2["id"])]
    for face_id, member_id in plan:
        status, data = call("POST", f"/api/faces/{face_id}/assign", token,
                            {"member_id": member_id})
        assert status == 200, data
        token = data["token"]
    print("[7] assigned all 3 pending boxes; pending now =",
          data["solver"]["counts"]["pending_faces"])
    assert data["solver"]["counts"]["pending_faces"] == 0
    assert data["solver"]["solvable"], data["solver"]["diagnosis"]

    # exact cover check: all 7 members once, <=1 crop per image
    sol = data["solver"]["solutions"][0]
    covered = sorted(mid for e in sol for mid in e["member_ids"])
    roster_ids = sorted(m["id"] for m in data["state"]["roster"])
    assert covered == roster_ids
    used_images = [e["image_id"] for e in sol]
    assert len(used_images) == len(set(used_images))
    both_bobs = next((e for e in sol
                      if {b1["id"], b2["id"]}.issubset(set(e["member_ids"]))), None)
    print(f"[8] exact cover OK: {len(sol)} crops; one crop contains both Bobs: "
          f"{bool(both_bobs)}; labels={[e['names'] for e in sol]}")
    assert both_bobs is not None

    # preview each chosen crop
    for e in sol:
        status, png = call("GET", f"/api/preview/{token}/{e['image_id']}/{e['crop_id']}")
        assert status == 200
        with Image.open(io.BytesIO(png)) as im:
            pass
    print(f"[9] {len(sol)} preview PNGs fetched OK")

    # download zip and inspect manifest labels
    status, blob = call("GET", f"/api/download/{token}")
    assert status == 200
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        manifest = zf.read("manifest.txt").decode()
        names = zf.namelist()
    print("[10] ZIP entries:", [n for n in names if n.endswith(".png")])
    assert "Bob（甲组）" in manifest and "Bob（乙组）" in manifest
    print("---- manifest.txt ----")
    print(manifest)

    # stale token behavior
    stale = token
    status, data2 = call("POST", "/api/reset", token)
    assert status == 200
    token = data2["token"]
    status, err = call("GET", f"/api/download/{stale}")
    print(f"[11] stale download after mutation -> {status}")
    assert status == 410

    print("\nALL DEMO CHECKS PASSED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
