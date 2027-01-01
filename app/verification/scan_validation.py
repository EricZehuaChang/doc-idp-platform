"""Two independent OCR passes on an unregistered raster. No business auto-accept."""

from __future__ import annotations

import math
import unicodedata
from io import BytesIO

import numpy as np
from PIL import Image, ImageOps

from app.verification.scan import digest, quality


def normalize(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def recognition(output):
    text, mean, detail = output
    scores = [float(x) for x in detail[-1]] if text else []
    if len(scores) != len(text) or any(not 0 <= x <= 1 for x in scores):
        raise ValueError("missing or invalid character scores")
    if scores and not math.isclose(sum(scores) / len(scores), float(mean), abs_tol=1e-5):
        raise ValueError("recognition score mismatch")
    return dict(
        text=text,
        scores=scores,
        O=float(mean) if scores else None,
        minimum=min(scores, default=None),
    )


def _iou(a, b):
    x, y, u, v = a
    left, t, r, d = b
    area = max(0, min(u, r) - max(left, x)) * max(0, min(v, d) - max(t, y))
    return area / ((u - x) * (v - y) + (r - left) * (d - t) - area) if area else 0


def compare(first, repeat, first_size, repeat_size):
    def unit(rows, size):
        w, h = size
        return [[x / n for x, n in zip(row["bbox"], (w, h, w, h), strict=True)] for row in rows]

    a, b = unit(first, first_size), unit(repeat, repeat_size)
    candidates = []
    for i, box in enumerate(a):
        for j, other in enumerate(b):
            score = _iou(box, other)
            if score >= 0.5:
                candidates.append((-score, i, j))
    used = set()
    matches = {}
    for neg, i, j in sorted(candidates):
        if i not in matches and j not in used:
            matches[i] = (j, -neg)
            used.add(j)
    result = []
    for i, item in enumerate(first):
        j, score = matches.get(i, (None, None))
        flags = []
        if j is None:
            flags.append("no_repeat")
        elif normalize(item["text"]) != normalize(repeat[j]["text"]):
            flags.append("changed")
        for name, limit in (("Q", 0.5), ("O", 0.9), ("minimum", 0.7)):
            if item[name] is None or item[name] < limit:
                flags.append(name)
        result.append(dict(first=i, repeat=j, iou=score, flags=flags))
    for j in range(len(repeat)):
        if j not in used:
            result.append(dict(first=None, repeat=j, iou=None, flags=["repeat_only"]))
    return result


def decode(raw):
    with Image.open(BytesIO(raw), formats=["PNG", "JPEG", "TIFF"]) as im:
        if (
            im.width * im.height > 20000000
            or (im.format != "MPO" and getattr(im, "n_frames", 1) != 1)
            or min(im.size) < 16
        ):
            raise ValueError("expected one bounded page")
        return ImageOps.exif_transpose(im).convert("RGB")


def read_lines(engine, page, threshold):
    # RapidOCR accepts numpy arrays in BGR order.
    pixels = np.array(page)[:, :, ::-1].copy()
    boxes, _ = engine(pixels, use_cls=False, use_rec=False, box_thresh=threshold, unclip_ratio=1.6)
    if boxes is None or not len(boxes):
        return []
    points = np.array(boxes, dtype=np.float32)
    crops = engine.get_crop_img_list(pixels, points.copy())
    outputs, _ = engine.text_rec(crops, return_word_box=True)
    rows = []
    for box, output in zip(points, outputs, strict=True):
        left, top = np.floor(box.min(axis=0)).astype(int)
        right, bottom = np.ceil(box.max(axis=0)).astype(int)
        rect = [
            max(0, int(left)),
            max(0, int(top)),
            min(page.width, int(right)),
            min(page.height, int(bottom)),
        ]
        crop = page.crop(rect)
        measure = quality(crop) if min(crop.size) > 1 else {"Q": None}
        rows.append(dict(bbox=rect, polygon=box.tolist(), **measure, **recognition(output)))
    return rows


def validate_page(engine, raw):
    first = decode(raw)
    repeat = ImageOps.autocontrast(first.convert("L"), cutoff=1).convert("RGB")
    repeat = repeat.resize(tuple(round(0.8 * n) for n in first.size), Image.Resampling.LANCZOS)
    a = read_lines(engine, first, 0.5)
    b = read_lines(engine, repeat, 0.35)
    return dict(
        sha256=digest(raw),
        size=first.size,
        repeat_size=repeat.size,
        first=a,
        repeat=b,
        pairs=compare(a, b, first.size, repeat.size),
        V=None,
        M=None,
        C=None,
        P=None,
        R=None,
        decision="manual_required",
    )


def read_regions(engine, page, plan):
    """Optional diagnostic: re-read fixed rectangles, never look up target text."""
    w, h = plan["scale"]
    rows = {}
    crops = []
    if not plan["boxes"] or min(w, h) <= 0:
        raise ValueError("empty region plan")
    for key, box in plan["boxes"].items():
        left, top, right, bottom = box
        if not (0 <= left < right <= w and 0 <= top < bottom <= h):
            raise ValueError("region outside page")
        rect = [round(x * n / m) for x, n, m in zip(box, page.size * 2, (w, h, w, h), strict=True)]
        crop = page.crop(rect)
        if min(crop.size) < 2:
            raise ValueError("region too small")
        rows[key] = dict(bbox=rect, **quality(crop))
        crops.append(np.array(crop)[:, :, ::-1].copy())
    outputs, _ = engine.text_rec(crops, return_word_box=True)
    for row, output in zip(rows.values(), outputs, strict=True):
        row.update(recognition(output))
    return rows


def check_amounts(values: dict[str, str], equation: dict[str, int]) -> dict:
    """Check one explicit additive equation in cents. Never infer or replace an OCR value."""
    import re

    if set(equation.values()) != {-1, 1}:
        raise ValueError("an equation needs both sides")
    cents = {}
    for key in equation:
        value = values.get(key, "").strip()
        match = re.fullmatch(r"[¥￥]?([0-9]{1,16})\.([0-9]{2})", value)
        if match:
            cents[key] = int(match[1]) * 100 + int(match[2])
    missing = sorted(set(equation) - set(cents))
    diff = None if missing else sum(cents[k] * factor for k, factor in equation.items())
    return dict(
        outcome="unreadable" if missing else "mismatch" if diff else "balanced",
        missing=missing,
        difference_cents=diff,
    )
