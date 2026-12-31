"""Fit a nonnegative, unit-sum field regression, then choose regularization on calibration only."""

from __future__ import annotations

import argparse
import json
from decimal import Decimal
from itertools import combinations
from pathlib import Path

import numpy as np

from app.verification.ledger import Ledger, read_bundle
from app.verification.register import Register, reconcile_register
from app.verification.risk import RiskPolicy
from app.verification.scan import digest
from app.verification.scan_risk import NAMES, ScanModel, features
from scripts.probe_studio_po import build_register, sample_key
from scripts.read_po_scans import CONDITIONS


def fit(x, y, penalty, minimum=0.0):
    """Enumerate the 15 faces of the four-dimensional simplex; solve equality-constrained LS."""
    if x.shape != (len(y), 4) or not np.isfinite(x).all() or set(y) != {0, 1} or penalty < 0:
        raise ValueError("invalid training observations")
    if not 0 <= minimum < 0.25:
        raise ValueError("invalid weight floor")
    # Solve w = floor + (1 - 4*floor)*z with z on the unit simplex.
    offset = np.full(4, minimum)
    span = 1 - 4 * minimum
    gram = x.T @ x / len(y) + penalty * np.eye(4)
    target = x.T @ y / len(y)
    target = (target - gram @ offset) / span
    candidates = []
    for n in range(1, 5):
        for ix in combinations(range(4), n):
            block = np.ones((n + 1, n + 1))
            block[-1, -1] = 0
            block[:n, :n] = gram[np.ix_(ix, ix)]
            sol = np.linalg.lstsq(block, np.r_[target[list(ix)], 1.0], rcond=None)[0][:-1]
            if min(sol) < -1e-10:
                continue
            w = np.zeros(4)
            w[list(ix)] = np.maximum(sol, 0)
            w /= w.sum()
            candidates.append(w)
    return offset + span * min(candidates, key=lambda w: float(w @ gram @ w - 2 * target @ w))


def read_jsonl(path):
    with path.open(encoding="utf-8-sig") as f:
        for line in f:
            yield json.loads(line)


def split_cases(inputs):
    tasks = list(read_jsonl(inputs / "tasks.jsonl"))
    if len({t["case_id"] for t in tasks}) != len(tasks):
        raise ValueError("duplicate case")
    groups = {k: [t for t in tasks if t["split"] == k] for k in ("dev", "calibration", "test")}
    if list(map(len, groups.values())) != [120, 40, 40] or len(tasks) != 200:
        raise ValueError("expected complete synthetic V1 partitions")
    by_time = [sorted(t["received_at"] for t in g) for g in groups.values()]
    if not by_time[0][-1] < by_time[1][0] or not by_time[1][-1] < by_time[2][0]:
        raise ValueError("overlap in arrival time")
    reg = build_register(inputs, [t["case_id"] for t in tasks])
    seen = {}
    for row in reg.values():
        for key in ("order_id", "sha256"):
            if seen.setdefault(row[key], row["partition"]) != row["partition"]:
                raise ValueError("order crossed a partition")
    return groups, reg


def equal(path, a, b):
    if path == "warehouse":
        return "".join(a.split()) == "".join(b.split())
    return a.strip() == b.strip()


def training_rows(path, group, inputs, register):
    tasks = {t["case_id"]: t for t in group}
    truth = {
        r["case_id"]: r["fields"]
        for r in read_jsonl(inputs.parent / "answers/documents.jsonl")
        if r["case_id"] in tasks and r["doc_type"] == "PO"
    }
    files = read_bundle(inputs)
    ledger = Ledger.parse(files)
    policy = RiskPolicy.model_validate_json(files["policy.json"])
    expected = {(k, c) for k in tasks for c in CONDITIONS}
    out = []
    for scan in read_jsonl(path):
        k = scan["case"]
        if (k, scan["condition"]) not in expected or scan["split"] != tasks[k]["split"]:
            raise ValueError("wrong or repeated scan")
        expected.remove((k, scan["condition"]))
        sid = sample_key(k)
        if register[sid].sha256 != scan["pdf_sha256"]:
            raise ValueError("unbound source")
        po = {name: cell["value"].strip() for name, cell in scan["cells"].items()}
        report, _ = reconcile_register(po, ledger, register, sid, scan["pdf_sha256"])
        fs, _, _ = features(scan, report, policy)
        for name, row in fs.items():
            label = int(equal(name, po[name], truth[k][name]))
            out.append(
                dict(
                    case=k,
                    condition=scan["condition"],
                    path=name,
                    label=label,
                    engine=scan["engine"]["sha256"],
                    **row,
                )
            )
    if expected:
        raise ValueError("missing scans")
    return out


