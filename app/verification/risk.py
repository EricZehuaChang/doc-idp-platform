"""Synthetic V1 only. Simulate the consumer of S4 scores, never change a task state."""

from __future__ import annotations

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.verification.ledger import Fraction
from app.verification.s4 import Reconciliation, line_items, number

Box = tuple[Decimal, Decimal, Decimal, Decimal]


class RiskPolicy(BaseModel):
    weights_QOVM: tuple[Fraction, Fraction, Fraction, Fraction]
    mu: Fraction
    nu: Decimal = Field(ge=0)
    risk_edges: tuple[Decimal, Decimal]
    C_cutoffs: tuple[Fraction, Fraction]
    P_cutoffs: tuple[Fraction, Fraction]
    amount_tier: Decimal = Field(ge=0)
    impact_coefficients: tuple[Decimal, Decimal]
    critical: frozenset[str]
    critical_weight: int = Field(gt=0)
    other_weight: int = Field(gt=0)
    max_rechecks: Literal[1]
    anchor_total: dict[str, Box]

    @model_validator(mode="after")
    def check(self) -> RiskPolicy:
        if sum(self.weights_QOVM) != 1 or min(self.impact_coefficients) <= 0:
            raise ValueError("invalid risk weights")
        for lo, hi in (self.C_cutoffs, self.P_cutoffs, self.risk_edges):
            if not 0 <= lo < hi:
                raise ValueError("invalid risk cutoffs")
        return self


def _signal(raw: object) -> Decimal | None:
    if raw is None:
        return None
    value = Decimal(str(raw))
    if not value.is_finite() or not 0 <= value <= 1:
        raise ValueError("quality signals must be in [0,1]")
    return value


def _anchor(box: list | None, ref: Box | None) -> str:
    if not box or len(box) != 4 or not ref:
        return "unknown"
    x, y, u, v = map(Decimal, map(str, box))
    a, b, c, d = ref
    if not (0 <= x < u <= 595 and 0 <= y < v <= 842 and a < c and b < d):
        return "unknown"
    return "inside" if a <= (x + u) / 2 <= c and b <= (y + v) / 2 <= d else "outlier"


def _rules(fields: dict) -> tuple[set[str], set[str]]:
    """Exact arithmetic for the V1 candidate fixture, including skipped operands."""
    failed, skipped = set(), set()
    rows = line_items(fields)
    amounts = []
    for path, row in rows.items():
        qty, price, amount = (number(row.get(k)) for k in ("qty", "price", "amount"))
        if None in (qty, price, amount):
            skipped.add(path + ".amount")
        elif qty * price != amount:
            failed.add(path + ".amount")
        if amount is not None:
            amounts.append(amount)
    total = number(fields.get("total"))
    if total is None or not rows or len(rows) != len(amounts):
        skipped.add("total")
    elif total != sum(amounts):
        failed.add("total")
    return failed, skipped


def _attempt(
    features: dict,
    n: int,
    impact: Decimal | None,
    policy: RiskPolicy,
    attempt: int,
    incomplete: bool,
) -> dict:
    k = len(features)
    low_c, high_c = policy.C_cutoffs
    low_p, high_p = policy.P_cutoffs
    p = r = None
    risk, route = "unknown", "manual"
    if (
        k
        and impact is not None
        and not incomplete
        and all(f["C"] is not None for f in features.values())
    ):
        average = sum(f["weight"] * f["C"] for f in features.values()) / sum(
            f["weight"] for f in features.values()
        )
        p = average * (1 - policy.mu * min(Decimal(n) / k, 1))
        r = (1 - p) * impact + policy.nu * n
        low, high = policy.risk_edges
        risk = "low" if r < low else "medium" if r < high else "high"
        critical_low = any(
            f["C"] < low_c and path.split(".")[-1] in policy.critical
            for path, f in features.items()
        )
        if not (n or risk == "high" or critical_low or p < low_p):
            if risk == "medium" or p < high_p or any(f["C"] < high_c for f in features.values()):
                route = "recheck" if attempt == 1 else "manual"
            else:
                route = "auto"
    return dict(
        attempt=attempt, features=features, K=k, N=n, E=impact, P=p, R=r, risk=risk, route=route
    )


def simulate(doc: dict, layout: str, signals: dict, s4: Reconciliation, policy: RiskPolicy) -> dict:
    """Use only explicit mock Q/O. V1 retries can change the OCR score of total only."""
    fields = doc["fields"]
    box = doc.get("boxes", {}).get("total")
    anchor = _anchor(box, policy.anchor_total.get(layout))
    spans = doc.get("extra_spans", [])
    void = [
        s
        for s in spans
        if s.get("label") == "已作废金额"
        and box
        and s.get("bbox") == box
        and s.get("text") == fields.get("total")
    ]
    corrected = [
        s
        for s in spans
        if s.get("label") == "更正后订单合计"
        and s.get("bbox")
        and s.get("bbox") != box
        and number(s.get("text")) is not None
    ]
    challenge = len(void) == len(corrected) == 1
    flags, missing = set(s4.flags), set(s4.missing)
    failed, skipped = _rules(fields)
    if skipped:
        missing.add("RULE_INPUT_UNKNOWN")
    if anchor == "unknown":
        missing.add("ANCHOR_UNKNOWN")
    elif anchor == "outlier":
        flags.add("ANCHOR_OUTLIER")
    if challenge:
        flags.add("VOID_SELECTED")
    elif void:
        missing.add("VOID_AMBIGUOUS")
    if "total" in failed and not challenge:
        flags.add("TOTAL_RULE")
    if failed - {"total"}:
        flags.add("ROW_PRODUCT")
    n = (
        len(s4.findings)
        + int(anchor == "outlier")
        + int(challenge or "total" in failed)
        + len(failed - {"total"})
    )
    total = number(fields.get("total"))
    impact = (
        policy.impact_coefficients[int(total >= policy.amount_tier)] if total is not None else None
    )
    q = _signal(signals.get("Q"))
    if q is None:
        missing.add("QUALITY_UNAVAILABLE")
    line_m = {row.path: row.M for row in s4.rows}
    header_m = s4.header_M
    override = dict(signals.get("O_override", {}))
    attempts = []
    for step in (1, 2):
        features = {}
        for path in fields:
            o = _signal(override.get(path, signals.get("O_default")))
            if o is None:
                missing.add("OCR_UNAVAILABLE")
            v = None if path in skipped else int(path not in failed)
            m = line_m.get(path.partition(".")[0], header_m)
            values = (q, o, v, m)
            c = (
                None
                if None in values
                else sum(w * x for w, x in zip(policy.weights_QOVM, values, strict=True))
            )
            critical = path.split(".")[-1] in policy.critical
            features[path] = dict(
                Q=q,
                O=o,
                V=v,
                M=m,
                C=c,
                weight=policy.critical_weight if critical else policy.other_weight,
            )
        attempts.append(_attempt(features, n, impact, policy, step, bool(missing)))
        if attempts[-1]["route"] != "recheck":
            break
        retry = _signal(signals.get("retry_O_total"))
        if retry is None or retry == features["total"]["O"]:
            missing.add("NO_NEW_EVIDENCE")
            break
        override["total"] = retry
    return dict(
        anchor=anchor,
        reverse_challenge=challenge,
        counterevidence=void + corrected if challenge else [],
        sum_check="fail" if failed else "unknown" if skipped else "pass",
        flags=sorted(flags),
        missing=sorted(missing),
        attempts=attempts,
        initial_route=attempts[0]["route"],
        final_route="manual" if missing else attempts[-1]["route"],
    )
