"""Single-stroke vector font (vendored Hershey Roman Simplex) used for rendering text
in several families and as the pen path in pen_trajectory_hidden_writing."""
from __future__ import annotations

import cv2
import numpy as np

from ._hershey_data import BASE_LINE, CAP_LINE, GLYPHS

CAP_H = BASE_LINE - CAP_LINE  # 21 font units


def glyph(ch: str):
    return GLYPHS[ch]


def layout(text: str, cap_px: float, tracking: float = 0.0):
    """Return (strokes, width). strokes: list of (char_index, Nx2 float array) in pixel units;
    x starts at 0, baseline at y=0, cap line at y=-cap_px. `tracking` = extra advance in cap heights."""
    s = cap_px / CAP_H
    x = 0.0
    out = []
    for i, ch in enumerate(text):
        left, right, strokes = GLYPHS[ch]
        for st in strokes:
            a = np.array(st, dtype=np.float64)
            a[:, 0] = (a[:, 0] - left) * s + x
            a[:, 1] = (a[:, 1] - BASE_LINE) * s
            out.append((i, a))
        x += (right - left) * s + tracking * cap_px
    return out, x


def text_width(text: str, cap_px: float, tracking: float = 0.0) -> float:
    return layout(text, cap_px, tracking)[1]


def draw_text(img: np.ndarray, text: str, org, cap_px: float, color, thickness: int = 2, tracking: float = 0.0,
              angle_deg: float = 0.0) -> None:
    """Draw anti-aliased text; org = (x, y) of the baseline start. Optional rotation about org."""
    strokes, _ = layout(text, cap_px, tracking)
    ca, sa = np.cos(np.deg2rad(angle_deg)), np.sin(np.deg2rad(angle_deg))
    R = np.array([[ca, -sa], [sa, ca]])
    for _, a in strokes:
        p = a @ R.T + np.array(org, dtype=np.float64)
        pts = np.round(p * 16).astype(np.int32).reshape(-1, 1, 2)
        cv2.polylines(img, [pts], False, color, thickness, cv2.LINE_AA, shift=4)


def draw_text_centered(img, text, center, cap_px, color, thickness=2, tracking=0.0):
    w = text_width(text, cap_px, tracking)
    draw_text(img, text, (center[0] - w / 2, center[1] + cap_px / 2), cap_px, color, thickness, tracking)
