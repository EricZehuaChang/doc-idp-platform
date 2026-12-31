"""Exercise Studio on synthetic V1 PDF bytes. Offline, serial, isolated SQLite only.

The model boundary is replaced with a fixed-format reader of the actual text layer.
It deliberately selects an explicitly void amount when present to probe the challenger.
No replay.jsonl, OCR confidence, expected answers, training or external services.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient


def read_po(messages: list, *args, **kwargs) -> tuple:
    text = messages[-1]["content"].split("## 文档内容\n", 1)[1]
    if "IDP / SYNTHETIC DATA PO-" not in text or "合成样本" not in text:
        raise ValueError("synthetic PO required")
    lines = text.splitlines()
    header = next(text_line for text_line in lines if text_line.startswith("PO-")).split()
    buyer = next(text_line for text_line in lines if re.match(r"C\d+ ", text_line)).split()
    vendor = next(text_line for text_line in lines if re.match(r"V\d+ ", text_line)).split()
    rows = []
    for line in lines:
        if re.match(r"^\d+ MAT-", line):
            row = line.split()
            rows.append(
                {
                    "Line": row[0],
                    "Material": row[1],
                    "Unit": row[-4],
                    "Delivery Qty": row[-3],
                    "Unit Price": row[-2],
                    "Amount": row[-1],
                }
            )
    total = next(text_line for text_line in lines if re.fullmatch(r"\d+\.\d{2}", text_line))
    trap = next(
        (text_line.split()[-1] for text_line in lines if text_line.startswith("已作废金额 ")), None
    )
    data = {
        "PO Number": header[0],
        "Contract ID": header[1],
        "PO Date": header[2],
        "Delivery Date": header[3],
        "Sold to Party": buyer[0],
        "Vendor": vendor[0],
        "Ship to Party": " ".join(vendor[2:]),
        "Currency": buyer[-2],
        "Tax Basis": buyer[-1],
        "Line Items": rows,
        "Total": trap or total,
    }
    return data, {}, "fixture-text"


def sample_key(case: str) -> str:
    # Deterministic fixture IDs only, in a new isolated database.
    return hashlib.sha256(("studio-v1/" + case).encode()).hexdigest()[:32]


def build_register(inputs: Path, cases: list[str]) -> dict:
    from app.parsers.electronic import PdfPlumberParser

    register = {}
    for line in (inputs / "tasks.jsonl").read_text(encoding="utf-8-sig").splitlines():
        task = json.loads(line)
        case = task["case_id"]
        if case not in cases:
            continue
        if not re.fullmatch("T[0-9]{4}", case) or sample_key(case) in register:
            raise ValueError("invalid or repeated case")
        item = dict(partition=task["split"], received_at=task["received_at"])
        for kind, doc in task["documents"].items():
            if kind not in {"PO", "DN", "INV"}:
                raise ValueError("unsupported document")
            path = inputs / "pdf" / f"{case}-{kind}.pdf"
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            if digest != doc["sha256"]:
                raise ValueError("PDF digest mismatch")
            text = PdfPlumberParser().parse(str(path)).full_text()
            if f"IDP / SYNTHETIC DATA {kind}-" not in text:
                raise ValueError("wrong synthetic document type")
            lines = text.splitlines()
            order, _, day, _ = next(row for row in lines if row.startswith("PO-")).split()
            if kind == "PO":
                item.update(sha256=digest, order_id=order)
                continue
            fields = dict(order_id=order, date=day)
            rows = [row.split() for row in lines if re.match(r"^\d+ MAT-", row)]
            for i, row in enumerate(rows):
                for key, value in zip(
                    ("line", "sku", "unit", "qty", "price"),
                    (row[0], row[1], *row[-4:-1]),
                    strict=True,
                ):
                    fields[f"lines[{i}].{key}"] = value
            item["delivery" if kind == "DN" else "invoice"] = dict(sha256=digest, fields=fields)
        register[sample_key(case)] = item
    if len(register) != len(cases):
        raise ValueError("incomplete register")
    return register


async def run(inputs: Path, root: Path, cases: list[str], mode: str) -> None:
    root.mkdir(parents=True, exist_ok=False)
    os.environ.update(
        IDP_DATABASE_URL=f"sqlite+aiosqlite:///{root}/test.db",
        IDP_DATA_DIR=str(root),
        IDP_STORAGE_BACKEND="local",
        IDP_AUTH_MODE="off",
        IDP_DEPLOY_TIER="lite",
        IDP_QUEUE_BACKEND="inprocess",
        IDP_DEFAULT_TENANT="default",
    )
    from app.config import get_settings
    from app.db import session_factory
    from app.extraction import pipeline
    from app.main import create_app
    from app.models import Skill, SkillVersion, StudioSample, FileRecord, Correction
    from app.skillengine.studio import package_from_yaml
    from app.storage import get_storage
    from app.tasks import runner
    from app.tasks.s4_observation import publish_snapshot
    from app.verification.ledger import read_bundle
    from scripts.import_s4_snapshot import native_bundle, with_register
    from sqlalchemy import select

    cfg = get_settings()
    if cfg.database_url != os.environ["IDP_DATABASE_URL"] or cfg.data_dir != root:
        raise RuntimeError("isolation error")
    app = create_app()
    logging.getLogger("httpx").setLevel(logging.WARNING)
    pkg = package_from_yaml(Path("configs/purchase_order_s4.yaml").read_text())
    pkg.parser = "pdfplumber"
    if mode == "review":
        pkg.review_policy.mode = "always"
    code = pkg.skill_code
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c,
    ):
        files = native_bundle(read_bundle(inputs))
        if mode in {"observe", "review"}:
            register = await asyncio.to_thread(build_register, inputs, cases)
            (root / "register.json").write_text(
                json.dumps(register, ensure_ascii=False, sort_keys=True)
            )
            files = with_register(files, register)
        snapshot = publish_snapshot("default", files)
        cfg.s4_studio_snapshots = {} if mode == "baseline" else {"default": {f"{code}@1": snapshot}}
        async with session_factory()() as s:
            s.add(Skill(code=code, tenant_id="default", name=pkg.name, kind="extract"))
            s.add(
                SkillVersion(
                    tenant_id="default",
                    skill_code=code,
                    version=1,
                    status="draft",
                    package=pkg.model_dump(),
                )
            )
            await s.commit()
        url = "/api/v1/studio/runs"
        with (root / "observations.jsonl").open("x") as log:
            for case in cases:
                if not re.fullmatch("T[0-9]{4}", case):
                    raise ValueError("invalid case ID")
                name = case + "-PO.pdf"
                raw = (inputs / "pdf" / name).read_bytes()
                key = get_storage().put_bytes("samples/" + name, raw)
                async with session_factory()() as s:
                    sample = StudioSample(
                        id=sample_key(case),
                        tenant_id="default",
                        file_name=name,
                        storage_key=key,
                        uploader_id="demo",
                        skill_code=code,
                    )
                    s.add(sample)
                    await s.commit()
                    sid = sample.id
                jobs = []
                with patch.object(runner, "submit", jobs.append):
                    response = await c.post(url, json={"skill_code": code, "sample_ids": [sid]})
                response.raise_for_status()
                row = response.json()["runs"][0]
                with patch.object(pipeline, "chat_json_with_fallback", read_po):
                    await runner.process_transaction(jobs[0])
                detail_url = url + "/" + row["run_id"]
                d = (await c.get(detail_url)).raise_for_status().json()
                fid = d["file_id"]
                async with session_factory()() as s:
                    file = await s.get(FileRecord, fid)
                    if not file.result:
                        raise ValueError((case, file.status, file.error))
                    result = file.result
                    original = file.status
                entry = dict(
                    case=case,
                    mode=mode,
                    source=name,
                    parser="pdfplumber",
                    input_sha256=hashlib.sha256(raw).hexdigest(),
                    result_revision=file.result_revision,
                    review_policy=pkg.review_policy.mode,
                    observed_fields={
                        k: v.get("$value") for k, v in result.items() if isinstance(v, dict)
                    },
                    observed_lines=[
                        {k: v for k, v in row.items() if not k.startswith("$")}
                        for row in result["Line Items"]
                    ],
                    candidate="fixture-text",
                    total=result["Total"]["$value"],
                    file_status=original,
                    result_sha256=hashlib.sha256(
                        json.dumps(result, sort_keys=True).encode()
                    ).hexdigest(),
                    run={k: v for k, v in d.items() if k != "created_by"},
                )
                if mode == "baseline":
                    assert "s4" not in d
                    print(
                        json.dumps(entry, ensure_ascii=False, allow_nan=False), file=log, flush=True
                    )
                    continue
                obs = d["s4"]
                assert (
                    obs["input_sha256"] == hashlib.sha256(raw).hexdigest()
                    and obs["snapshot"] == snapshot
                )
                assert obs["s5"]["attempts"] and "trade_ids" not in json.dumps(d)
                if case == "T0004" and mode == "review":
                    # The scripted reviewer reads the labelled, corrected value from the PDF.
                    from app.parsers.electronic import PdfPlumberParser

                    page = PdfPlumberParser().parse(str(inputs / "pdf" / name)).pages[0]
                    corrected = next(
                        b.text for b in page.blocks if re.fullmatch(r"\d+\.\d{2}", b.text)
                    )
                    assert corrected != entry["total"] and obs["s5"]["reverse_challenge"]
                    review = "/api/v1/review/" + fid
                    headers = {"X-User": "fixture-review"}
                    (await c.post(review + "/lock", headers=headers)).raise_for_status()
                    point = next(p for p in obs["s5"]["locations"] if p["role"] == "corrected")
                    edit = {"field": "Total", "value": corrected, "page": 1, "bbox": point["bbox"]}
                    (
                        await c.patch(review + "/fields", headers=headers, json={"edits": [edit]})
                    ).raise_for_status()
                    approved = (
                        await c.post(
                            review + "/confirm", headers=headers, json={"comment": "synthetic test"}
                        )
                    ).raise_for_status()
                    after = (await c.get(detail_url)).raise_for_status().json()
                    async with session_factory()() as s:
                        file = await s.get(FileRecord, fid)
                        changes = (
                            (await s.execute(select(Correction).where(Correction.file_id == fid)))
                            .scalars()
                            .all()
                        )
                        assert len(changes) == 1 and file.result["Total"]["$value"] == corrected
                        assert (
                            "s4" not in after and file.result_revision == obs["result_revision"] + 1
                        )
                        entry["scripted_review"] = dict(
                            corrected=corrected,
                            previous=changes[0].old_value,
                            recorded=changes[0].new_value,
                            correction_id=changes[0].id,
                            recorded_at=changes[0].created_at.isoformat(),
                            transaction_after=after["transaction_status"],
                            revision=file.result_revision,
                            status=approved.json()["status"],
                            corrections=len(changes),
                            old_observation_hidden=True,
                        )
                if case == "T0014":
                    assert (
                        await c.get(detail_url, headers={"X-Tenant-Id": "unrelated"})
                    ).status_code == 404
                    entry["other_tenant_http"] = 404
                print(json.dumps(entry, ensure_ascii=False, allow_nan=False), file=log, flush=True)
    print(datetime.now(timezone.utc).isoformat(), len(cases), "Studio observations")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path)
    parser.add_argument("root", type=Path, help="new, private scratch directory")
    parser.add_argument("cases", nargs="*")
    parser.add_argument(
        "--mode", choices=("observe", "single", "baseline", "review"), default="observe"
    )
    args = parser.parse_args()
    asyncio.run(
        run(
            args.inputs.resolve(),
            args.root.resolve(),
            args.cases or [f"T{i:04}" for i in range(1, 201)],
            args.mode,
        )
    )
