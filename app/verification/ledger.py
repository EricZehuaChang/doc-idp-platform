"""Validate and index a complete, single-tenant PO reference snapshot."""

from __future__ import annotations

import csv
import hashlib
import io
import json
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator

Fraction = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
PriceKey = tuple[str, str, str, str, str]


class Policy(BaseModel):
    # The same file also contains the offline risk policy.
    model_config = ConfigDict(frozen=True)
    version: str = Field(min_length=1)
    history_days: int = Field(gt=0, le=36500)
    min_history: int = Field(ge=1)
    D0: Decimal = Field(gt=0, allow_inf_nan=False)
    gamma: tuple[Fraction, Fraction, Fraction]
    min_M: Fraction

    @model_validator(mode="after")
    def normalized(self) -> Policy:
        if sum(self.gamma) != 1:
            raise ValueError("gamma weights must sum to one")
        return self


@dataclass(frozen=True)
class Contract:
    buyer_id: str
    vendor_id: str
    currency: str
    tax: str
    start: date
    end: date
    source: str


@dataclass(frozen=True)
class Trade:
    trade_id: str
    day: date
    known: date
    price: Decimal


_COLUMNS = {
    "customers.csv": "buyer_id buyer warehouse",
    "suppliers.csv": "vendor_id vendor",
    "products.csv": "sku product unit",
    "contracts.csv": "contract_id buyer_id vendor_id valid_from valid_to currency tax",
    "contract_lines.csv": "contract_id sku unit",
    "history.csv": "trade_id trade_date known_at buyer_id vendor_id sku qty unit currency tax unit_price amount status",
}
MAX_SNAPSHOT = 32 * 1024 * 1024


def encode_bundle(files: dict[str, str]) -> bytes:
    return json.dumps(files, ensure_ascii=False, sort_keys=True).encode()


def read_bundle(inputs: Path) -> dict[str, str]:
    """Read only policy and six fixed CSVs. No candidates or labels in the snapshot."""
    paths = [inputs / "policy.json", *(inputs / "reference" / name for name in _COLUMNS)]
    if sum(p.stat().st_size for p in paths) > MAX_SNAPSHOT:
        raise ValueError("PO snapshot exceeds size limit")
    return {p.name: p.read_bytes().decode("utf-8-sig") for p in paths}


def _table(name: str, raw: str) -> dict[tuple[str, ...], dict[str, str]]:
    reader = csv.DictReader(io.StringIO(raw), strict=True)
    cols = _COLUMNS[name].split()
    if reader.fieldnames != cols:
        raise ValueError(f"{name}: unexpected columns")
    result = {}
    for row in reader:
        source = f"{name}:{reader.line_num}"
        if None in row or any(not v or v.strip() != v for v in row.values()):
            raise ValueError(f"{source}: missing or malformed field")
        key = (row[cols[0]], row["sku"]) if name == "contract_lines.csv" else (row[cols[0]],)
        if key in result:
            raise ValueError(f"{source}: duplicate key")
        result[key] = dict(row, source=source)
    return result


def _number(row: dict, key: str, scale: int) -> Decimal:
    try:
        n = Decimal(row[key])
    except InvalidOperation:
        n = Decimal("NaN")
    if not n.is_finite() or n < 0 or n.adjusted() > 15 or n.as_tuple().exponent < -scale:
        raise ValueError(f"{row['source']}: invalid {key}")
    return n


@dataclass(frozen=True)
class Ledger:
    policy: Policy
    digest: str
    contracts: Mapping[str, Contract]
    scope: Mapping[tuple[str, str], tuple[str, str]]
    history: Mapping[PriceKey, tuple[Trade, ...]]

    @classmethod
    def parse(cls, files: dict[str, str]) -> Ledger:
        if set(files) != {*_COLUMNS, "policy.json"}:
            raise ValueError("incomplete or unexpected reference files")
        policy = Policy.model_validate_json(files["policy.json"])
        payload = encode_bundle(files)
        digest = hashlib.sha256(payload).hexdigest()
        customers = _table("customers.csv", files["customers.csv"])
        vendors = _table("suppliers.csv", files["suppliers.csv"])
        products = _table("products.csv", files["products.csv"])
        contracts = _table("contracts.csv", files["contracts.csv"])
        scope = _table("contract_lines.csv", files["contract_lines.csv"])
        trades = _table("history.csv", files["history.csv"])

        def check_parties(row: dict) -> None:
            if (row["buyer_id"],) not in customers or (row["vendor_id"],) not in vendors:
                raise ValueError(f"{row['source']}: unknown party")

        agreements = {}
        for (cid,), row in contracts.items():
            check_parties(row)
            start, end = date.fromisoformat(row["valid_from"]), date.fromisoformat(row["valid_to"])
            if start > end:
                raise ValueError(f"{row['source']}: inverted term")
            agreements[cid] = Contract(
                row["buyer_id"],
                row["vendor_id"],
                row["currency"],
                row["tax"],
                start,
                end,
                row["source"],
            )
        coverage = {}
        for (cid, sku), row in scope.items():
            if (
                cid not in agreements
                or (sku,) not in products
                or products[sku,]["unit"] != row["unit"]
            ):
                raise ValueError(f"{row['source']}: invalid contract line")
            coverage[cid, sku] = (row["unit"], row["source"])
        if not agreements or set(agreements) != {cid for cid, _ in coverage}:
            raise ValueError("contract without coverage")
        groups: dict[PriceKey, list[Trade]] = {}
        for (tid,), row in trades.items():
            check_parties(row)
            trade = Trade(
                tid,
                date.fromisoformat(row["trade_date"]),
                date.fromisoformat(row["known_at"]),
                _number(row, "unit_price", 2),
            )
            if (row["sku"],) not in products or row["status"] not in {"confirmed", "void"}:
                raise ValueError(f"{row['source']}: invalid SKU or state")
            qty = _number(row, "qty", 6)
            if not qty or trade.price * qty != _number(row, "amount", 2) or trade.known < trade.day:
                raise ValueError(f"{row['source']}: inconsistent trade")
            if row["status"] == "confirmed":
                key = (row["buyer_id"], row["sku"], row["unit"], row["currency"], row["tax"])
                groups.setdefault(key, []).append(trade)
        return cls(
            policy,
            digest,
            MappingProxyType(agreements),
            MappingProxyType(coverage),
            MappingProxyType({k: tuple(v) for k, v in groups.items()}),
        )
