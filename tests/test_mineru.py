"""MinerU v4 boundary tests. No real files, accounts, or network requests."""
import asyncio
import json
import logging
from io import BytesIO
from zipfile import ZipFile

import httpx
import pytest
from pypdf import PdfWriter

from app.parsers.base import ParserUnavailable
from app.parsers.router import parse_document
from tests.test_wp5_fast_and_playground import _boot

NAME = "mineru-cloud"
KEY = f"/api/v1/settings/providers/{NAME}"
UPLOAD = "https://mineru.oss-cn-shanghai.aliyuncs.com/api-upload/file?Signature=upload-secret"
RESULT = "https://cdn-mineru.openxlab.org.cn/pdf/file.zip?Signature=download-secret"
FULL = "# 发票\n\n<table><tr><td>99</td></tr></table>\n"


def pdf(count=2):
    buf = BytesIO()
    writer = PdfWriter()
    for _ in range(count):
        writer.add_blank_page(width=600, height=800)
    writer.write(buf)
    return buf.getvalue()


def result_zip(items=None):
    buf = BytesIO()
    with ZipFile(buf, "w") as archive:
        archive.writestr("result/full.md", FULL)
        archive.writestr("result/file_content_list.json", json.dumps(items if items is not None else [
            {"page_idx": 0, "type": "text", "text": "发票", "bbox": [5, 6, 75, 80]},
            {"page_idx": 1, "type": "table", "table_body": FULL.splitlines()[2]}]))
    return buf.getvalue()


def ok(**data):
    return httpx.Response(200, json={"code": 0, "data": data})


@pytest.fixture
def cloud(monkeypatch):
    from app.extraction import byok

    monkeypatch.setattr(byok, "_cache", {})
    monkeypatch.setattr(byok, "_warmed", set())
    calls = []

    def handle(self, request):
        calls.append(request)
        if request.url.host == "mineru.net":
            assert request.headers["authorization"] == "Bearer account-secret"
            if request.method == "POST":
                assert request.url.path == "/api/v4/file-urls/batch"
                assert json.loads(request.read()) == {
                    "files": [{"name": "document.pdf"}], "model_version": "vlm"}
                return ok(batch_id="batch-1", file_urls=[UPLOAD])
            assert request.url.path == "/api/v4/extract-results/batch/batch-1"
            return ok(batch_id="batch-1", extract_result=[{"state": "done", "full_zip_url": RESULT}])
        assert "authorization" not in request.headers
        if request.method == "PUT":
            assert str(request.url) == UPLOAD and "content-type" not in request.headers
            assert request.read().startswith(b"%PDF")
            return httpx.Response(200)
        assert str(request.url) == RESULT
        return httpx.Response(200, content=result_zip())

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    return calls


async def test_tenant_token_to_published_markdown_skill(tmp_path, monkeypatch, cloud, caplog):
    caplog.set_level(logging.INFO)
    async for client, db in _boot(tmp_path, monkeypatch):
        options = (await client.get("/api/v1/skills/model-options")).json()
        assert NAME in {p["name"] for p in options["parsers"]}
        assert NAME not in {p["name"] for p in options["providers"]}
        assert (await client.put(KEY + "/key", json={"api_key": "account-secret"})).status_code == 200
        assert (await client.post(KEY + "/test")).status_code == 200
        assert len(cloud) == 1  # connection test requests an upload slot only
        for tenant in ("default", "other"):
            r = await client.get("/api/v1/settings/providers", headers={"X-Tenant-Id": tenant})
            row = next(p for p in r.json()["providers"] if p["name"] == NAME)
            assert row["byok_set"] == (tenant == "default")
            assert "account-secret" not in r.text and "upload-secret" not in r.text
        from app.extraction import byok
        byok._cache.clear()  # emulate a different worker with a cold cache
        byok._warmed.clear()
        draft = await client.post("/api/v1/skills/templates/mineru_markdown/import")
        assert draft.status_code == 201, draft.text
        code = draft.json()["skill_code"]
        assert (await client.post(f"/api/v1/skills/{code}/versions/1/publish")).status_code == 200
        uploaded = await client.post("/api/v1/process", files={"files": ("private.pdf", pdf())},
                                     data={"skill_code": code})
        assert uploaded.status_code == 202, uploaded.text
        for _ in range(100):
            status = (await client.get("/api/v1/status/" + uploaded.json()["transaction_id"])).json()
            if status["status"] in {"completed", "error"}:
                break
            await asyncio.sleep(0.05)
        assert status["status"] == "completed", status
        f = status["files"][0]
        assert f["markdown"] == FULL and f["page_count"] == 2
        assert f["input_tokens"] == f["output_tokens"] == 0
        assert f["layout"]["parser"] == NAME
        assert f["layout"]["regions"][1]["page"] == 2
        assert f["layout"]["regions"][1]["type"] == "table"
        assert len(cloud) == 5
        assert (await client.delete(KEY + "/key")).status_code == 200
        assert (await client.post(KEY + "/test")).status_code == 502
        assert len(cloud) == 5
        for secret in ("account-secret", "upload-secret", "download-secret"):
            assert secret not in caplog.text


