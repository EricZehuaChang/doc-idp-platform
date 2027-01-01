"""Run without a database, training data, or any ground truth."""

import argparse
import json
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path

from app.verification.scan_validation import validate_page, decode, read_regions
from app.verification.scan import digest


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument("pages", nargs="+", type=Path)
    parser.add_argument(
        "--regions",
        type=Path,
        help="Read only the supplied rectangles instead of running full pages",
    )
    args = parser.parse_args()
    import rapidocr_onnxruntime as rapid

    engine = rapid.RapidOCR(intra_op_num_threads=2, inter_op_num_threads=1)
    models = Path(rapid.__file__).parent / "models"
    data = dict(
        start=datetime.now(timezone.utc).isoformat(),
        versions={
            name: version(name)
            for name in ("rapidocr_onnxruntime", "onnxruntime", "numpy", "Pillow", "opencv-python")
        },
        models={p.name: digest(p.read_bytes()) for p in sorted(models.glob("*.onnx"))},
        pages={},
    )
    if args.regions:
        config = args.regions.read_bytes()
        regions = json.loads(config)
        if set(regions) != {p.name for p in args.pages}:
            raise ValueError("region plan does not match input")
        data["regions_sha256"] = digest(config)
    for path in args.pages:
        if path.name in data["pages"]:
            raise ValueError("duplicate basename")
        raw = path.read_bytes()
        if args.regions:
            page = decode(raw)
            data["pages"][path.name] = dict(
                sha256=digest(raw),
                size=page.size,
                regions=read_regions(engine, page, regions[path.name]),
            )
        else:
            data["pages"][path.name] = validate_page(engine, raw)
    data["end"] = datetime.now(timezone.utc).isoformat()
    with args.output.open("x", encoding="utf8") as f:
        json.dump(data, f, ensure_ascii=False, allow_nan=False, indent=2)


if __name__ == "__main__":
    main()