def arrays(rows):
    complete = [r for r in rows if all(r[k] is not None for k in NAMES)]
    x = np.array([[r[k] for k in NAMES] for r in complete])
    y = np.array([r["label"] for r in complete])
    floor = np.array([r["minimum"] for r in complete])
    return x, y, floor


def loss(x, y, w):
    return float(np.mean((x @ w - y) ** 2))


def train(inputs, reads, dest):
    dest.mkdir(exist_ok=False)
    groups, reg = split_cases(inputs)
    register = Register.validate_python(reg)
    splits = {}
    for part in ("dev", "calibration"):
        rows = training_rows(reads / (part + ".jsonl"), groups[part], inputs, register)
        path = dest / (part + "-labels.jsonl")
        path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
        splits[part] = rows
    engines = {r["engine"] for rows in splits.values() for r in rows}
    if len(engines) != 1:
        raise ValueError("mixed engines")
    x, y, _ = arrays(splits["dev"])
    xc, yc, mc = arrays(splits["calibration"])
    grid = []
    for penalty in (0.0, 0.0001, 0.001, 0.01, 0.1):
        free = fit(x, y, penalty)
        w = fit(x, y, penalty, minimum=0.01)
        grid.append(
            dict(
                penalty=penalty,
                unconstrained_floor_zero=free.tolist(),
                calibration_floor_zero=loss(xc, yc, free),
                weights=w.tolist(),
                train_brier=loss(x, y, w),
                calibration_brier=loss(xc, yc, w),
            )
        )
    best = min(grid, key=lambda r: r["calibration_brier"])
    weights = np.rint(np.array(best["weights"]) * 10**9).astype(int)
    weights[weights.argmax()] += 10**9 - int(weights.sum())
    # Calibration-only screen: cost of a missed erroneous field is 10 rechecks.
    options = []
    for floor in (0.50, 0.65, 0.75, 0.85, 0.90, 0.95, 0.98):
        miss = int(((mc >= floor) & (yc == 0)).sum())
        extra = int(((mc < floor) & (yc == 1)).sum())
        options.append(dict(floor=floor, miss=miss, extra=extra, cost=10 * miss + extra))
    chosen = min(options, key=lambda e: e["cost"])["floor"]
    model = ScanModel(
        method="po-ocr-qovm-v1",
        engine_sha256=engines.pop(),
        training_sha256=digest((dest / "dev-labels.jsonl").read_bytes()),
        calibration_sha256=digest((dest / "calibration-labels.jsonl").read_bytes()),
        weights=[Decimal(int(v)) / 10**9 for v in weights],
        char_floor=chosen,
    )
    (dest / "model.json").write_text(model.model_dump_json(indent=2) + "\n")
    report = dict(
        minimum_weight=0.01,
        trials=grid,
        thresholds=options,
        selected=best,
        model_sha256=digest(model.model_dump_json().encode()),
        counts={
            p: dict(
                total=len(rows),
                complete=len(arrays(rows)[1]),
                wrong=int((arrays(rows)[1] == 0).sum()),
            )
            for p, rows in splits.items()
        },
    )
    (dest / "training.json").write_text(json.dumps(report, indent=2) + "\n")
    print(model.model_dump_json(), report["counts"])


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for n in ("inputs", "reads", "destination"):
        p.add_argument(n, type=Path)
    a = p.parse_args()
    train(a.inputs, a.reads, a.destination)
