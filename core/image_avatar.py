"""
Image avatar — the holographic face from assets/avatar/, brought to life.

The face is a picture, so all the motion is layered on top of it:
  • talking  — the open-mouth patch is blended in by the mouth openness that
               the viseme schedule (or the live audio level) provides
  • blinking — the closed-eye patch is blended in for ~170 ms every few seconds
  • eye glow — radial glows on the irises that pulse, and brighten with speech
The head itself stays perfectly still (no breathing / bob / glance shift).

Same step()/paint()/glance() shape as core.avatar.HoloAvatar so the HUD can
swap between them. Assets are produced by tools/make_holo_avatar.py.
"""
from __future__ import annotations

import json
import math
import random
from pathlib import Path

from PyQt6.QtCore import QPointF, QRectF, Qt
from PyQt6.QtGui import QBrush, QColor, QPainter, QPixmap, QRadialGradient

ASSETS = Path(__file__).resolve().parent.parent / "assets" / "avatar"


def available() -> bool:
    return all((ASSETS / n).exists() for n in
               ("face.png", "face_talk_patch.png", "face_blink_patch.png", "meta.json"))


class ImageAvatar:
    def __init__(self, folder: Path = ASSETS):
        self.meta = json.loads((folder / "meta.json").read_text())
        self._src = {
            "face":  QPixmap(str(folder / "face.png")),
            "talk":  QPixmap(str(folder / "face_talk_patch.png")),
            "blink": QPixmap(str(folder / "face_blink_patch.png")),
        }
        if any(p.isNull() for p in self._src.values()):
            raise RuntimeError("avatar images could not be loaded")
        self.W, self.H = self.meta["size"]
        self._cache_h = -1
        self._scaled: dict[str, QPixmap] = {}

        self._t = 0.0
        self._mouth = 0.0
        self._blink = 0.0
        self._blink_t = -1.0
        self._next_blink = random.uniform(1.5, 4.0)
        self._glow = 0.0
        self._look = [0.0, 0.0]
        self._look_tgt = [0.0, 0.0]
        self._look_until = 0.0
        self._speaking = False
        self._muted = False

    # ── animation ───────────────────────────────────────────────────────────
    def step(self, dt: float, amp: float, speaking: bool = False, muted: bool = False,
             state: str = "", v_open: float | None = None, v_level: float | None = None,
             **_):
        dt = max(0.001, min(0.1, float(dt)))
        self._t += dt
        self._speaking, self._muted = speaking, muted

        # mouth: the viseme schedule when there is one, else loudness
        if muted:
            tgt = 0.0
        elif v_open is not None:
            tgt = max(0.0, min(1.0, float(v_open) * 1.15))
        elif speaking:
            tgt = max(0.0, min(1.0, amp * 2.2))
        else:
            tgt = 0.0
        k = 1.0 - math.exp(-dt / (0.035 if tgt > self._mouth else 0.06))
        self._mouth += (tgt - self._mouth) * k

        # blink: a quick close/open every 2.5–6 s (a double blink sometimes)
        if self._blink_t < 0:
            self._next_blink -= dt
            if self._next_blink <= 0:
                self._blink_t = 0.0
        if self._blink_t >= 0:
            self._blink_t += dt
            dur = 0.17
            ph = self._blink_t / dur
            self._blink = math.sin(math.pi * min(1.0, ph)) if ph < 1 else 0.0
            if ph >= 1:
                self._blink_t = -1.0
                self._next_blink = (0.18 if random.random() < 0.18 else random.uniform(2.5, 6.0))

        # eye glow follows speech, with a slow idle pulse
        g_tgt = 0.35 + 0.15 * math.sin(self._t * 1.7) + (0.55 * min(1.0, amp * 2) if speaking else 0.0)
        if state in ("THINKING", "PROCESSING"):
            g_tgt += 0.2 + 0.2 * math.sin(self._t * 6.0)
        self._glow += (g_tgt - self._glow) * min(1.0, dt * 8)

        if self._t > self._look_until:
            self._look_tgt = [0.0, 0.0]
        for i in (0, 1):
            self._look[i] += (self._look_tgt[i] - self._look[i]) * min(1.0, dt * 4)

    def glance(self, dx: float, dy: float, hold: float = 1.1) -> None:
        self._look_tgt = [max(-1.0, min(1.0, dx)), max(-1.0, min(1.0, dy))]
        self._look_until = self._t + hold

    # ── drawing ─────────────────────────────────────────────────────────────
    def _ensure_scaled(self, h: int) -> None:
        h = max(40, int(h) // 4 * 4)          # quantised: rescale rarely
        if h == self._cache_h:
            return
        w = int(round(self.W * h / self.H))
        self._scaled = {k: v.scaled(w, h, Qt.AspectRatioMode.IgnoreAspectRatio,
                                    Qt.TransformationMode.SmoothTransformation)
                        for k, v in self._src.items()}
        self._cache_h = h

    def paint(self, p: QPainter, cx: float, cy: float, height: float, accent: QColor) -> None:
        # The head itself never moves — only the lips, the eyelids and the eye
        # glow animate. Position is rounded to whole pixels so it cannot shimmer.
        self._ensure_scaled(height)
        face = self._scaled["face"]
        w, hh = face.width(), face.height()
        x = round(cx - w / 2)
        y = round(cy - hh / 2)
        s = hh / self.H                               # source → screen scale

        p.save()
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.setOpacity(0.55 if self._muted else 1.0)
        p.drawPixmap(QPointF(x, y), face)
        if self._mouth > 0.02:
            p.setOpacity((0.55 if self._muted else 1.0) * min(1.0, self._mouth))
            p.drawPixmap(QPointF(x, y), self._scaled["talk"])
        if self._blink > 0.02:
            p.setOpacity((0.55 if self._muted else 1.0) * min(1.0, self._blink))
            p.drawPixmap(QPointF(x, y), self._scaled["blink"])
        p.setOpacity(1.0)

        # eye glow (fades out while the eyes are closed)
        glow = max(0.0, self._glow) * (1.0 - self._blink) * (0.4 if self._muted else 1.0)
        if glow > 0.02:
            p.setPen(Qt.PenStyle.NoPen)
            rad = 26 * s * (1.0 + 0.25 * glow)
            for ix, iy in self.meta.get("irises", []):
                ex, ey = x + ix * s, y + iy * s
                g = QRadialGradient(ex, ey, rad)
                c = QColor(accent)
                c.setAlpha(int(150 * min(1.0, glow)))
                g.setColorAt(0.0, QColor(255, 255, 255, int(170 * min(1.0, glow))))
                g.setColorAt(0.25, c)
                c2 = QColor(accent)
                c2.setAlpha(0)
                g.setColorAt(1.0, c2)
                p.setBrush(QBrush(g))
                p.drawEllipse(QPointF(ex, ey), rad, rad)
        p.restore()
