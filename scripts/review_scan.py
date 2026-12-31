"""After predictions are sealed, exercise review on clean-business synthetic cases with OCR errors."""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
from copy import deepcopy
from pathlib import Path

from httpx import ASGITransport, AsyncClient

from scripts.fit_scan_risk import equal, read_jsonl
from scripts.probe_scan import isolate
from app.verification.scan import digest


async def review(inputs: Path, root: Path):
    obs = root / "observations.jsonl"
    if not obs.is_file() or not (root / "test.db").exists():
        raise ValueError("existing isolated pilot required")
    records = list(read_jsonl(obs))
    if not records or not all(e["run"]["s4"]["mode"] == "scan_pilot" for e in records):
        raise ValueError("not a pilot log")
    isolate(root)
    from app.main import create_app
    from app.models import Correction, AuditLog, FileRecord
    from app.db import session_factory
    from app.tasks.scan_pilot import HEADERS, COLUMNS
    from sqlalchemy import select

    answers = inputs.parent / "answers"
    with (answers / "index.csv").open(encoding="utf-8-sig") as f:
        clean = {r["案例"] for r in csv.DictReader(f) if r["场景代码"] == "CLEAN"}
    truth = {
        r["case_id"]: r["fields"]
        for r in read_jsonl(answers / "documents.jsonl")
        if r["doc_type"] == "PO"
    }
    app = create_app()
    actor = {"X-User": "scripted-review"}
    count = 0
    seal = digest(obs.read_bytes())
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c,
    ):
        with (root / "reviews.jsonl").open("x") as log:
            for entry in records:
                case = entry["case"]
                if case not in clean or entry["file_status"] != "pending_verification":
                    continue
                cells = entry["scan"]["cells"]
                changed = {
                    k: dict(old=cell["value"], new=truth[case][k], bbox=cell["bbox"])
                    for k, cell in cells.items()
                    if not equal(k, cell["value"], truth[case][k])
                }
                if not changed:
                    continue
                run = entry["run"]
                fid = run["file_id"]
                api = "/api/v1/review/" + fid
                url = "/api/v1/studio/runs/" + run["run_id"]
                before = (await c.get(url)).raise_for_status().json()
                assert before["s5_review"]["status"] == "pending_verification"
                assert before["s4"]["input_sha256"] == entry["scan"]["input_sha256"]
                assert (
                    run["transaction_id"] == before["transaction_id"] and before["file_id"] == fid
                )
                async with session_factory()() as s:
                    previous = deepcopy((await s.get(FileRecord, fid)).result)
                assert (
                    digest(json.dumps(previous, sort_keys=True).encode()) == entry["result_sha256"]
                )
                edits = [
                    dict(field=name, value=changed[k]["new"], page=1, bbox=changed[k]["bbox"])
                    for name, k in HEADERS.items()
                    if k in changed
                ]
                rows = deepcopy(previous["Line Items"])
                for i, row in enumerate(rows):
                    for name, column in COLUMNS.items():
                        key = f"lines[{i}].{column}"
                        if key in changed:
                            row[name] = changed[key]["new"]
                            row.get("$cells", {}).pop(name, None)
                if rows != previous["Line Items"]:
                    edits.append(dict(field="Line Items", rows=rows))
                if not edits:
                    raise ValueError("unmapped correction")
                lock = (await c.post(api + "/lock", headers=actor)).raise_for_status().json()
                other = await c.post(api + "/lock", headers={"X-User": "second-reviewer"})
                assert other.status_code == 409
                patched = (
                    (await c.patch(api + "/fields", headers=actor, json={"edits": edits}))
                    .raise_for_status()
                    .json()
                )
                stale = (await c.get(url)).raise_for_status().json()
                assert "s4" not in stale and stale["s5_review"]["revision"] == 1
                async with session_factory()() as s:
                    updated = (await s.get(FileRecord, fid)).result
                    for name, k in HEADERS.items():
                        assert equal(k, updated[name]["$value"], truth[case][k])
                    for i, row in enumerate(updated["Line Items"]):
                        for name, column in COLUMNS.items():
                            k = f"lines[{i}].{column}"
                            assert equal(k, row[name], truth[case][k])
                    assert len(updated["Line Items"]) == sum(
                        k.endswith(".sku") for k in truth[case]
                    )
                (
                    await c.post(
                        api + "/confirm",
                        headers=actor,
                        json={"comment": "scripted synthetic verification"},
                    )
                ).raise_for_status()
                after = (await c.get(url)).raise_for_status().json()
                assert (
                    "s4" not in after
                    and after["s5_review"]["status"] == "passed"
                    and after["transaction_status"] == "completed"
                )
                duplicate = await c.post(api + "/confirm", headers=actor, json={})
                assert duplicate.status_code == 400
                async with session_factory()() as s:
                    f = await s.get(FileRecord, fid)
                    changes = (
                        await s.scalars(select(Correction).where(Correction.file_id == fid))
                    ).all()
                    events = [
                        r
                        for r in (
                            await s.scalars(
                                select(AuditLog).where(AuditLog.action == "review.passed")
                            )
                        ).all()
                        if r.detail.get("file_id") == fid
                    ]
                    assert (
                        f.locked_by is None
                        and len(events) == 1
                        and len(changes) == len(edits) == after["s5_review"]["corrections"]
                    )
                    out = dict(
                        case=case,
                        name=entry["name"],
                        run_id=run["run_id"],
                        file_id=fid,
                        transaction_id=run["transaction_id"],
                        input_sha256=entry["scan"]["input_sha256"],
                        predictions_sha256=seal,
                        changed=changed,
                        before=before["s5_review"],
                        lock=lock,
                        conflict_http=other.status_code,
                        patched=patched,
                        corrections=[
                            dict(
                                id=r.id,
                                field=r.field,
                                old=r.old_value,
                                new=r.new_value,
                                time=r.created_at.isoformat(),
                            )
                            for r in changes
                        ],
                        after=after["s5_review"],
                        transaction=after["transaction_status"],
                        audit_id=events[0].id,
                        verified_at=f.verified_at.isoformat(),
                        verified_by=f.verified_by,
                        duplicate_http=duplicate.status_code,
                        result_sha256=digest(json.dumps(f.result, sort_keys=True).encode()),
                        old_observation_hidden=True,
                    )
                    print(json.dumps(out, ensure_ascii=False), file=log, flush=True)
                    count += 1
    if not count:
        raise ValueError("no eligible OCR errors")
    print(count, "scripted corrections confirmed")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("inputs", type=Path)
    p.add_argument("root", type=Path)
    a = p.parse_args()
    asyncio.run(review(a.inputs.resolve(), a.root.resolve()))
