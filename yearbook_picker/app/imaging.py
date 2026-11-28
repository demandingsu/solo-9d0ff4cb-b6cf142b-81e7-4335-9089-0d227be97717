"""Pillow helpers: crop rendering, zip packaging, synthetic sample generation."""
from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .solver import valid_rect

# --------------------------------------------------------------------------- #
# crop rendering
# --------------------------------------------------------------------------- #
def render_crop_png(image_path: str | Path, crop: dict) -> bytes:
    """Return PNG bytes of *crop* cut from the original image."""
    with Image.open(image_path) as im:
        im.load()
        if not valid_rect(crop, im.width, im.height):
            raise ValueError("crop box is outside the image or empty")
        box = (int(crop["x"]), int(crop["y"]),
               int(crop["x"]) + int(crop["w"]), int(crop["y"]) + int(crop["h"]))
        cropped = im.crop(box)
        buf = io.BytesIO()
        cropped.save(buf, format="PNG")
        return buf.getvalue()


# --------------------------------------------------------------------------- #
# zip packaging
# --------------------------------------------------------------------------- #
_SAFE_RE = re.compile(r"[^\w.-]+", re.UNICODE)


def safe_filename(name: str) -> str:
    cleaned = _SAFE_RE.sub("_", name.strip()).strip("._")
    return cleaned or "unnamed"


def build_solution_zip(store, state: dict, solution: list[dict], token: str) -> Path:
    """Package one selected combination; returns the zip path.

    The zip contains one PNG per chosen crop (named after the covered members,
    including their groups) plus ``manifest.txt`` mapping each file to its
    source photo and box.
    """
    images = {im["id"]: im for im in state["images"]}
    roster = state.get("roster") or []
    order = {member["id"]: idx for idx, member in enumerate(roster)}
    out = store.zip_path(token)

    # Order entries by roster order so the archive reads like the name list.
    ordered = sorted(
        solution,
        key=lambda entry: min(order[mid] for mid in entry["member_ids"] if mid in order),
    )

    manifest: list[str] = ["# yearbook picker export",
                           f"# token: {token}",
                           "# file | source image | members (name/group) | "
                           "crop box (x,y,w,h in original pixels)",
                           ""]
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for index, entry in enumerate(ordered, start=1):
            image = images[entry["image_id"]]
            crop = next(c for c in image["crops"] if c["id"] == entry["crop_id"])
            png = render_crop_png(store.image_path(entry["image_id"]), crop)
            label = safe_filename("-".join(entry["names"]))
            fname = f"{index:02d}_{label}.png"
            zf.writestr(fname, png)
            manifest.append(
                f"{fname} | {image['filename']} | {', '.join(entry['names'])} "
                f"[{', '.join(entry['member_ids'])}] | "
                f"{crop['x']},{crop['y']},{crop['w']},{crop['h']}"
            )
        zf.writestr("manifest.txt", "\n".join(manifest) + "\n")
    return out


# --------------------------------------------------------------------------- #
# synthetic sample
# --------------------------------------------------------------------------- #
def _font() -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    return ImageFont.load_default()


