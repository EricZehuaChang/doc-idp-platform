"""VLM parser (2026-08-27): page raster -> multimodal model -> Markdown.

Mocked, because the point under test is the contract with the provider (which
model, which URL, image parts actually attached) and the UDR it builds — not
the model's transcription quality, which was measured live and recorded in
configs/parsers.yaml.
"""
import httpx
import pytest
import respx

from app.parsers.base import ParserUnavailable
from app.parsers.router import _make


@pytest.fixture
def page_file(tmp_path):
    from PIL import Image
    p = tmp_path / "one.png"
    Image.new("RGB", (200, 120), "white").save(p)
    return str(p)


def _reply(text: str):
    return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})


@respx.mock
def test_sends_the_image_to_the_configured_model_and_builds_udr(page_file, monkeypatch):
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")
    route = respx.post(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    ).mock(return_value=_reply("```markdown\n# 标题\n正文\n```"))

    udr = _make("vlm-qwen").parse(page_file)

    assert route.called
    body = route.calls[0].request.read().decode()
    import json as _json
    sent = _json.loads(body)
    assert sent["model"] == "qwen3-vl-plus"            # from providers.yaml
    parts = sent["messages"][0]["content"]
    assert parts[0]["type"] == "text"
    assert parts[1]["type"] == "image_url"
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert route.calls[0].request.headers["authorization"] == "Bearer sk-test"

    # fences stripped, UDR shaped, provenance names the channel
    assert udr.full_markdown == "# 标题\n正文"
    assert udr.parser == "vlm:vision-qwen"
    assert len(udr.pages) == 1
    # a chat model returns text, not geometry — callers must not expect bbox
    assert udr.pages[0].blocks[0].bbox is None


@respx.mock
def test_design_prompt_is_opt_in_on_the_same_qwen_channel(page_file, monkeypatch):
    import json

    from app.config import load_parsers
    from app.parsers.vlm_ocr import _PROMPT

    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")
    route = respx.post(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    ).mock(return_value=_reply("正文"))
    cfg = load_parsers()["parsers"]["vlm-qwen-design"]
    assert cfg.type == "cloud_vlm" and cfg.provider == "vision-qwen"
    assert "版权" in cfg.ocr_prompt and "使用说明" in cfg.ocr_prompt

    _make("vlm-qwen-design").parse(page_file)
    _make("vlm-qwen").parse(page_file)
    design, normal = [json.loads(call.request.read()) for call in route.calls]
    assert design["model"] == normal["model"]
    image, prompt = design["messages"][0]["content"]
    assert image["type"] == "image_url"
    assert prompt == {"type": "text", "text": cfg.ocr_prompt}
    assert normal["messages"][0]["content"] == [{"type": "text", "text": _PROMPT}, image]


@respx.mock
def test_each_parser_name_drives_its_own_configured_channel(page_file, monkeypatch):
    """The three names are one class; the model behind each comes from config."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-ds")
    monkeypatch.setenv("ZHIPU_API_KEY", "sk-glm")
    ds = respx.post("https://api.deepseek.com/v1/chat/completions").mock(
        return_value=_reply("ds"))
    glm = respx.post("https://open.bigmodel.cn/api/paas/v4/chat/completions").mock(
        return_value=_reply("glm"))

    assert _make("vlm-deepseek").parse(page_file).full_markdown == "ds"
    assert _make("vlm-glm").parse(page_file).full_markdown == "glm"
    import json as _json
    assert _json.loads(ds.calls[0].request.read())["model"] == "deepseek-v4-flash-vision-exp"
    assert _json.loads(glm.calls[0].request.read())["model"] == "glm-5.3-flash"


def test_missing_key_is_retryable_not_a_bad_document(page_file, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    with pytest.raises(ParserUnavailable):
        _make("vlm-qwen").parse(page_file)


@respx.mock
def test_long_document_truncation_is_recorded_not_silent(tmp_path, monkeypatch):
    """A partial read must not look like a short document downstream."""
    monkeypatch.setenv("DASHSCOPE_API_KEY", "sk-test")
    respx.post(
        "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
    ).mock(return_value=_reply("p"))

    import app.parsers.vlm_ocr as vlm

    class _Img:
        def save(self, buf, **kw):
            buf.write(b"x")

    class _P:
        def __init__(self, n):
            self.page_no, self.image, self.width, self.height = n, _Img(), 10.0, 10.0

    monkeypatch.setattr("app.detectors.render.rasterize",
                        lambda path: ([_P(i + 1) for i in range(57)], 57))

    udr = _make("vlm-qwen").parse(str(tmp_path / "any.pdf"))
    assert len(udr.pages) == vlm._MAX_PAGES
    assert udr.parser == f"vlm:vision-qwen(truncated {vlm._MAX_PAGES}/57)"


@respx.mock
async def test_dry_run_uses_the_parser_the_skill_pins(tmp_path, monkeypatch):
    """Dry-run is where a parser gets evaluated. Auto-routing regardless made
    that evaluation meaningless — pinning vlm-glm and getting pdfplumber back."""
    monkeypatch.setenv("IDP_DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path}/t.db")
    monkeypatch.setenv("IDP_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ZHIPU_API_KEY", "sk-glm")
    import app.config as config
    import app.db as db
    config.get_settings.cache_clear()
    db._engine = None
    db._session_factory = None

    from httpx import ASGITransport, AsyncClient

    from app.main import create_app
    from app.skillengine.schema import FieldSpec, SkillPackage

    respx.post("https://open.bigmodel.cn/api/paas/v4/chat/completions").mock(
        return_value=_reply("发票号 INV-FROM-VLM"))
    respx.post("https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions").mock(
        return_value=httpx.Response(200, json={"choices": [{"message": {
            "content": '{"invoice_no": "INV-FROM-VLM"}'}}], "usage": {}}))

    from PIL import Image
    sample = tmp_path / "s.png"
    Image.new("RGB", (200, 120), "white").save(sample)

    pkg = SkillPackage(skill_code="pin", name="pin", parser="vlm-glm",
                       fields=[FieldSpec(name="invoice_no")])
    app = create_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app),
                               base_url="http://test") as c:
            r = await c.post("/api/v1/skills/dry-run",
                             files={"file": ("s.png", sample.read_bytes(), "image/png")},
                             data={"package": pkg.model_dump_json(), "providers": "qwen"})
    assert r.status_code == 200, r.text
    # the VLM parser was the one that produced the text the model then read
    assert respx.calls.call_count >= 2
    assert any("bigmodel.cn" in str(call.request.url) for call in respx.calls)