async def test_fast_pin_and_tenant_isolation(tmp_path, cloud):
    from app.extraction import byok
    from app.tasks.runner import _fast_parse
    from app.tenancy import as_tenant
    p = tmp_path / "a.pdf"
    p.write_bytes(pdf())
    byok._cache[("mine", NAME)] = "account-secret"
    with as_tenant("other"), pytest.raises(ParserUnavailable, match="Token"):
        parse_document(str(p), NAME)
    assert not cloud
    with as_tenant("mine"):
        udr, images, route = await _fast_parse(str(p), "mine", NAME)
    assert route == NAME and images is None
    assert udr.pages[0].blocks[0].bbox == [5, 6, 75, 80]
    assert udr.pages[1].markdown == FULL.splitlines()[2]


async def test_parser_token_is_not_a_tenant_wide_model_discount(tmp_path, monkeypatch, cloud):
    from app.billing.engine import is_byok_tenant
    from app.models import TenantSetting
    from sqlalchemy import select

    async for client, db in _boot(tmp_path, monkeypatch):
        await client.put(KEY + "/key", json={"api_key": "account-secret"})
        async with db.session_factory()() as s:
            row = (await s.execute(select(TenantSetting).where(
                TenantSetting.key == "byok"))).scalar_one()
            assert NAME in row.value and "account-secret" not in str(row.value)
            assert not await is_byok_tenant(s, "default")
        await client.put("/api/v1/settings/providers/qwen/key", json={"api_key": "model-key"})
        async with db.session_factory()() as s:
            assert await is_byok_tenant(s, "default")


async def test_editor_permissions_and_dry_run(tmp_path, monkeypatch, cloud):
    from app.extraction import byok
    from app.skillengine.catalog import get_template
    from tests.test_delete_task import _headers, _seed_user

    async for client, _ in _boot(tmp_path, monkeypatch, auth_on=True):
        admin = _headers(await _seed_user("owner@example.com", "admin"))
        viewer = _headers(await _seed_user("viewer@example.com", "viewer"))
        body = {"api_key": "account-secret"}
        assert (await client.put(KEY + "/key", headers=viewer, json=body)).status_code == 403
        assert (await client.post(KEY + "/test", headers=viewer)).status_code == 403
        invalid = await client.put(KEY + "/key", headers=admin, json={"api_key": "Bearer example"})
        assert invalid.status_code == 400
        assert (await client.put(KEY + "/key", headers=admin, json=body)).status_code == 200
        pkg = get_template("mineru_markdown").model_dump_json()
        byok._cache.clear()

        async def run(headers):
            return await client.post("/api/v1/skills/dry-run", data={"package": pkg},
                                     files={"file": ("test.pdf", pdf())}, headers=headers)

        assert (await run(viewer)).status_code == 403
        assert not cloud
        response = await run(admin)
        assert response.status_code == 200 and response.json()["runs"][0]["ok"], response.text
        assert len(cloud) == 4
        assert (await client.delete(KEY + "/key", headers=admin)).status_code == 200
        byok._cache[("default", NAME)] = "account-secret"  # stale worker
        response = await run(admin)
        assert response.status_code == 502 and "Token" in response.text
        assert len(cloud) == 4


@pytest.fixture
def sample(tmp_path, cloud):
    from app.extraction import byok
    byok._cache[("default", NAME)] = "account-secret"
    p = tmp_path / "sample.pdf"
    p.write_bytes(pdf())
    return p


def test_preflight_and_offline(sample, cloud, monkeypatch):
    from app.config import get_settings

    image = sample.with_suffix(".png")
    image.write_bytes(b"not an image")
    with pytest.raises(ParserUnavailable, match="格式"):
        parse_document(str(image), NAME)
    sample.write_bytes(pdf(201))
    with pytest.raises(ParserUnavailable, match="200"):
        parse_document(str(sample), NAME)
    monkeypatch.setattr(get_settings(), "deploy_tier", "air_gapped")
    with pytest.raises(ParserUnavailable, match="离线"):
        parse_document(str(sample), NAME)
    assert not cloud


