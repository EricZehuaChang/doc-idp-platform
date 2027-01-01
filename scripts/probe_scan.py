"""Exercise real local OCR via Studio in a fresh database. No fixture extractor or answer access."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from pathlib import Path
from unittest.mock import patch

from httpx import ASGITransport, AsyncClient

from scripts.probe_studio_po import build_register, sample_key
from scripts.read_po_scans import CONDITIONS, render
from app.verification.scan import digest


def isolate(root: Path, *, authenticated=False):
    os.environ.update(
        IDP_DATABASE_URL=f"sqlite+aiosqlite:///{root}/test.db",
        IDP_DATA_DIR=str(root),
        IDP_STORAGE_BACKEND="local",
        IDP_AUTH_MODE="on" if authenticated else "off",
        IDP_ADMIN_PASSWORD="",
        IDP_DEPLOY_TIER="lite",
        IDP_QUEUE_BACKEND="inprocess",
        IDP_DEFAULT_TENANT="default",
    )
    if authenticated:
        os.environ.pop("IDP_SECRET_KEY", None)
    from app.config import get_settings

    cfg = get_settings()
    if (cfg.database_url != os.environ["IDP_DATABASE_URL"] or cfg.data_dir != root
        or cfg.auth_mode != os.environ["IDP_AUTH_MODE"] or cfg.admin_password):
        raise RuntimeError("isolation error")
    return cfg


def prepare(inputs, model, root, tasks):
    from app.verification.ledger import read_bundle
    from app.verification.scan_risk import ScanModel

    reg = build_register(inputs, [r["case_id"] for r in tasks])
    params = ScanModel.model_validate_json(model.read_bytes())
    files = read_bundle(inputs)
    config = json.loads(files["policy.json"])
    layouts = {}
    pinned = {}
    jobs = []
    (root / "png").mkdir()
    for t in tasks:
        k = t["case_id"]
        original = reg[sample_key(k)]
        pdf = (inputs / "pdf" / (k + "-PO.pdf")).read_bytes()
        if digest(pdf) != original["sha256"]:
            raise ValueError("source changed")
        for cond in CONDITIONS:
            image = render(pdf, cond)
            name = k + "-" + cond + ".png"
            (root / "png" / name).write_bytes(image)
            sid = sample_key(name)
            layouts[sid] = t["documents"]["PO"]["layout"]
            # Other transformations of this input cannot count as duplicate submissions.
            pinned[sid] = dict(original, sha256=digest(image), partition=t["split"] + "/" + cond)
            jobs.append(
                dict(
                    case=k, condition=cond, name=name, sample_id=sid, pdf_sha256=original["sha256"]
                )
            )
    config.update(
        studio_scan=params.model_dump(mode="json"), layouts=layouts, studio_register=pinned
    )
    files["policy.json"] = json.dumps(config, ensure_ascii=False, sort_keys=True)
    (root / "scan-policy.json").write_text(files["policy.json"])
    return files, jobs


async def run(inputs, model, root, split, limit):
    root.mkdir(exist_ok=False)
    cfg = isolate(root)
    from app.db import session_factory
    from app.main import create_app
    from app.models import Skill, SkillVersion, StudioSample, FileRecord
    from app.skillengine.studio import package_from_yaml
    from app.storage import get_storage
    from app.tasks import runner
    from app.tasks.s4_observation import publish_snapshot

    tasks = [
        j
        for j in map(
            json.loads, (inputs / "tasks.jsonl").read_text(encoding="utf-8-sig").splitlines()
        )
        if j["split"] == split
    ][:limit]
    files, jobs = prepare(inputs, model, root, tasks)
    pkg = package_from_yaml(Path("configs/purchase_order_s4.yaml").read_text())
    code = pkg.skill_code
    app = create_app()
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c,
    ):
        pin = publish_snapshot("default", files)
        cfg.s4_studio_snapshots = {}
        cfg.s5_scan_snapshots = {"default": {f"{code}@1": pin}}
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
            for i, job in enumerate(jobs):
                name, sid = job["name"], job["sample_id"]
                raw = (root / "png" / name).read_bytes()
                key = get_storage().put_bytes("samples/" + name, raw)
                async with session_factory()() as s:
                    s.add(
                        StudioSample(
                            id=sid,
                            tenant_id="default",
                            file_name=name,
                            storage_key=key,
                            uploader_id="demo",
                            skill_code=code,
                        )
                    )
                    await s.commit()
                queue = []
                with patch.object(runner, "submit", queue.append):
                    response = await c.post(url, json={"skill_code": code, "sample_ids": [sid]})
                if response.status_code >= 400:
                    raise ValueError(response.text)
                row = response.json()["runs"][0]
                await runner.process_transaction(queue[0])
                detail_url = url + "/" + row["run_id"]
                d = (await c.get(detail_url)).raise_for_status().json()
                async with session_factory()() as s:
                    f = await s.get(FileRecord, d["file_id"])
                    if not f.result:
                        raise RuntimeError((name, f.status, f.error))
                    scan = f.document_meta["s5_reading"]
                    assert d["s4"]["s5"]["attempts"] and scan["input_sha256"] == digest(raw)
                    assert d["s4"]["snapshot"] == pin and d["s4"]["mode"] == "scan_pilot"
                    expected = (
                        "pending_verification"
                        if d["s4"]["s5"]["final_route"] == "manual"
                        else "completed"
                    )
                    assert f.status == d["transaction_status"] == expected
                    entry = dict(
                        **job,
                        split=split,
                        scan=scan,
                        file_status=f.status,
                        result_sha256=digest(json.dumps(f.result, sort_keys=True).encode()),
                        run={k: v for k, v in d.items() if k != "created_by"},
                    )
                if i == 0:
                    entry["other_tenant_http"] = (
                        await c.get(detail_url, headers={"X-Tenant-Id": "unrelated"})
                    ).status_code
                    assert entry["other_tenant_http"] == 404
                print(json.dumps(entry, ensure_ascii=False, allow_nan=False), file=log, flush=True)
    print("Finished", len(jobs), "Studio scans")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("inputs", "model", "root"):
        p.add_argument(name, type=Path)
    p.add_argument("--split", choices=["dev", "calibration", "test"], default="test")
    p.add_argument("--limit", type=int)
    a = p.parse_args()
    asyncio.run(run(a.inputs.resolve(), a.model.resolve(), a.root.resolve(), a.split, a.limit))
