"""Explicitly pinned, single-PNG Studio test path. Never used by normal transactions."""

from __future__ import annotations

import json
from pathlib import Path

from app.extraction.pipeline import _build_cells, _record_failures
from app.parsers.base import Block, Page, UDR
from app.storage import get_storage
from app.tasks.s4_observation import _COLUMNS, _HEADERS, _key, observe
from app.verification.ledger import MAX_SNAPSHOT
from app.verification.register import Register
from app.verification.scan import SIZE, digest, scan_page
from app.verification.scan_risk import ScanPolicy

HEADERS = {**_HEADERS, "Total": "total", "Ship to Party": "warehouse"}
COLUMNS = {**_COLUMNS, "Line": "line", "Amount": "amount"}


def validate_template(pkg):
    from app.skillengine.studio import package_from_yaml

    template = package_from_yaml(
        (Path(__file__).resolve().parents[2] / "configs/purchase_order_s4.yaml").read_text()
    )
    if (
        pkg.skill_code != template.skill_code
        or pkg.fields != template.fields
        or pkg.validators != template.validators
        or pkg.parser
        or pkg.review_policy.mode not in {"auto", "always"}
    ):
        raise ValueError("仅限原采购订单试点模板，需保留复核。")


def read_scan(tenant, snapshot, meta, path):
    storage = get_storage()
    key = _key(tenant, snapshot)
    if storage.size(key) > MAX_SNAPSHOT:
        raise ValueError("invalid pilot snapshot")
    blob = storage.read_bytes(key)
    if digest(blob) != snapshot:
        raise ValueError("snapshot changed")
    config = json.loads(json.loads(blob)["policy.json"])
    policy = ScanPolicy.model_validate(config)
    sid = meta["s4_sample"]
    item = Register.validate_python(config["studio_register"]).get(sid)
    if Path(path).stat().st_size > 8_000_000:
        raise ValueError("pilot scan exceeds limit")
    raw = Path(path).read_bytes()
    if not item or item.sha256 != meta["s4_input_sha256"] or digest(raw) != item.sha256:
        raise ValueError("scan is not registered")
    scan = scan_page(raw, policy.layouts[sid])
    if scan["engine"]["sha256"] != policy.studio_scan.engine_sha256:
        raise ValueError("unexpected OCR model")
    blocks = [
        Block(text=c["value"], bbox=c["bbox"], confidence=c["O"] if c["O"] is not None else 0)
        for c in scan["cells"].values()
    ]
    page = Page(page_no=1, width=SIZE[0], height=SIZE[1], blocks=blocks)
    return UDR(pages=[page], parser="studio-po-rapidocr"), scan


def process_scan(tenant, snapshot, file, udr, pkg):
    validate_template(pkg)
    meta = file.document_meta
    scan = meta["s5_reading"]
    if udr.parser != "studio-po-rapidocr" or scan["input_sha256"] != meta["s4_input_sha256"]:
        raise ValueError("unbound OCR reading")
    cells = scan["cells"]
    raw = {name: cells[path]["value"].strip() for name, path in HEADERS.items()}
    raw["Line Items"] = [
        {name: cells[f"lines[{i}].{key}"]["value"].strip() for name, key in COLUMNS.items()}
        for i in range(2)
        if f"lines[{i}].sku" in cells
    ]
    failures = _record_failures(raw, pkg)
    result, lowest = _build_cells(raw, pkg, udr, failures, None, False)
    original = (
        bool(failures)
        or pkg.review_policy.mode == "always"
        or lowest < pkg.review_policy.confidence_threshold
    )

    def retry(targets):
        data = get_storage().read_bytes(file.storage_path)
        if digest(data) != scan["input_sha256"]:
            raise ValueError("changed input")
        return scan_page(data, scan["layout"], targets)

    obs = observe(
        tenant,
        snapshot,
        result,
        file.result_revision,
        udr,
        meta["s4_sample"],
        scan["input_sha256"],
        scan=scan,
        retry=retry,
    )
    obs["mode"] = "scan_pilot"
    risk = obs.setdefault(
        "s5",
        dict(missing=["S5_UNAVAILABLE"], attempts=[], flags=[], locations=[], final_route="manual"),
    )
    risk["original_review"] = original
    if original:
        risk["final_route"] = "manual"
    pending = risk["final_route"] != "auto"
    usage = {"review_reasons": ["S5_SCAN_REVIEW"] if pending else []}
    return result, usage, pending, obs


def review_targets(file, legacy: list[str]) -> list[str]:
    """Add S5 field reasons without changing the legacy 0-3 location scores."""
    obs = (file.document_meta or {}).get("s4") or {}
    if obs.get("mode") != "scan_pilot":
        return legacy
    if file.status != "pending_verification" or obs.get("result_revision") != file.result_revision:
        return []
    risk = obs["s5"]
    attempts = risk.get("attempts") or [{}]
    step = attempts[-1]
    paths = set(step.get("weak", [])) | set(step.get("failed", [])) | set(step.get("skipped", []))
    paths.update(k for k, f in step.get("features", {}).items() if f.get("C") is None)
    paths.update(row["path"] for row in obs.get("issues", []))
    if "ANCHOR_OUTLIER" in risk["flags"]:
        paths.add("total")
    selected = [k for k, path in HEADERS.items() if path in paths]
    if any(path.startswith("lines[") for path in paths):
        selected.append("Line Items")
    return list(dict.fromkeys([*legacy, *selected])) or list(file.result or {})
