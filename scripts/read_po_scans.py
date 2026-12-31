"""Prepare isolated raster experiments. Never open replay, answer or label files here."""

from pathlib import Path
import argparse
import json
from io import BytesIO

import pypdfium2 as pdfium
from PIL import Image, ImageFilter, ImageEnhance

from app.verification.scan import SIZE, digest, scan_page

CONDITIONS = ("clean", "soft", "faint")


def render(raw: bytes, condition: str) -> bytes:
    if condition not in CONDITIONS:
        raise ValueError("invalid condition")
    with pdfium.PdfDocument(raw) as doc:
        if len(doc) != 1 or tuple(round(n) for n in doc[0].get_size()) != (595, 842):
            raise ValueError("unexpected page geometry")
        image = doc[0].render(scale=2).to_pil().convert("L")
    if condition != "clean":
        width, height = (520, 736) if condition == "soft" else (334, 473)
        image = image.resize((width, height), Image.Resampling.LANCZOS).resize(
            SIZE, Image.Resampling.BILINEAR
        )
        image = image.filter(ImageFilter.GaussianBlur(0.55 if condition == "soft" else 0.9))
        image = ImageEnhance.Contrast(image).enhance(0.82 if condition == "soft" else 0.5)
    out = BytesIO()
    image.save(out, "PNG", compress_level=2)
    return out.getvalue()


def read(inputs: Path, destination: Path, split: str, limit: int | None = None):
    import re

    tasks = [
        j
        for j in map(
            json.loads, (inputs / "tasks.jsonl").read_text(encoding="utf-8-sig").splitlines()
        )
        if j["split"] == split
    ]
    with destination.open("x") as f:
        for task in tasks[:limit]:
            key = task["case_id"]
            if not re.fullmatch("T[0-9]{4}", key):
                raise ValueError("bad sample")
            raw = (inputs / "pdf" / (key + "-PO.pdf")).read_bytes()
            po = task["documents"]["PO"]
            if digest(raw) != po["sha256"]:
                raise ValueError("input mismatch")
            for cond in CONDITIONS:
                png = render(raw, cond)
                scan = scan_page(png, po["layout"])
                record = dict(case=key, split=split, condition=cond, pdf_sha256=digest(raw), **scan)
                print(json.dumps(record, ensure_ascii=False, allow_nan=False), file=f, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("inputs", type=Path)
    p.add_argument("destination", type=Path)
    p.add_argument("split", choices=["dev", "calibration", "test"])
    p.add_argument("--limit", type=int)
    a = p.parse_args()
    read(a.inputs, a.destination, a.split, a.limit)
