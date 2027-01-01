"""Single-operator loopback review of selected OCR lines, isolated IDP test records only."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel, EmailStr, Field, StrictBool, TypeAdapter
from sqlalchemy import select

from scripts import scan_desk_auth
from app.verification.scan import digest
from app.verification.scan_validation import decode, normalize


class Answer(BaseModel):
    index: int = Field(strict=True)
    choice: Literal["keep", "edit", "unknown"]
    value: str = Field(max_length=512)


class Submission(BaseModel):
    case: str
    reviewer: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,31}$")
    ack: StrictBool
    items: list[Answer]


def check(case, submission):
    if submission.case != case["case"] or not submission.ack:
        raise HTTPException(409, "请重新打开并确认本批次")
    if [i.index for i in submission.items] != [r["index"] for r in case["lines"]]:
        raise HTTPException(422, "请逐项核对")
    decisions = []
    for row, item in zip(case["lines"], submission.items, strict=True):
        old = row["text"]
        new = item.value
        if case.get("correction_only") and (
            item.choice != "edit" or normalize(new) == normalize(old)
        ):
            raise HTTPException(422, "请本人修改文字后再提交。若无需修改，直接关闭页面。")
        if (
            (item.choice == "keep" and (not old.strip() or new != old))
            or (
                item.choice == "edit"
                and (not new.strip() or new.strip() != new or new == old or not new.isprintable())
            )
            or (item.choice == "unknown" and new != "")
        ):
            raise HTTPException(422, "决定与输入不一致，请检查修改内容")
        decisions.append(dict(index=item.index, choice=item.choice, before=old, after=new or None))
    return decisions


def write_once(path, data):
    with NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf8") as temp:
        json.dump(data, temp, ensure_ascii=False, indent=2)
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name, path)


def read_case(folder):
    plan = (folder / "selection.json").read_bytes()
    conf = json.loads(plan)
    evidence = (folder / "ocr.json").read_bytes()
    if digest(evidence) != conf["ocr_sha256"]:
        raise ValueError("recognition results changed")
    name = conf["page"]
    if Path(name).name != name:
        raise ValueError("invalid page")
    page = json.loads(evidence)["pages"][name]
    raw = (folder / "input" / name).read_bytes()
    if digest(raw) != page["sha256"]:
        raise ValueError("source changed")
    im = decode(raw)
    lines = []
    for spec in conf["fields"]:
        i = spec["index"]
        if type(i) is not int or i < 0 or i in [r["index"] for r in lines]:
            raise ValueError("invalid line")
        row = page["first"][i]
        lines.append(dict(index=i, label=spec["label"], text=row["text"], bbox=row["bbox"]))
    if not lines:
        raise ValueError("no lines selected")
    case = dict(
        case=digest(plan),
        ocr_sha256=digest(evidence),
        source_sha256=page["sha256"],
        page=name,
        credit=conf["credit"],
        lines=lines,
    )
    if "correction_only" in conf:
        if type(conf["correction_only"]) is not bool or (
            conf["correction_only"] and len(lines) != 1
        ):
            raise ValueError("correction mode needs one line and a boolean flag")
        case["correction_only"] = conf["correction_only"]
    if "login_email" in conf:
        email = TypeAdapter(EmailStr).validate_python(conf["login_email"])
        if len(email) > 32:
            raise ValueError("local account exceeds review column length")
        case["login_email"] = email
    return case, im, raw


async def prepare(case, raw, owner=None):
    from app.db import session_factory
    from app.models import Transaction, FileRecord
    from app.storage import get_storage

    pending = "pending_verification"
    fid = case["case"][:32]
    async with session_factory()() as s:
        found = await s.get(FileRecord, fid)
        if found:
            if found.document_meta != {"scan_case": case["case"]}:
                raise RuntimeError("case mismatch")
            txn = await s.get(Transaction, found.transaction_id)
            if txn.purpose != "test" or txn.initiator_user_id != owner:
                raise RuntimeError("test owner mismatch")
            return fid
        txn = Transaction(
            tenant_id="default",
            skill_code="scan_lines",
            purpose="test",
            initiator_user_id=owner,
            status=pending,
            execution_snapshot={"package": {}},
        )
        s.add(txn)
        await s.flush()
        path = get_storage().put_bytes("files/" + fid + "/" + case["page"], raw)
        result = {f"line_{r['index']}": {"$value": r["text"]} for r in case["lines"]}
        s.add(
            FileRecord(
                id=fid,
                tenant_id="default",
                transaction_id=txn.id,
                file_name=case["page"],
                storage_path=path,
                page_count=1,
                status=pending,
                result=result,
                document_meta={"scan_case": case["case"]},
            )
        )
        await s.commit()
    return fid


async def reconcile(client, fid, request, headers=None):
    """Recover from interruption after any committed IDP endpoint, without duplicate edits."""
    from app.db import session_factory
    from app.models import FileRecord, Correction, AuditLog, Transaction

    url = "/api/v1/review/" + fid
    who = request["reviewer"]
    if request.get("account_id"):
        if not headers or "Authorization" not in headers:
            raise RuntimeError("authenticated session required")
    else:
        headers = {"X-User": who}
    values = {f"line_{d['index']}": d["after"] or d["before"] for d in request["decisions"]}
    edits = [
        dict(field=f"line_{d['index']}", value=d["after"])
        for d in request["decisions"]
        if d["choice"] == "edit"
    ]
    uncertain = any(d["choice"] == "unknown" for d in request["decisions"])
    verdict = "rejected" if uncertain else "passed"
    async with session_factory()() as s:
        pending = (await s.get(FileRecord, fid)).status == "pending_verification"
    if pending:
        (await client.post(url + "/lock", headers=headers)).raise_for_status()
        if edits:
            (
                await client.patch(url + "/fields", headers=headers, json={"edits": edits})
            ).raise_for_status()
        action = "/reject" if uncertain else "/confirm"
        (
            await client.post(url + action, headers=headers, json={"comment": request["case"]})
        ).raise_for_status()
    async with session_factory()() as s:
        f = await s.get(FileRecord, fid)
        txn = await s.get(Transaction, f.transaction_id)
        events = [
            e
            for e in await s.scalars(select(AuditLog).where(AuditLog.action == "review." + verdict))
            if e.detail.get("file_id") == fid
            and e.actor == who
            and e.detail.get("comment") == request["case"]
        ]
        changes = list(await s.scalars(select(Correction).where(Correction.file_id == fid)))
        expected = {
            (f"line_{d['index']}", d["before"], d["after"], who)
            for d in request["decisions"]
            if d["choice"] == "edit"
        }
        if (
            f.status != verdict
            or f.verified_by != who
            or txn.status != "completed"
            or txn.purpose != "test"
            or {k: v["$value"] for k, v in f.result.items()} != values
            or len(events) != 1
            or len(changes) != len(expected)
            or {(x.field, x.old_value, x.new_value, x.reviewer) for x in changes} != expected
        ):
            raise RuntimeError("IDP review readback mismatch")
        extra = {}
        if request.get("account_id"):
            patches = [
                event
                for event in await s.scalars(
                    select(AuditLog).where(
                        AuditLog.action == "review.fields_patched",
                        AuditLog.tenant_id == txn.tenant_id,
                    )
                )
                if event.detail.get("file_id") == fid
            ]
            if (
                txn.initiator_user_id != request["account_id"]
                or f.locked_by is not None
                or f.locked_at is not None
                or len(patches) != int(bool(edits))
                or any(
                    e.actor != who or set(e.detail["fields"]) != {x["field"] for x in edits}
                    for e in patches
                )
            ):
                raise RuntimeError("authenticated audit mismatch")
            extra["field_audit_ids"] = [e.id for e in patches]
        return dict(
            **extra,
            file_id=fid,
            transaction_id=txn.id,
            status=verdict,
            transaction_status=txn.status,
            purpose=txn.purpose,
            revision=f.result_revision,
            audit_id=events[0].id,
            correction_ids={c.field: c.id for c in changes},
            verified_by=who,
            verified_at_utc=f.verified_at.replace(tzinfo=timezone.utc).isoformat(),
        )


def desk(folder, root, port):
    from scripts.probe_scan import isolate

    case, im, raw = read_case(folder)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = root / "case.sha256"
    if not stamp.exists():
        if any(root.iterdir()):
            raise ValueError("use an empty, dedicated state directory")
        stamp.write_text(case["case"])
    if stamp.read_text() != case["case"]:
        raise ValueError("use a separate directory for each batch")
    email = case.get("login_email")
    isolate(root, authenticated=bool(email))
    from app.main import create_app

    record = root / "submission.json"
    receipt = root / "receipt.json"
    host = f"127.0.0.1:{port}"

    guard = asyncio.Lock()

    async def finish(client, fid, headers=None):
        req = json.loads(record.read_bytes())
        if req["case"] != case["case"]:
            raise RuntimeError("submission mismatch")
        if email and (req.get("account_id") != app.state.owner or req["reviewer"] != email):
            raise RuntimeError("unable to bind authenticated decision to this operator")
        verified = await reconcile(client, fid, req, headers)
        data = dict(**req, idp=verified, submission_sha256=digest(record.read_bytes()))
        write_once(receipt, data)
        return verified

    @asynccontextmanager
    async def lifespan(app):
        api = create_app()
        async with (
            api.router.lifespan_context(api),
            AsyncClient(transport=ASGITransport(app=api), base_url="http://test") as client,
        ):
            app.state.client = client
            app.state.owner = await scan_desk_auth.provision(root, host, email) if email else None
            app.state.fid = await prepare(case, raw, app.state.owner)
            if not email and record.exists() and not receipt.exists():
                await finish(client, app.state.fid)
            yield

    app = FastAPI(lifespan=lifespan, openapi_url=None)

    scan_desk_auth.add_routes(app, root, email)

    @app.middleware("http")
    async def restrict(request: Request, call_next):
        h = request.headers
        if h.get("host") != host or (
            request.method != "GET"
            and (h.get("origin") != "http://" + host or h.get("content-type") != "application/json")
        ):
            return Response(status_code=403)
        request.state.review_headers = None
        if email and request.url.path not in (
            "/",
            "/session",
            "/login",
            "/activate",
            "/favicon.ico",
        ):
            try:
                request.state.review_headers = await scan_desk_auth.authorize(request, email)
            except HTTPException as exc:
                return Response(status_code=exc.status_code, headers={"Cache-Control": "no-store"})
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' blob:; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'"
        )
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/", response_class=HTMLResponse)
    def page():
        return Path(__file__).with_suffix(".html").read_text(encoding="utf8")

    @app.get("/favicon.ico")
    def icon():
        return Response(status_code=204)

    @app.get("/case")
    def info():
        state = (
            json.loads(receipt.read_bytes())["idp"]["status"]
            if receipt.exists()
            else ("syncing" if record.exists() else "open")
        )
        return dict(**case, state=state)

    @app.get("/image/{index}")
    def region(index: int):
        crop = im
        if index != -1:
            row = next((r for r in case["lines"] if r["index"] == index), None)
            if row is None:
                raise HTTPException(404)
            x, y, u, v = row["bbox"]
            crop = im.crop(
                (max(0, x - 16), max(0, y - 10), min(im.width, u + 16), min(im.height, v + 10))
            )
        output = BytesIO()
        crop.save(output, format="PNG")
        return Response(content=output.getvalue(), media_type="image/png")

    @app.post("/submit")
    async def submit(body: Submission, request: Request):
        if bool(email) == bool(body.reviewer):
            raise HTTPException(422, "请使用当前登录身份" if email else "请填写复核人")
        decisions = check(case, body)
        async with guard:
            return await save(body, decisions, request.state.review_headers)

    async def save(body, decisions, headers):
        try:
            write_once(
                record,
                dict(
                    case=case["case"],
                    source_sha256=case["source_sha256"],
                    ocr_sha256=case["ocr_sha256"],
                    reviewer=email or body.reviewer,
                    **({"account_id": app.state.owner} if email else {}),
                    decisions=decisions,
                    ack=body.ack,
                    submitted_at=datetime.now(timezone.utc).isoformat(),
                ),
            )
        except FileExistsError:
            raise HTTPException(409, "本批已提交，请刷新查看")
        verified = await finish(app.state.client, app.state.fid, headers)
        return {"state": verified["status"]}

    @app.post("/resume")
    async def resume(request: Request):
        async with guard:
            if not email or not record.exists() or receipt.exists():
                raise HTTPException(409, "没有待回读的提交")
            verified = await finish(app.state.client, app.state.fid, request.state.review_headers)
            return {"state": verified["status"]}

    return app


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("state", type=Path)
    parser.add_argument("--port", type=int, default=18176)
    args = parser.parse_args()
    os.umask(0o077)
    uvicorn.run(
        desk(args.bundle.resolve(), args.state.resolve(), args.port),
        host="127.0.0.1",
        port=args.port,
        proxy_headers=False,
        access_log=False,
    )