@pytest.mark.parametrize("response, message", [
    (httpx.Response(429, text="signed-secret"), "频繁"),
    (httpx.Response(401, text="signed-secret"), "Token"),
    (httpx.Response(200, json={"code": -60018, "msg": "signed-secret"}), "每日"),
    (httpx.Response(200, json={"code": "A0211"}), "过期"),
    (ok(batch_id="b", file_urls=["https://127.0.0.1/signed-secret"]), "不受信任"),
    (ok(batch_id="b", file_urls=["https://mineru.oss-cn-shanghai.aliyuncs.com.evil.test/"]), "不受信任"),
    (ok(batch_id="../unsafe", file_urls=[UPLOAD]), "批次"),
    (httpx.Response(302, headers={"location": "https://example.org/"}), "302"),
])
def test_rejections_do_not_retry_or_leak(sample, monkeypatch, response, message):
    requests = []

    def respond(self, request):
        requests.append(request)
        return response

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", respond)
    with pytest.raises(ParserUnavailable, match=message) as err:
        parse_document(str(sample), NAME)
    assert "secret" not in str(err.value) and len(requests) == 1


def test_image_polling_and_download_guard(sample, monkeypatch):
    from PIL import Image
    from app.parsers import mineru_cloud
    image = sample.with_suffix(".png")
    Image.new("RGB", (15, 15)).save(image)
    responses = iter([
        ok(batch_id="one", file_urls=[UPLOAD]), httpx.Response(200),
        ok(batch_id="one", extract_result=[{"state": "running"}]),
        ok(batch_id="one", extract_result=[{"state": "done", "full_zip_url": RESULT}]),
        httpx.Response(200, content=result_zip([{"type": "text", "text": "发票", "page_idx": 0}])),
        ok(batch_id="two", file_urls=[UPLOAD]), httpx.Response(200),
        ok(batch_id="two", extract_result=[{"state": "done", "full_zip_url": "http://localhost/"}]),
    ])
    monkeypatch.setattr(mineru_cloud.time, "sleep", lambda _: None)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", lambda self, req: next(responses))
    assert parse_document(str(image), NAME).full_markdown == FULL
    with pytest.raises(ParserUnavailable, match="不受信任"):
        parse_document(str(image), NAME)


@pytest.mark.parametrize("body", [
    b"invalid zip",
    result_zip([{"page_idx": 2, "type": "text", "text": "overflow"}]),
    result_zip([{"page_idx": 0, "type": "text", "text": "only page one"}]),
], ids=["corrupt", "wrong-page", "incomplete"])
def test_reject_unusable_results(sample, monkeypatch, body):
    original = httpx.HTTPTransport.handle_request

    def reply(self, req):
        if str(req.url) == RESULT:
            return httpx.Response(200, content=body)
        return original(self, req)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", reply)
    with pytest.raises(ParserUnavailable):
        parse_document(str(sample), NAME)


async def test_studio_sample_avoids_default_ocr_and_generates_from_mineru(tmp_path, monkeypatch, cloud):
    from app.api.routes import studio as route
    from app.skillengine.schema import FieldSpec

    def fields(text, description, provider):
        assert text == FULL
        return {"fields": [FieldSpec(name="id")], "provider_used": "mock", "examples": {}}

    monkeypatch.setattr(route.studio, "generate_fields", fields)
    async for client, _ in _boot(tmp_path, monkeypatch):
        await client.put(KEY + "/key", json={"api_key": "account-secret"})
        sample = await client.post("/api/v1/studio/samples", files={"file": ("x.pdf", pdf())},
                                   data={"skill_code": "sample", "defer_parse": "true"})
        assert sample.status_code == 201 and not cloud
        assert sample.json()["parse_error"] is None and not sample.json()["pages"]
        result = await client.post("/api/v1/studio/generate-fields", json={
            "sample_id": sample.json()["id"], "parser": NAME})
        assert result.status_code == 200 and len(result.json()["pages"]) == 2
        assert len(cloud) == 4


def test_poll_timeout_no_second_submission(sample, monkeypatch, cloud):
    from types import SimpleNamespace
    from app.parsers import mineru_cloud

    clock = SimpleNamespace(now=0)
    clock.monotonic = lambda: clock.now
    clock.sleep = lambda seconds: setattr(clock, "now", clock.now + 301)
    monkeypatch.setattr(mineru_cloud, "time", clock)
    original = httpx.HTTPTransport.handle_request

    def pending(self, req):
        if req.method == "GET":
            return ok(batch_id="batch-1", extract_result=[{"state": "pending"}])
        return original(self, req)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", pending)
    with pytest.raises(ParserUnavailable, match="超时"):
        parse_document(str(sample), NAME)
    assert [req.method for req in cloud] == ["POST", "PUT"]


def test_confirmed_blank_page_preserved():
    from app.parsers.mineru_cloud import _unpack

    buf = BytesIO(result_zip([{"page_idx": 0, "type": "text", "text": "first"}]))
    with ZipFile(buf, "a") as archive:
        archive.writestr("layout.json", json.dumps({"pdf_info": [
            {"page_idx": 0, "para_blocks": [{}]}, {"page_idx": 1, "para_blocks": []}]}))
    udr = _unpack(buf, 2)
    assert [p.markdown for p in udr.pages] == ["first", ""]
