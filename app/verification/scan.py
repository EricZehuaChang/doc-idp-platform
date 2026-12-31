"""Local recognition on registered V1 PO raster templates. No PDF text or answer access."""

from __future__ import annotations

import hashlib
import math
import threading
from functools import lru_cache
from importlib.metadata import version
from io import BytesIO
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps, ImageFilter

_LOCK = threading.Lock()
SIZE = (1190, 1684)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@lru_cache(maxsize=1)
def _engine():
    # Only used for explicitly bound local pilots, never the default parser.
    import rapidocr_onnxruntime as rapid

    model = Path(rapid.__file__).parent / "models/ch_PP-OCRv4_rec_infer.onnx"
    engine = rapid.RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    return engine.text_rec, {
        "name": "rapidocr_onnxruntime",
        "version": version("rapidocr_onnxruntime"),
        "model": model.name,
        "sha256": digest(model.read_bytes()),
    }


def quality(crop: Image.Image) -> dict:
    """Local ink contrast and edge acutance before recognition, in fixed pixel geometry."""
    pixels = np.asarray(crop.convert("L"), dtype=np.float64)
    bg = float(np.percentile(pixels, 85))
    ink = np.maximum(bg - pixels, 0)
    span = float(np.percentile(ink, 99))
    count = int((ink > 20).sum())
    if span < 20 or count < 16:
        return dict(Q=None, contrast=span, ink=count, edge=None)
    grad = np.hypot(*np.gradient(pixels))
    # Weighted edge strength avoids counting the white padding as detail.
    edge = float(np.square(grad).sum() / max(1, grad.sum())) / span
    q = math.sqrt(min(1, span / 190) * min(1, edge / 0.36))
    return dict(Q=round(q, 8), contrast=round(span, 6), ink=count, edge=round(edge, 8))


def _regions(image: Image.Image, layout: str):
    if layout not in {"A", "B"}:
        raise ValueError("unknown layout")

    def box(x, y, u, v):
        return [2 * x, 2 * y, 2 * u, 2 * v]

    def has_ink(region):
        return quality(image.crop(region))["Q"] is not None

    h, b, top, t = (141, 218, 368, 570) if layout == "A" else (253, 140, 362, 639)
    regions = {
        "order_id": box(42, h - 13, 183, h + 4),
        "contract_id": box(190, h - 13, 284, h + 4),
        "date": box(299, h - 13, 389, h + 4),
        "due": box(430, h - 13, 522, h + 4),
        "buyer_id": box(38, b - 13, 89, b + 4),
        "vendor_id": box(38, b + 34, 89, b + 51),
        "currency": box(408, b - 13, 452, b + 4),
        "tax": box(484, b - 13, 525, b + 4),
        "warehouse": box(408, b + 34, 552, b + 51),
    }
    for i in range(2):
        y = top + i * 43
        if i and not has_ink(box(70, y - 11, 137, y + 4)):
            break
        for name, x, u in (
            ("line", 42, 63),
            ("sku", 70, 136),
            ("unit", 282, 306),
            ("qty", 308, 355),
            ("price", 369, 449),
            ("amount", 460, 552),
        ):
            regions[f"lines[{i}].{name}"] = box(x, y - 11, u, y + 4)
    normal = box(427, t - 18, 551, t + 5)
    shifted = box(170, t - 18, 294, t + 5)
    regions["total"] = normal if has_ink(normal) else shifted
    return regions


def _trim(crop: Image.Image):
    # Remove variable side whitespace before handing the crop to the recognizer.
    a = np.asarray(crop, dtype=float)
    dark = np.percentile(a, 85) - a
    ys, xs = np.nonzero(dark > max(12.0, 0.25 * dark.max()))
    if len(xs):
        crop = crop.crop(
            (
                max(0, int(xs.min()) - 4),
                max(0, int(ys.min()) - 5),
                min(crop.width, int(xs.max()) + 5),
                min(crop.height, int(ys.max()) + 6),
            )
        )
    return np.ascontiguousarray(crop.convert("RGB"))


def scan_page(raw: bytes, layout: str, retry: tuple[str, ...] = ()) -> dict:
    if not raw.startswith(b"\x89PNG\r\n\x1a\n") or len(raw) > 8_000_000:
        raise ValueError("single template PNG required")
    with Image.open(BytesIO(raw), formats=["PNG"]) as src:
        if src.size != SIZE or src.n_frames != 1:
            raise ValueError("unexpected template dimensions")
        image = src.convert("L")
    locations = _regions(image, layout)
    cells = {}
    images = []
    for key, box in locations.items():
        if retry and key not in retry:
            continue
        crop = image.crop(box)
        measurements = quality(crop)
        if retry:
            crop = ImageOps.autocontrast(crop).filter(ImageFilter.UnsharpMask(1.5, 180, 2))
            measurements = quality(crop)
        arr = _trim(crop)
        cells[key] = dict(bbox=box, **measurements, pixels=digest(arr.tobytes()))
        images.append(arr)
    if not cells:
        raise ValueError("no registered fields")
    with _LOCK:
        reader, engine = _engine()
        results, _ = reader(images, return_word_box=True)
    for cell, (text, score, detail) in zip(cells.values(), results, strict=True):
        if not math.isfinite(score) or not 0 <= score <= 1:
            raise ValueError("invalid OCR confidence")
        scores = [float(c) for c in detail[-1]] if text else []
        if len(scores) != len(text) or not all(0 <= c <= 1 for c in scores):
            raise ValueError("invalid character alignment")
        if scores and not math.isclose(sum(scores) / len(scores), score, abs_tol=1e-6):
            raise ValueError("inconsistent OCR aggregation")
        cell.update(
            value=text,
            char_scores=scores,
            O=float(score) if scores else None,
            minimum=min(scores, default=None),
        )
    return dict(
        layout=layout,
        engine=engine,
        input_sha256=digest(raw),
        cells=cells,
        preprocessing="contrast-sharpen" if retry else "grayscale",
    )
