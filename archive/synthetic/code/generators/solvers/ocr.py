"""Tiny template OCR for the vendored stroke font. Used by reference solvers only.
It knows the font family (single-stroke Roman Simplex) but nothing about any instance."""
from __future__ import annotations

from functools import lru_cache

import cv2
import numpy as np

from ..strokefont import draw_text, text_width

NH = 40  # normalised cap height


@lru_cache(maxsize=None)
def _templates(charset: str, thick_ratio: float):
    out = {}
    th = max(1, int(round(thick_ratio * NH)))
    for ch in charset:
        w = int(np.ceil(text_width(ch, NH))) + 2 * th + 4
        img = np.zeros((NH + 2 * th + 24, w), np.uint8)
        draw_text(img, ch, (th + 2, th + NH), NH, 255, th)
        cols = np.where(img.max(0) > 60)[0]
        if len(cols) == 0:
            continue
        out[ch] = img[:, cols[0]:cols[-1] + 1].astype(np.float32) / 255.0
    return out, th


def _match(a: np.ndarray, b: np.ndarray) -> float:
    """Similarity of two same-height crops (ink float) centred on a common canvas:
    symmetric chamfer distance (robust to 1-2 px misalignment of thin strokes), min over small shifts."""
    w = max(a.shape[1], b.shape[1]) + 12
    def pad(x):
        c = np.zeros((x.shape[0] + 8, w), np.uint8)
        o = (w - x.shape[1]) // 2
        c[4:4 + x.shape[0], o:o + x.shape[1]] = (x > 0.35)
        return c
    pa, pb = pad(a), pad(b)
    if pa.sum() == 0 or pb.sum() == 0:
        return 0.0
    da = cv2.distanceTransform(1 - pa, cv2.DIST_L2, 3)
    db = cv2.distanceTransform(1 - pb, cv2.DIST_L2, 3)
    ya, xa = np.nonzero(pa)
    yb, xb = np.nonzero(pb)
    best = 1e9
    H, W = pa.shape
    for dx in (-2, 0, 2):
        for dy in (-2, 0, 2):
            # shift b by (dx, dy)
            y1 = np.clip(ya - dy, 0, H - 1); x1 = np.clip(xa - dx, 0, W - 1)
            y2 = np.clip(yb + dy, 0, H - 1); x2 = np.clip(xb + dx, 0, W - 1)
            d = 0.5 * (db[y1, x1].mean() + da[y2, x2].mean())
            best = min(best, d)
    return 1.0 / (1.0 + best / 2.0)


def classify_crop(crop: np.ndarray, charset: str, thick_ratio: float = 0.08):
    """crop: ink float image whose rows span [cap line - m, baseline + m] with the same margins as templates
    after normalisation done by caller (height == template height)."""
    tpl, _ = _templates(charset, round(thick_ratio, 3))
    best, bs = "?", -1.0
    for ch, t in tpl.items():
        s = _match(crop, t)
        if s > bs:
            best, bs = ch, s
    return best, bs


def ocr_line(ink: np.ndarray, charset: str, thick_ratio: float = 0.08, cap_top: float | None = None,
             baseline: float | None = None, space_gap: float = 0.9, col_thr: float = 0.25,
             min_run: float = 0.0, return_scores: bool = False, merge_gap: float = 0.0):
    """ink: 2-D float array (1 = ink) containing ONE text line. cap_top/baseline: stroke-centre rows of the cap line
    and baseline; estimated from the ink extent when omitted (valid for all-caps/digit lines)."""
    ink = np.asarray(ink, np.float32)
    rows = np.where(ink.max(1) > col_thr)[0]
    if len(rows) == 0:
        return ("", []) if return_scores else ""
    tpl, th = _templates(charset, round(thick_ratio, 3))
    if cap_top is None or baseline is None:
        # robust extents: top = highest ink; bottom = median bottom of the tall column runs
        # (a few glyphs such as Q dip slightly below the baseline)
        colp = ink.max(0) > col_thr
        bottoms, x = [], 0
        while x < len(colp):
            if colp[x]:
                x0 = x
                while x < len(colp) and colp[x]:
                    x += 1
                rr = np.where(ink[:, x0:x].max(1) > col_thr)[0]
                if rr[-1] - rr[0] > 0.6 * (rows[-1] - rows[0]):
                    bottoms.append(rr[-1])
            else:
                x += 1
        bot = float(np.median(bottoms)) if bottoms else float(rows[-1])
        H0 = bot - rows[0] + 1
        tpx = thick_ratio * H0 / (1 + thick_ratio)
        cap_top = rows[0] + tpx / 2
        baseline = bot - tpx / 2
    H = baseline - cap_top
    s = NH / H
    # normalise so that the cap line sits at row th+0 ... same geometry as the templates
    M = np.array([[s, 0, 0], [0, s, th - cap_top * s]], np.float32)
    out_h = NH + 2 * th + 24
    norm = cv2.warpAffine(ink, M, (int(np.ceil(ink.shape[1] * s)) + 2, out_h), flags=cv2.INTER_AREA if s < 1 else cv2.INTER_LINEAR)
    prof = norm.max(0) > col_thr
    runs = []
    x = 0
    W = len(prof)
    while x < W:
        if prof[x]:
            x0 = x
            while x < W and prof[x]:
                x += 1
            runs.append([x0, x])
        else:
            x += 1
    if merge_gap > 0 and runs:  # join column runs separated by less than merge_gap cap heights (broken glyphs)
        merged = [runs[0]]
        for r in runs[1:]:
            if r[0] - merged[-1][1] < merge_gap * NH:
                merged[-1][1] = r[1]
            else:
                merged.append(r)
        runs = merged
    runs = [r for r in runs if r[1] - r[0] >= max(1, min_run * NH)]
    text, scores = "", []
    prev_end = None
    for x0, x1 in runs:
        if prev_end is not None and (x0 - prev_end) > space_gap * NH:
            text += " "
        ch, sc = classify_crop(norm[:, x0:x1], charset, thick_ratio)
        text += ch
        scores.append(sc)
        prev_end = x1
    return (text, scores) if return_scores else text
