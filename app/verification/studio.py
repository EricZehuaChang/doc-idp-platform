"""Opt-in observation of single-page native POs. Never infer image quality or OCR."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from pydantic import Field, model_validator

from app.extraction.confidence import _tight
from app.parsers.base import Page, UDR
from app.verification.ledger import Fraction
from app.verification.risk import RiskPolicy, _anchor, _attempt, _rules
from app.verification.s4 import Reconciliation, line_items, number


class TextPolicy(RiskPolicy):
    studio_text: dict[str, str] = Field(min_length=1, max_length=64)
    text_weights: tuple[Fraction, Fraction, Fraction]

    @model_validator(mode="after")
    def validate_layouts(self) -> TextPolicy:
        if sum(self.text_weights) != 1 or min(self.text_weights) <= 0:
            raise ValueError("invalid native text weights")
        for marker, layout in self.studio_text.items():
            if not marker.strip() or layout not in self.anchor_total:
                raise ValueError("missing layout or total reference")
            x, y, u, v = self.anchor_total[layout]
            if not (0 <= x < u <= 595 and 0 <= y < v <= 842):
                raise ValueError("invalid total reference")
        return self


@dataclass(frozen=True)
class Token:
    value: str
    box: list[float]

    def location(self, role: str) -> dict:
        return {"role": role, "page": 1, "bbox": self.box}


def _tokens(page: Page) -> dict[str, list[Token]]:
    index = defaultdict(list)
    for block in page.blocks:
        for match in re.finditer(r"\S+", block.text):
            box = _tight(block, match.start(), match.end() - 1) or block.bbox
            if not box or len(box) != 4:
                continue
            x, y, u, v = box
            if 0 <= x < u <= page.width and 0 <= y < v <= page.height:
                value = match.group()
                index[value].append(Token(value, box))
    return index


def _labelled(tokens: dict[str, list[Token]], labels: tuple[str, ...]) -> list[Token]:
    """Only pair a monetary token with an unambiguous label on its own visual row."""
    values = [t for word, items in tokens.items() if number(word) is not None for t in items]
    if sum(len(tokens.get(key, ())) for key in labels) > 8:
        return []
    results = []
    for label in labels:
        for tag in tokens.get(label, []):
            _, top, right, bottom = tag.box
            for t in values:
                x, y, _, v = t.box
                if (x >= right or tag.box == t.box) and max(y, top) < min(v, bottom):
                    results.append(t)
    return results


def _recheck_rows(page: Page, fields: dict[str, str]) -> list[int]:
    """Re-read quantities and prices in the SKU rows. Do not reuse candidate line amounts."""
    expected = line_items(fields)
    indexed = {}
    for index, block in enumerate(page.blocks):
        row = block.text.split()
        if len(row) < 6 or not row[0].isdigit():
            continue
        key = (row[1], row[-4])
        if key in indexed:
            return []
        indexed[key] = (index, row)
    if not expected or len(expected) != len(indexed):
        return []
    extended = Decimal(0)
    seen = []
    for item in expected.values():
        key = (item.get("sku"), item.get("unit"))
        if key not in indexed:
            return []
        index, row = indexed.pop(key)
        if item.get("line") and item["line"] != row[0]:
            return []
        qty, price = number(row[-3]), number(row[-2])
        if (
            qty is None
            or price is None
            or qty != number(item.get("qty"))
            or price != number(item.get("price"))
        ):
            return []
        extended += qty * price
        seen.append(index)
    return seen if extended == number(fields.get("total")) else []


def _json_scores(attempt: dict) -> dict:
    def numeric(values: dict) -> dict:
        return {k: float(v) if isinstance(v, Decimal) else v for k, v in values.items()}

    return {**numeric(attempt), "features": {k: numeric(v) for k, v in attempt["features"].items()}}


def assess(fields: dict[str, str], udr: UDR, report: Reconciliation, policy: TextPolicy) -> dict:
    """Compute recommendations only. Text support S, rule V and S4 M are independent of Q/O."""
    missing = set(report.missing)
    flags = set(report.flags)
    page = udr.pages[0] if udr.parser == "pdfplumber" and len(udr.pages) == 1 else None
    if not page or page.page_no != 1 or not (page.width > 0 and page.height > 0):
        return dict(
            method="native-text-v1",
            final_route="manual",
            flags=sorted(flags),
            missing=sorted(missing | {"NATIVE_PAGE_REQUIRED"}),
            attempts=[],
            locations=[],
            anchor="unknown",
            reverse_challenge=False,
        )
    layouts = [
        policy.studio_text[b.text.strip()]
        for b in page.blocks
        if b.text.strip() in policy.studio_text
    ]
    layout = layouts[0] if len(layouts) == 1 else None
    if not layout:
        missing.add("LAYOUT_UNKNOWN")
    tokens = _tokens(page)
    total = fields.get("total", "")
    amount = number(total)
    hits = tokens.get(total, [])
    void = _labelled(tokens, ("已作废金额", "作废金额"))
    current = _labelled(tokens, ("订单合计", "更正后订单合计"))
    selected = [t for t in void if t.value == total]
    valid = current[0] if len(current) == 1 else None
    challenge = bool(
        len(selected) == 1
        and valid
        and amount is not None
        and number(valid.value) != amount
        and valid.box != selected[0].box
    )
    locations = []
    if challenge:
        flags.add("VOID_SELECTED")
        locations = [selected[0].location("void"), valid.location("corrected")]
    elif selected:
        missing.add("VOID_AMBIGUOUS")
    if valid and not challenge:
        locations.append(valid.location("total"))
        if valid.value != total:
            flags.add("TOTAL_CONFLICT")
    if not valid or not hits:
        missing.add("TOTAL_UNRESOLVED")
    # Distinguish a wrong candidate from the layout of the actual payable amount.
    target = selected[0] if challenge else valid
    rect = policy.anchor_total.get(layout)
    anchor = "unknown"
    if target and rect:
        box = [
            v * size / dim
            for v, size, dim in zip(target.box, (595, 842) * 2, (page.width, page.height) * 2)
        ]
        anchor = _anchor(box, rect)
    if anchor == "unknown":
        missing.add("ANCHOR_UNKNOWN")
    elif anchor == "outlier":
        flags.add("ANCHOR_OUTLIER")
    failed, skipped = _rules(fields)
    if skipped:
        missing.add("RULE_INPUT_UNKNOWN")
    if "total" in failed and not challenge:
        flags.add("TOTAL_RULE")
    if failed - {"total"}:
        flags.add("ROW_PRODUCT")
    n = (
        len(report.findings)
        + len(failed - {"total"})
        + int(anchor == "outlier")
        + int(challenge or "total" in failed or "TOTAL_CONFLICT" in flags)
    )
    impact = (
        policy.impact_coefficients[int(amount >= policy.amount_tier)]
        if amount is not None
        else None
    )
    line_scores = {row.path: row.M for row in report.rows}
    head = report.header_M
    features = {}
    for path, value in fields.items():
        if not value or value not in tokens:
            missing.add("NO_SOURCE_MATCH")
        support = Decimal(1) if value in tokens else None
        # A match in text cannot choose between repeated totals. Defer to a
        # second, label-bound pass rather than trusting the first occurrence.
        if path == "total" and len(hits) > 1:
            support = Decimal("0.5")
        rule = None if path in skipped else int(path not in failed)
        match = line_scores.get(path.partition(".")[0], head)
        values = (support, rule, match)
        score = (
            None
            if None in values
            else sum(w * v for w, v in zip(policy.text_weights, values, strict=True))
        )
        critical = path.rsplit(".", 1)[-1] in policy.critical
        features[path] = dict(
            S=support,
            V=rule,
            M=match,
            C=score,
            weight=policy.critical_weight if critical else policy.other_weight,
        )
    first = _attempt(features, n, impact, policy, 1, bool(missing))
    attempts = [_json_scores(first)]
    if first["route"] == "recheck":
        reread = _recheck_rows(page, fields) if len(hits) > 1 else []
        if reread and valid and valid in hits and not selected:
            revised = dict(features)
            f = features["total"]
            revised["total"] = {**f, "S": 1, "C": f["C"] + policy.text_weights[0] / 2}
            attempts.append(_json_scores(_attempt(revised, n, impact, policy, 2, False)))
            attempts[-1]["source_blocks"] = reread
            locations = [valid.location("recheck")]
        else:
            missing.add("NO_NEW_EVIDENCE")
    return dict(
        method="native-text-v1",
        layout=layout,
        anchor=anchor,
        reverse_challenge=challenge,
        flags=sorted(flags),
        missing=sorted(missing),
        attempts=attempts,
        locations=locations,
        final_route="manual" if missing else attempts[-1]["route"],
    )
