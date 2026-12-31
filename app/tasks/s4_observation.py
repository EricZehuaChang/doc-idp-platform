"""Opt-in Studio adapter. Only the server chooses a tenant's PO reference version."""

import hashlib
import json
import logging
import re

from app.parsers.base import UDR
from app.verification.register import Register, reconcile_register
from app.verification.studio import TextPolicy, assess
from app.skillengine.schema import SkillPackageLoose
from app.storage import get_storage
from app.verification.ledger import Ledger, MAX_SNAPSHOT, encode_bundle
from app.verification.s4 import reconcile

log = logging.getLogger("idp.s4")
_HEADERS = {
    "PO Number": "order_id",
    "PO Date": "date",
    "Sold to Party": "buyer_id",
    "Vendor": "vendor_id",
    "Contract ID": "contract_id",
    "Currency": "currency",
    "Tax Basis": "tax",
    "Delivery Date": "due",
}
_COLUMNS = {"Material": "sku", "Unit": "unit", "Unit Price": "price", "Delivery Qty": "qty"}


def validate_pilot(pkg: SkillPackageLoose, count: int, digest: str) -> None:
    if (
        count != 1
        or pkg.vision_first
        or (
            pkg.kind,
            pkg.skill_mode,
            pkg.document_layout,
            pkg.output_shape,
            pkg.processing_mode,
            pkg.extraction_channel,
        )
        != ("extract", "standard", "single", "object", "balanced", "model")
    ):
        raise ValueError("S4 观察仅支持标准均衡模型提取，单文件、单订单、对象输出，关闭原图首抽。")
    headers = {f.name for f in pkg.fields if f.type != "table"}
    tables = [f for f in pkg.fields if f.name == "Line Items" and f.type == "table"]
    if (
        len(tables) != 1
        or _HEADERS.keys() - headers
        or _COLUMNS.keys() - {c.name for c in tables[0].columns}
    ):
        raise ValueError("S4 缺少订单字段，请核对采购订单试点模板。")
    if not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("S4 台账版本无效。")


def _key(tenant: str, digest: str) -> str:
    if not tenant or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("invalid S4 snapshot binding")
    namespace = hashlib.sha256(tenant.encode()).hexdigest()
    return f"verification/{namespace}/{digest}.json"


def publish_snapshot(tenant: str, files: dict[str, str]) -> str:
    """Local operator command only. A new policy or CSV creates a different storage key."""
    ledger = Ledger.parse(files)
    config = json.loads(files["policy.json"])
    if "studio_register" in config:
        Register.validate_python(config["studio_register"])
    if "studio_scan" in config:
        from app.verification.scan_risk import ScanPolicy
        policy = ScanPolicy.model_validate(config)
        if "studio_text" in config or policy.layouts.keys() != config.get("studio_register", {}).keys():
            raise ValueError("mixed or incomplete scan register")
    if "studio_text" in config:
        TextPolicy.model_validate_json(files["policy.json"])
    payload = encode_bundle(files)
    if len(payload) > MAX_SNAPSHOT:
        raise ValueError("PO snapshot exceeds size limit")
    storage = get_storage()
    key = _key(tenant, ledger.digest)
    if not storage.exists(key):
        storage.put_bytes(key, payload)
    if storage.read_bytes(key) != payload:
        raise ValueError("stored PO snapshot does not match")
    return ledger.digest


def candidate(result: dict) -> dict[str, str]:
    """Translate the IDP object contract. Never substitute ship-to or original confidence."""
    fields = {}
    for name, target in _HEADERS.items():
        cell = result.get(name) or {}
        value = cell.get("$value")
        if name == "PO Number":
            value = cell.get("$raw", value)
        fields[target] = str(value if value is not None else "").strip()
    for i, row in enumerate(result.get("Line Items") or []):
        if not isinstance(row, dict):
            raise ValueError("invalid PO row")
        for name, target in _COLUMNS.items():
            value = row.get(name)
            fields[f"lines[{i}].{target}"] = str(value if value is not None else "").strip()
        if row.get("Delivery Date"):
            fields[f"lines[{i}].due"] = str(row["Delivery Date"]).strip()
    return fields


