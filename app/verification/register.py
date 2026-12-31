"""An optional immutable, tenant-local register of associated business documents."""

from __future__ import annotations

from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from app.verification.ledger import Ledger
from app.verification.s4 import Finding, PriorOrders, Reconciliation, reconcile

Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Identifier = Annotated[str, Field(min_length=1, max_length=128)]


class Partner(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sha256: Digest
    fields: dict[str, str] = Field(min_length=1, max_length=20000)


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sha256: Digest
    partition: Identifier
    received_at: AwareDatetime
    order_id: Identifier
    invoice: Partner | None = None
    delivery: Partner | None = None


Register = TypeAdapter(dict[Identifier, Submission])


def reconcile_register(
    po: dict[str, str], ledger: Ledger, register: dict[str, Submission], sample_id: str, digest: str
) -> tuple[Reconciliation, dict[str, str]]:
    item = register.get(sample_id)
    if not item or item.sha256 != digest:
        report = reconcile(po, ledger)
        report.gaps.append(Finding("LINK_UNVERIFIED", "order_id", "", "pinned sample", "register"))
        return report, {}
    prior = PriorOrders()
    for key, row in register.items():
        if row.partition == item.partition and row.received_at < item.received_at:
            prior.add(row.order_id, key)
    if item.order_id != po.get("order_id"):
        report = reconcile(po, ledger)
        report.gaps.append(Finding("ORDER_LINK_UNKNOWN", "order_id", "", "same order", "register"))
        return report, {}
    linked = {k: v for k, v in (("delivery", item.delivery), ("invoice", item.invoice)) if v}
    report = reconcile(po, ledger, prior=prior, **{k: v.fields for k, v in linked.items()})
    return report, {k: v.sha256 for k, v in linked.items()}
