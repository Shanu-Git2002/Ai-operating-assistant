"""
Builds the image avatar from a triptych PNG: three faces side by side —
  1. neutral (mouth closed, eyes open)   2. talking (mouth open)   3. eyes closed

    python tools/make_holo_avatar.py "path/to/triptych.png"

Writes assets/avatar/face.png, face_talk.png, face_blink.png (cleaned of stray
specks, pixel-aligned to the neutral face, cropped to the same box) and
meta.json with the mouth / eye regions, found by diffing the images.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageFilter

OUT = Path(__file__).resolve().parent.parent / "assets" / "avatar"


def _main_blob(alpha: np.ndarray) -> np.ndarray:
    """Keeps only the connected region that contains the face (geodesic
    reconstruction from the centre), dropping the stray specks around it."""
    mask = Image.fromarray(((alpha > 24) * 255).astype(np.uint8))
    h, w = alpha.shape
    seed = np.zeros_like(alpha, dtype=np.uint8)
    seed[h // 3: h // 2, w // 2 - 20: w // 2 + 20] = 255
    cur = Image.fromarray(seed)
    small_mask = mask
    for _ in range(2000):
        nxt = Image.fromarray(np.minimum(np.array(cur.filter(ImageFilter.MaxFilter(5))),
                                         np.array(small_mask)))
        if np.array_equal(np.array(nxt), np.array(cur)):
            break
        cur = nxt
    keep = np.array(cur.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.GaussianBlur(1.5)))
    return keep.astype(np.float32) / 255.0


def _shift(ref: np.ndarray, img: np.ndarray, r: int = 14) -> tuple[int, int]:
    """Integer (dy, dx) that best aligns img's alpha onto ref's."""
    a = ref[::2, ::2]
    best, arg = None, (0, 0)
    for dy in range(-r, r + 1, 2):
        for dx in range(-r, r + 1, 2):
            b = np.roll(np.roll(img, dy, 0), dx, 1)[::2, ::2]
            d = float(np.abs(a - b).mean())
            if best is None or d < best:
                best, arg = d, (dy, dx)
    y0, x0 = arg
    for dy in range(y0 - 2, y0 + 3):
        for dx in range(x0 - 2, x0 + 3):
            d = float(np.abs(ref - np.roll(np.roll(img, dy, 0), dx, 1)).mean())
            if d < best:
                best, arg = d, (dy, dx)
    return arg


def _region(diff: np.ndarray, frac: float = 0.30, pad: int = 14) -> list[int]:
    """Box around the strongest change (blurred), not every pixel that differs:
    AI-made variants differ slightly everywhere, the mouth/eyes differ most."""
    d = np.array(Image.fromarray(np.clip(diff, 0, 255).astype(np.uint8))
                 .filter(ImageFilter.GaussianBlur(8))).astype(np.float32)
    py, px = np.unravel_index(int(d.argmax()), d.shape)
    mask = Image.fromarray(((d > d.max() * frac) * 255).astype(np.uint8))
    seed = np.zeros(d.shape, np.uint8)
    seed[py, px] = 255
    cur = Image.fromarray(seed)
    for _ in range(600):
        nxt = Image.fromarray(np.minimum(np.array(cur.filter(ImageFilter.MaxFilter(3))), np.array(mask)))
        if np.array_equal(np.array(nxt), np.array(cur)):
            break
        cur = nxt
    ys, xs = np.nonzero(np.array(cur))
    return [int(xs.min()) - pad, int(ys.min()) - pad, int(xs.max()) + pad, int(ys.max()) + pad]


def main(src: str) -> None:
    im = np.array(Image.open(src).convert("RGBA")).astype(np.float32)
    H, W = im.shape[:2]
    third = W // 3
    faces = []
    for k in range(3):
        f = im[:, k * third:(k + 1) * third].copy()
        f[..., 3] *= _main_blob(f[..., 3])
        faces.append(f)

    ref_a = faces[0][..., 3]
    for k in (1, 2):
        dy, dx = _shift(ref_a, faces[k][..., 3])
        faces[k] = np.roll(np.roll(faces[k], dy, 0), dx, 1)
        print(f"face {k + 1}: aligned by dy={dy}, dx={dx}")

    union = np.maximum.reduce([f[..., 3] for f in faces]) > 8
    ys, xs = np.nonzero(union)
    pad = 8
    x0, y0 = max(0, xs.min() - pad), max(0, ys.min() - pad)
    x1, y1 = min(third, xs.max() + pad), min(H, ys.max() + pad)
    faces = [f[y0:y1, x0:x1] for f in faces]

    rgb = [f[..., :3].mean(-1) * (f[..., 3] / 255.0) for f in faces]
    mouth = _region(np.abs(rgb[1] - rgb[0]))
    eyes = _region(np.abs(rgb[2] - rgb[0]))

    # Eyes: the diff blob usually holds one eye; the face is symmetric, so
    # mirror it about the face's centre line for the other one.
    a0 = faces[0][..., 3]
    cx = float((a0.sum(0) * np.arange(a0.shape[1])).sum() / a0.sum())
    ex0, ey0, ex1, ey1 = eyes
    if ex1 < cx:                       # found the left eye
        left = [ex0, ey0, ex1, ey1]
    else:                              # found the right eye
        left = [int(2 * cx - ex1), ey0, int(2 * cx - ex0), ey1]
    right = [int(2 * cx - left[2]), left[1], int(2 * cx - left[0]), left[3]]
    eyes = [min(left[0], right[0]), left[1], max(left[2], right[2]), left[3]]

    # The irises glow saturated blue: score blue dominance, not brightness
    # (the skin highlights are bright too, but white).
    f0 = faces[0]
    blue = np.clip(f0[..., 2] - f0[..., 0], 0, 255) * (f0[..., 3] / 255.0)
    lum = np.array(Image.fromarray(blue.astype(np.uint8))
                   .filter(ImageFilter.GaussianBlur(6))).astype(np.float32)
    centres = []
    for bx0, by0, bx1, by1 in (left, right):
        sub = lum[max(0, by0):by1, max(0, bx0):bx1]
        y, x = np.unravel_index(int(sub.argmax()), sub.shape)
        centres.append([int(x + max(0, bx0)), int(y + max(0, by0))])

    OUT.mkdir(parents=True, exist_ok=True)
    for name, f in zip(("face", "face_talk", "face_blink"), faces):
        Image.fromarray(np.clip(f, 0, 255).astype(np.uint8), "RGBA").save(OUT / f"{name}.png", optimize=True)
    # Soft-edged patches: only the mouth of the talking face and the eyes of
    # the blink face, feathered so blending them over the neutral face leaves
    # no visible seam (the AI variants differ slightly everywhere else).
    for name, f, box in (("face_talk_patch", faces[1], mouth), ("face_blink_patch", faces[2], eyes)):
        m = np.zeros(f.shape[:2], np.uint8)
        bx0, by0, bx1, by1 = box
        m[max(0, by0):by1, max(0, bx0):bx1] = 255
        feather = np.array(Image.fromarray(m).filter(ImageFilter.GaussianBlur(9))).astype(np.float32) / 255
        patch = f.copy()
        patch[..., 3] = patch[..., 3] * feather
        Image.fromarray(np.clip(patch, 0, 255).astype(np.uint8), "RGBA").save(OUT / f"{name}.png", optimize=True)

    meta = {"size": [int(x1 - x0), int(y1 - y0)], "mouth": mouth, "eyes": eyes, "irises": centres}
    (OUT / "meta.json").write_text(json.dumps(meta, indent=2))
    print("wrote", OUT, meta)


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "triptych.png")
