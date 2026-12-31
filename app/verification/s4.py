"""Deterministic PO reconciliation. Inputs are candidate strings, never corrected here."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from datetime import date
from decimal import Decimal
from statistics import median
from typing import Mapping

from app.verification.ledger import Contract, Ledger, PriceKey

Fields = Mapping[str, str]
_LINE = re.compile(r"lines\[(0|[1-9]\d*)\]\.(\w+)")


def line_items(fields: Fields) -> dict[str, dict[str, str]]:
    rows: dict[int, dict[str, str]] = {}
    for path, value in fields.items():
        if match := _LINE.fullmatch(path):
            rows.setdefault(int(match[1]), {})[match[2]] = value
    return {f"lines[{i}]": rows[i] for i in sorted(rows)}


def number(value: str | None) -> Decimal | None:
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,16}(?:\.\d{1,6})?", value):
        return None
    return Decimal(value)


def _day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value or "")
    except (TypeError, ValueError):
        return None


def normalized_id(raw: str) -> str:
    return re.sub(r"[\s/-]", "", raw)


class PriorOrders:
    """Owned by the caller, one per tenant and time partition. Query before adding."""

    def __init__(self) -> None:
        self._first: dict[str, dict[str, str]] = {}

    def add(self, raw: str, submission: str) -> None:
        if key := normalized_id(raw):
            self._first.setdefault(key, {}).setdefault(raw, submission)

    def lookup(self, raw: str) -> tuple[str | None, bool]:
        group = self._first.get(normalized_id(raw), {})
        return group.get(raw), any(other != raw for other in group)


@dataclass(frozen=True)
class Finding:
    code: str
    path: str
    observed: str
    expected: str
    source: str


@dataclass(frozen=True)
class Match:
    path: str
    sku: str
    trades: tuple[str, ...]
    baseline: Decimal | None
    D: Decimal | None
    G: int | None
    H: Decimal | None
    T: int | None
    M: Decimal | None
    contract_source: str
    scope_source: str

    @property
    def history_n(self) -> int:
        return len(self.trades)

    def scores(self) -> dict:
        return dict(
            path=self.path,
            sku=self.sku,
            history_n=self.history_n,
            baseline=str(self.baseline) if self.baseline is not None else None,
            D=self.D,
            G=self.G,
            H=self.H,
            T=self.T,
            M=self.M,
        )


@dataclass
class Reconciliation:
    rows: list[Match]
    duplicate_of: str | None
    findings: list[Finding]
    gaps: list[Finding]

    @property
    def flags(self) -> list[str]:
        return sorted({f.code for f in self.findings})

    @property
    def missing(self) -> list[str]:
        return sorted({f.code for f in self.gaps})

    @property
    def header_M(self) -> Decimal | None:
        if not self.rows or any(r.M is None for r in self.rows):
            return None
        return min(r.M for r in self.rows)

    def export(self) -> dict:
        return dict(
            s4=[r.scores() for r in self.rows],
            duplicate_of=self.duplicate_of,
            header_M=self.header_M,
            flags=self.flags,
            missing=self.missing,
            findings=[asdict(f) for f in self.findings],
            gaps=[asdict(f) for f in self.gaps],
        )


def _compare_lines(
    rows: dict[str, dict], other: Fields, kind: str, findings: list[Finding], gaps: list[Finding]
) -> None:
    """One complete delivery/invoice, joined by business line ID, not list position."""
    attr, code = ("qty", "SHIP_QTY") if kind == "DN" else ("price", "BILL_PRICE")
    linked = line_items(other)
    by_id = {line.get("line"): (path, line) for path, line in linked.items()}
    ids = {line.get("line") for line in rows.values()}
    if not all(ids) or len(ids) != len(rows) or len(by_id) != len(linked) or ids != set(by_id):
        gaps.append(Finding("LINE_LINK_UNKNOWN", kind, "", "unique matching line IDs", "PO"))
        return
    for path, row in rows.items():
        ref_path, ref = by_id[row["line"]]
        source = f"{kind}.{ref_path}"
        if not all(row.get(k) and row[k] == ref.get(k) for k in ("sku", "unit")):
            gaps.append(Finding("LINE_LINK_UNKNOWN", path, "", "matching SKU and unit", source))
            continue
        expected, observed = number(row.get(attr)), number(ref.get(attr))
        if observed is None or expected is None:
            gaps.append(Finding("CROSS_VALUE_UNKNOWN", path + "." + attr, "", "numeric", source))
        elif expected != observed:
            findings.append(
                Finding(code, source + "." + attr, ref[attr], row[attr], "PO." + path + "." + attr)
            )


def _contract_relation(
    po: Fields, contract: Contract | None, findings: list[Finding], gaps: list[Finding]
) -> int | None:
    """Contract validity is scored by T, independent of party and coverage checks."""
    cid = po.get("contract_id", "")
    relation: int | None = 1
    if not contract:
        gaps.append(
            Finding("CONTRACT_UNKNOWN", "contract_id", cid, "known contract", "contracts.csv")
        )
        relation = None
    else:
        for key, code in (
            ("buyer_id", "BUYER_EDGE"),
            ("vendor_id", "SUPPLIER_EDGE"),
            ("currency", "CURRENCY_EDGE"),
            ("tax", "TAX_EDGE"),
        ):
            observed, expected = po.get(key, ""), getattr(contract, key)
            if not observed:
                gaps.append(Finding("RELATION_UNKNOWN", key, "", expected, contract.source))
                if relation != 0:
                    relation = None
            elif observed != expected:
                relation = 0
                findings.append(Finding(code, key, observed, expected, contract.source))

    return relation


def _timeline(
    po: Fields,
    rows: dict[str, dict],
    contract: Contract | None,
    day: date | None,
    invoice: Fields | None,
    delivery: Fields | None,
    findings: list[Finding],
    gaps: list[Finding],
) -> int | None:
    raw = po.get("order_id", "")
    timing: int | None = 1 if contract and day else None
    if not day:
        gaps.append(Finding("DATE_UNKNOWN", "date", po.get("date", ""), "order date", "PO"))
    elif contract and not (contract.start <= day <= contract.end):
        timing = 0
        findings.append(
            Finding(
                "CONTRACT_DATE",
                "date",
                po["date"],
                f"{contract.start}..{contract.end}",
                contract.source,
            )
        )

    dates = [("due", po.get("due", ""), "DUE_BEFORE_PO")]
    dates.extend(
        (path + ".due", row["due"], "DUE_BEFORE_PO") for path, row in rows.items() if row.get("due")
    )
    for kind, partner, code in (
        ("INV", invoice, "INVOICE_BEFORE_PO"),
        ("DN", delivery, "SHIP_BEFORE_PO"),
    ):
        if partner is None:
            continue
        if not raw or partner.get("order_id") != raw:
            gaps.append(
                Finding(
                    "ORDER_LINK_UNKNOWN",
                    kind + ".order_id",
                    partner.get("order_id", ""),
                    raw,
                    "PO.order_id",
                )
            )
            if timing != 0:
                timing = None
            continue
        dates.append((kind + ".date", partner.get("date", ""), code))
        _compare_lines(rows, partner, kind, findings, gaps)
    for path, value, code in dates:
        when = _day(value)
        if not when:
            gaps.append(Finding("DATE_UNKNOWN", path, value, "event date", "PO.date"))
            if timing != 0:
                timing = None
        elif day and when < day:
            timing = 0
            findings.append(Finding(code, path, value, po["date"], "PO.date"))

    return timing


def _historical_price(
    ledger: Ledger,
    key: PriceKey,
    day: date | None,
    raw: str,
    row: Fields,
    path: str,
    findings: list[Finding],
    gaps: list[Finding],
) -> tuple[tuple[str, ...], Decimal | None, Decimal | None, Decimal | None]:
    policy = ledger.policy
    g, h, t = policy.gamma
    order_key = normalized_id(raw)
    price = number(row.get("price"))
    price_path = path + ".price"
    samples = []
    if day and all(key):
        samples = [
            sale
            for sale in ledger.history.get(key, ())
            if 0 < (day - sale.day).days <= policy.history_days
            and sale.known < day
            and normalized_id(sale.trade_id) != order_key
        ]
    B = D = H = None
    if price is None:
        gaps.append(Finding("PRICE_UNKNOWN", price_path, row.get("price", ""), "unit price", "PO"))
    if not day or not all(key):
        gaps.append(Finding("HISTORY_KEY_UNKNOWN", price_path, "", "comparable terms", "PO"))
    elif len(samples) < policy.min_history:
        gaps.append(
            Finding(
                "INSUFFICIENT_HISTORY",
                price_path,
                str(len(samples)),
                str(policy.min_history),
                "history.csv",
            )
        )
    else:
        B = median(s.price for s in samples)
        if B == 0:
            gaps.append(Finding("ZERO_BASELINE", price_path, "0", "positive median", "history.csv"))
        elif price is not None:
            D = abs(price - B) / abs(B)
            H = 1 - min(D / policy.D0, Decimal(1))
            # Charge a price fact only if it crosses the floor on its own.
            if g + h * H + t < policy.min_M:
                findings.append(
                    Finding("PRICE_DEVIATION", price_path, row["price"], str(B), "history.csv")
                )
    return tuple(s.trade_id for s in samples), B, D, H


def reconcile(
    po: Fields,
    ledger: Ledger,
    *,
    invoice: Fields | None = None,
    delivery: Fields | None = None,
    prior: PriorOrders | None = None,
) -> Reconciliation:
    """Evaluate the supplied evidence as of the order date. Missing partners are optional."""
    policy = ledger.policy
    findings: list[Finding] = []
    gaps: list[Finding] = []
    rows = line_items(po)
    raw = po.get("order_id", "")
    duplicate = None
    if not normalized_id(raw):
        gaps.append(Finding("ORDER_ID_UNKNOWN", "order_id", raw, "order ID", "PO"))
    elif prior is not None:
        duplicate, ambiguous = prior.lookup(raw)
        if duplicate:
            findings.append(Finding("DUPLICATE_PO", "order_id", raw, "unique", duplicate))
        if ambiguous:
            gaps.append(
                Finding("AMBIGUOUS_PO", "order_id", raw, "distinct raw IDs", "prior orders")
            )

    cid = po.get("contract_id", "")
    contract = ledger.contracts.get(cid)
    day = _day(po.get("date"))
    relation = _contract_relation(po, contract, findings, gaps)
    timing = _timeline(po, rows, contract, day, invoice, delivery, findings, gaps)

    if not rows:
        gaps.append(Finding("LINES_MISSING", "lines", "", "order lines", "PO"))
    matches = []
    g, h, t = policy.gamma
    for path, row in rows.items():
        sku, unit = row.get("sku", ""), row.get("unit", "")
        G = relation
        scope = ledger.scope.get((cid, sku))
        if not sku or not unit:
            gaps.append(Finding("RELATION_UNKNOWN", path, "", "SKU and unit", "contract_lines.csv"))
            if G != 0:
                G = None
        elif contract and not scope:
            G = 0
            findings.append(Finding("SKU_SCOPE", path + ".sku", sku, cid, "contract_lines.csv"))
        elif scope and unit != scope[0]:
            G = 0
            findings.append(Finding("UNIT_SCOPE", path + ".unit", unit, scope[0], scope[1]))

        key = (po.get("buyer_id", ""), sku, unit, po.get("currency", ""), po.get("tax", ""))
        trade_ids, B, D, H = _historical_price(ledger, key, day, raw, row, path, findings, gaps)
        M = None
        if G is not None and H is not None and timing is not None:
            M = g * G + h * H + t * timing
        matches.append(
            Match(
                path,
                sku,
                trade_ids,
                B,
                D,
                G,
                H,
                timing,
                M,
                contract.source if contract else "",
                scope[1] if scope else "",
            )
        )
    return Reconciliation(matches, duplicate, findings, gaps)