def _price_location(row: dict) -> dict | None:
    hits = (row.get("$cells") or {}).get("Unit Price", {}).get("$hits") or []
    if len(hits) != 1:
        return None
    hit = hits[0]
    if not hit.get("page") or len(hit.get("bbox") or []) != 4:
        return None
    return dict(page=hit["page"], bbox=hit["bbox"])


def observe(
    tenant: str,
    digest: str,
    result: dict,
    revision: int,
    udr: UDR | None = None,
    sample_id: str = "",
    input_sha256: str = "",
    *,
    scan: dict | None = None,
    retry=None,
) -> dict:
    """Never expose individual historical transactions or modify the existing review gate."""
    summary = dict(mode="observe", snapshot=digest, result_revision=revision)
    try:
        storage = get_storage()
        key = _key(tenant, digest)
        if storage.size(key) > MAX_SNAPSHOT:
            raise ValueError("snapshot too large")
        blob = storage.read_bytes(key)
        if hashlib.sha256(blob).hexdigest() != digest:
            raise ValueError("snapshot changed")
        files = json.loads(blob)
        ledger = Ledger.parse(files)
        fields = candidate(result)
        rows = result.get("Line Items") or []
        config = json.loads(files["policy.json"])
        if "studio_register" in config:
            for i, row in enumerate(rows):
                fields[f"lines[{i}].line"] = str(row.get("Line") or "").strip()
            register = Register.validate_python(config["studio_register"])
            report, summary["linked"] = reconcile_register(
                fields, ledger, register, sample_id, input_sha256
            )
        else:
            report = reconcile(fields, ledger)
        # Only aggregates, never trade IDs, names or original ledger rows.
        lines = [
            dict(
                path=r.path,
                price=fields[r.path + ".price"],
                location=_price_location(row),
                history_n=r.history_n,
                baseline=str(r.baseline) if r.baseline is not None else None,
                **{
                    k: float(v) if v is not None else None
                    for k, v in (("G", r.G), ("H", r.H), ("T", r.T), ("M", r.M), ("D", r.D))
                },
            )
            for r, row in zip(report.rows, rows, strict=True)
        ]
        if scan is not None:
            from app.verification.scan_risk import ScanPolicy, assess_scan
            if scan["input_sha256"] != input_sha256 or "studio_register" not in config:
                raise ValueError("missing input binding")
            summary["s5"] = assess_scan(scan, report, ScanPolicy.model_validate(config), retry)
            for row in lines:
                box = scan["cells"][row["path"] + ".price"]["bbox"]
                row["location"] = dict(page=1, bbox=box)
        elif udr is not None and "studio_text" in config:
            try:
                policy = TextPolicy.model_validate_json(files["policy.json"])
                total = (result.get("Total") or {}).get("$value")
                fields["total"] = str(total if total is not None else "").strip()
                for i, row in enumerate(rows):
                    value = row.get("Amount")
                    fields[f"lines[{i}].amount"] = str(value if value is not None else "").strip()
                summary["s5"] = assess(fields, udr, report, policy)
            except Exception as exc:
                log.warning("S5 observation unavailable (%s)", type(exc).__name__)
                summary["s5"] = dict(
                    missing=["S5_UNAVAILABLE"],
                    final_route="manual",
                    attempts=[],
                    locations=[],
                    flags=[],
                )
        return dict(
            **summary,
            lines=lines,
            policy=ledger.policy.version,
            flags=report.flags,
            missing=report.missing,
            header_M=float(report.header_M) if report.header_M is not None else None,
            issues=[
                {
                    "code": f.code,
                    "path": f.source.removeprefix("PO.")
                    if f.code in {"SHIP_QTY", "BILL_PRICE"}
                    else f.path,
                }
                for f in report.findings + report.gaps
            ],
        )
    except Exception as exc:
        # A broken optional observation must not turn a successful extraction into a failure.
        log.warning("S4 observation unavailable (%s)", type(exc).__name__)
        return dict(
            **summary, lines=[], flags=[], missing=["S4_UNAVAILABLE"], header_M=None, issues=[]
        )
