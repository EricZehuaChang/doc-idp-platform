"""Generate blind PO predictions. Scoring is a separate process run by the dataset owner."""

from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from itertools import groupby
from pathlib import Path
from typing import Iterator

from app.verification.ledger import Ledger, read_bundle
from app.verification.s4 import PriorOrders, reconcile

SPLITS = ("dev", "calibration", "test")


def _indexed(path: Path, selected: set[str] | None = None) -> dict[str, dict]:
    rows = {}
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            item = json.loads(line, parse_float=Decimal)
            key = item["case_id"]
            if selected is not None and key not in selected:
                continue
            if key in rows:
                raise ValueError(f"{path.name}: duplicate submission ID")
            rows[key] = item
    return rows


def predictions(inputs: Path, split: str, *, with_risk: bool = False) -> Iterator[dict]:
    files = read_bundle(inputs)
    ledger = Ledger.parse(files)
    if with_risk:
        from app.verification.risk import RiskPolicy, simulate

        risk_policy = RiskPolicy.model_validate_json(files["policy.json"])
    tasks = _indexed(inputs / "tasks.jsonl")
    times = {}
    for key, task in tasks.items():
        if task["split"] not in SPLITS:
            raise ValueError("unrecognized split")
        if split == "all" or task["split"] == split:
            ts = datetime.fromisoformat(task["received_at"])
            if ts.tzinfo is None:
                raise ValueError("submission timestamps must specify timezone")
            times[key] = ts
    candidates = _indexed(inputs / "replay.jsonl", set(times))
    if not times or times.keys() != candidates.keys():
        raise ValueError("empty partition or missing candidates")
    priors: dict[str, PriorOrders] = defaultdict(PriorOrders)
    # Ties have no reliable ordering. Publish to the prior-order index only
    # after every submission at this instant has been evaluated.
    for _, group in groupby(sorted(times, key=times.get), key=times.get):
        pending = []
        for key in group:
            task = tasks[key]
            replay = candidates[key]
            docs = replay["documents"]
            if (
                "PO" not in docs
                or docs.keys() != task["documents"].keys()
                or docs.keys() - {"PO", "INV", "DN"}
            ):
                raise ValueError("candidate documents must match task manifest")
            fields = {kind: doc["fields"] for kind, doc in docs.items()}
            prior = priors[task["split"]]
            result = reconcile(
                fields["PO"],
                ledger,
                invoice=fields.get("INV"),
                delivery=fields.get("DN"),
                prior=prior,
            )
            pending.append((prior, fields["PO"].get("order_id", ""), key))
            record = dict(
                case_id=key,
                split=task["split"],
                snapshot=ledger.digest,
                policy=ledger.policy.version,
                **result.export(),
            )
            for row, match in zip(record["s4"], result.rows, strict=True):
                row.update(
                    trade_ids=match.trades,
                    contract_source=match.contract_source,
                    scope_source=match.scope_source,
                )
            if with_risk:
                record.update(
                    simulate(
                        docs["PO"],
                        task["documents"]["PO"]["layout"],
                        replay["signals"],
                        result,
                        risk_policy,
                    )
                )
            yield record
        for prior, raw, key in pending:
            prior.add(raw, key)


def _rounded(value: Decimal) -> float:
    if not isinstance(value, Decimal):
        raise TypeError(type(value).__name__)
    return float(round(value, 6))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, help="path to data/inputs")
    parser.add_argument("--split", choices=(*SPLITS, "all"), default="dev")
    parser.add_argument(
        "--with-risk", action="store_true", help="also simulate V1 risk (offline only)"
    )
    parser.add_argument("--output", type=Path, required=True, help="new predictions JSONL file")
    args = parser.parse_args()
    lines = [
        json.dumps(r, default=_rounded, ensure_ascii=False, allow_nan=False)
        for r in predictions(args.inputs, args.split, with_risk=args.with_risk)
    ]
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")
    print(f"{args.split}: {len(lines)} predictions")


if __name__ == "__main__":
    main()