def _draw_person(draw: ImageDraw.ImageDraw, box: tuple[int, int, int, int],
                 name: str, color: tuple[int, int, int]) -> None:
    """Draw a cartoon person (shoulders + head + name) inside *box*."""
    x1, y1, x2, y2 = box
    draw.rounded_rectangle(box, radius=14, fill=color, outline=(30, 30, 30), width=3)
    head_r = max(12, (x2 - x1) // 5)
    cx, cy = (x1 + x2) // 2, y1 + head_r + 8
    draw.ellipse((cx - head_r, cy - head_r, cx + head_r, cy + head_r),
                 fill=(255, 235, 205), outline=(80, 60, 40), width=2)
    draw.rounded_rectangle((cx - head_r - 6, cy + head_r, cx + head_r + 6, y2 - 22),
                           radius=10, fill=(70, 100, 170))
    draw.text((x1 + 8, y2 - 18), name, fill=(255, 255, 255), font=_font())


def _make_photo(path: Path, size: tuple[int, int],
                persons: list[dict]) -> None:
    image = Image.new("RGB", size, (235, 240, 246))
    draw = ImageDraw.Draw(image)
    palette = [(200, 80, 90), (90, 150, 100), (210, 150, 60),
               (110, 110, 190), (160, 90, 160), (70, 150, 160),
               (150, 150, 90)]
    for i, person in enumerate(persons):
        _draw_person(draw,
                     (person["x"], person["y"],
                      person["x"] + person["w"], person["y"] + person["h"]),
                     person["name"], palette[i % len(palette)])
    draw.text((10, 8), path.stem, fill=(60, 60, 60), font=_font())
    image.save(path, format="PNG")


def sample_spec() -> dict:
    """Declarative description of the synthetic sample (also used by tests).

    The roster mistakenly keeps a single ``Bob`` although three Bob-labelled
    faces exist across the photos (two of them side by side in group2).  The
    intended demo flow is: split Bob into two members with different groups,
    assign every pending Bob box, and watch the paused crops come back into
    the exact-cover solve -- including one crop that contains both Bobs.
    """
    return {
        "roster": ["Alice", "Bob", "Carol", "Dan", "Eve", "Frank"],
        "photos": [
            {
                "filename": "group1.png", "size": [900, 500],
                "faces": [
                    {"name": "Alice", "x": 50, "y": 90, "w": 140, "h": 170},
                    {"name": "Carol", "x": 250, "y": 90, "w": 140, "h": 170},
                    {"name": "Gina", "x": 450, "y": 90, "w": 140, "h": 170},
                    {"name": "Bob", "x": 650, "y": 90, "w": 140, "h": 170},
                ],
                "crops": [
                    {"x": 30, "y": 60, "w": 390, "h": 220},   # Alice + Carol
                    {"x": 30, "y": 60, "w": 150, "h": 200},   # truncates Alice
                    {"x": 630, "y": 60, "w": 180, "h": 220},  # Bob only
                ],
            },
            {
                "filename": "group2.png", "size": [800, 480],
                "faces": [
                    {"name": "Dan", "x": 80, "y": 100, "w": 150, "h": 180},
                    {"name": "Eve", "x": 250, "y": 100, "w": 150, "h": 180},
                    {"name": "Bob", "x": 430, "y": 100, "w": 150, "h": 180},
                    {"name": "Bob", "x": 600, "y": 100, "w": 150, "h": 180},
                ],
                "crops": [
                    {"x": 60, "y": 80, "w": 700, "h": 220},   # all four (both Bobs)
                    {"x": 60, "y": 80, "w": 340, "h": 220},   # Dan + Eve only
                    {"x": 410, "y": 80, "w": 170, "h": 220},  # first Bob only
                ],
            },
            {
                "filename": "group3.png", "size": [760, 460],
                "faces": [
                    {"name": "Frank", "x": 100, "y": 120, "w": 160, "h": 190},
                    {"name": "Alice", "x": 420, "y": 120, "w": 160, "h": 190},
                ],
                "crops": [
                    {"x": 80, "y": 100, "w": 200, "h": 230},   # Frank
                    {"x": 400, "y": 100, "w": 200, "h": 230},  # Alice (alt shot)
                    {"x": 80, "y": 100, "w": 120, "h": 150},   # truncates Frank
                ],
            },
        ],
    }


def generate_sample(store) -> dict:
    """Create the synthetic photos and return a fully populated state dict."""
    from .solver import make_member
    from .storage import Store  # local import: avoid cycle at import time

    spec = sample_spec()
    members = [make_member(name) for name in spec["roster"]]
    id_by_name: dict[str, str] = {}
    for member in members:
        id_by_name.setdefault(member["name"], member["id"])
    state: dict = {"roster": members, "images": []}
    for photo in spec["photos"]:
        image_id = store.new_id("img")
        path = store.image_path(image_id)
        _make_photo(path, tuple(photo["size"]), photo["faces"])
        with Image.open(path) as im:
            width, height = im.size
        faces = [{
            "id": store.new_id("face"),
            "member_id": id_by_name.get(f["name"]),  # non-roster faces stay extras
            **f,
        } for f in photo["faces"]]
        state["images"].append({
            "id": image_id,
            "filename": photo["filename"],
            "width": width,
            "height": height,
            "faces": faces,
            "crops": [{"id": store.new_id("crop"), **c} for c in photo["crops"]],
        })
    return state


if __name__ == "__main__":  # pragma: no cover - manual sample inspection
    import sys

    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("sample_out")
    target.mkdir(parents=True, exist_ok=True)
    for photo in sample_spec()["photos"]:
        _make_photo(target / photo["filename"], tuple(photo["size"]), photo["faces"])
    (target / "sample_state.json").write_text(
        json.dumps(sample_spec(), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"sample written to {target}")
