"""Field-level measurements and the frozen, four-input Studio pilot model."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.verification.ledger import Fraction
from app.verification.scan import digest
from app.verification.register import Digest
from app.verification.risk import RiskPolicy, _anchor, _attempt, _rules
from app.verification.s4 import Reconciliation, number
from app.verification.studio import _json_scores

NAMES = ("Q", "O", "V", "M")
_FORMAT = {
    "order_id": r"PO-\d{6}-\d{5}",
    "buyer_id": r"C\d{3}",
    "vendor_id": r"V\d{3}",
    "contract_id": r"CT-\d{4}",
    "currency": r"CNY",
    "tax": r"含税",
    "warehouse": r".+仓",
    "sku": r"MAT-\d{3}",
    "line": r"\d{2}",
    "unit": r"[\u4e00-\u9fff]{1,2}",
    "qty": r"\d+",
    "price": r"\d+\.\d{2}",
    "amount": r"\d+\.\d{2}",
    "total": r"\d+\.\d{2}",
}


class ScanModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    method: Literal["po-ocr-qovm-v1"]
    engine_sha256: Digest
    training_sha256: Digest
    calibration_sha256: Digest
    weights: tuple[Fraction, Fraction, Fraction, Fraction]
    char_floor: Fraction

    @model_validator(mode="after")
    def normalized(self):
        if sum(self.weights) != 1 or min(self.weights) < Decimal("0.01"):
            raise ValueError("weights must sum to one")
        return self


class ScanPolicy(RiskPolicy):
    studio_scan: ScanModel
    layouts: dict[str, Literal["A", "B"]] = Field(min_length=1, max_length=5000)


def valid_format(path: str, value: str) -> bool:
    name = path.rsplit(".", 1)[-1]
    if name in {"date", "due"}:
        try:
            return date.fromisoformat(value).isoformat() == value
        except ValueError:
            return False
    return re.fullmatch(_FORMAT[name], value) is not None


def features(scan: dict, report: Reconciliation, policy: RiskPolicy):
    cells = scan["cells"]
    values = {k: c["value"].strip() for k, c in cells.items()}
    failed, skipped = _rules(values)
    match = {r.path: r.M for r in report.rows}
    rows = {}
    for path, cell in cells.items():
        value = values[path]
        if not valid_format(path, value):
            failed.add(path)
        checks = None if path in skipped else int(path not in failed)
        m = match.get(path.partition(".")[0]) if path.startswith("lines[") else report.header_M
        critical = path.rsplit(".", 1)[-1] in policy.critical
        rows[path] = dict(
            Q=cell["Q"],
            O=cell["O"],
            V=checks,
            M=float(m) if m is not None else None,
            minimum=cell["minimum"],
            bbox=cell["bbox"],
            weight=policy.critical_weight if critical else policy.other_weight,
        )
    return rows, failed, skipped


def score(row: dict, model: ScanModel):
    inputs = [row[k] for k in NAMES]
    if any(v is None for v in inputs):
        return None
    return sum(Decimal(str(v)) * w for v, w in zip(inputs, model.weights, strict=True))


def assess_scan(scan: dict, report: Reconciliation, policy: ScanPolicy, retry) -> dict:
    model = policy.studio_scan
    if scan["engine"]["sha256"] != model.engine_sha256:
        raise ValueError("wrong recognizer version")
    cells = scan["cells"]
    box = cells["total"]["bbox"]
    anchor = _anchor([v / 2 for v in box], policy.anchor_total.get(scan["layout"]))
    flags = set(report.flags)
    missing = set(report.missing)
    if anchor == "outlier":
        flags.add("ANCHOR_OUTLIER")
    if anchor == "unknown":
        missing.add("ANCHOR_UNKNOWN")
    amount = number(cells["total"]["value"].strip())
    impact = (
        policy.impact_coefficients[int(amount >= policy.amount_tier)]
        if amount is not None
        else None
    )
    attempts = []
    revised = None
    for idx in (1, 2):
        fs, failed, skipped = features(scan, report, policy)
        if skipped:
            missing.add("RULE_INPUT_UNKNOWN")
        if failed:
            flags.add("FIELD_RULE")
        weak = []
        for path, row in fs.items():
            row["C"] = score(row, model)
            if row["C"] is None:
                missing.add("INCOMPLETE_FEATURES")
            if row["Q"] is not None and row["Q"] < 0.4:
                flags.add("POOR_IMAGE")
            if (
                row["Q"] is None
                or row["Q"] < 0.55
                or row["minimum"] is None
                or Decimal(str(row["minimum"])) < model.char_floor
            ):
                weak.append(path)
            if row["C"] is not None and row["C"] < policy.C_cutoffs[1] and path not in weak:
                weak.append(path)
        n = (
            len(report.findings)
            + len(failed)
            + int(anchor == "outlier")
            + int("POOR_IMAGE" in flags)
        )
        a = _attempt(fs, n, impact, policy, idx, bool(missing))
        if weak and a["route"] == "auto":
            a["route"] = "recheck" if idx == 1 else "manual"
        attempts.append(
            dict(**_json_scores(a), weak=weak, failed=sorted(failed), skipped=sorted(skipped))
        )
        if a["route"] != "recheck":
            break
        targets = weak or list(cells)
        revised = retry(tuple(targets))
        if (
            revised["input_sha256"] != scan["input_sha256"]
            or revised["engine"] != scan["engine"]
            or set(revised["cells"]) != set(targets)
            or any(revised["cells"][k]["pixels"] == cells[k]["pixels"] for k in targets)
        ):
            missing.add("NO_NEW_EVIDENCE")
            break
        if any(revised["cells"][k]["value"] != cells[k]["value"] for k in targets):
            flags.add("OCR_DISAGREEMENT")
            break
        scan = {**scan, "cells": {**cells, **revised["cells"]}}
    return dict(
        method=model.method,
        model_sha256=digest(model.model_dump_json().encode()),
        layout=scan["layout"],
        anchor=anchor,
        flags=sorted(flags),
        missing=sorted(missing),
        attempts=attempts,
        engine=scan["engine"],
        retry=revised,
        weights=[float(v) for v in model.weights],
        char_floor=float(model.char_floor),
        final_route="manual" if flags or missing else attempts[-1]["route"],
        locations=[dict(role="total", page=1, bbox=box)],
    )
