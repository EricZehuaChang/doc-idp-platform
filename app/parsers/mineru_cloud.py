"""Opt-in MinerU precision API. One local file per batch, no public IDP file URL."""
import json
import re
import time
import zipfile
import zlib
from io import BytesIO
from pathlib import Path, PurePosixPath

import httpx

from app.config import get_settings
from app.parsers.base import UDR, Block, Page, ParserUnavailable
from app.plugins.registry import registry

NAME = "mineru-cloud"
API = "https://mineru.net/api/v4"
_UPLOAD = {"mineru.oss-cn-shanghai.aliyuncs.com", "oss-mineru.openxlab.org.cn"}
_DOWNLOAD = _UPLOAD | {"cdn-mineru.openxlab.org.cn"}
_MIB = 1024 * 1024
_ERRORS = {
    "A0202": "Token 无效，请检查租户密钥",
    "A0211": "Token 已过期，请重新配置",
    "-60005": "文件超过大小限制",
    "-60006": "文件超过页数限制",
    "-60009": "队列已满，请稍后再试",
    "-60018": "每日解析任务已达上限，请明天再试",
    "401": "Token 无效或已过期",
    "403": "访问被拒绝，请检查权限",
    "429": "请求过于频繁，请稍后再试",
}


def _file_url(raw: str, trusted: set[str]) -> httpx.URL:
    url = httpx.URL(raw)
    if (url.scheme != "https" or url.host not in trusted or url.port is not None
            or url.userinfo or url.fragment):
        raise ParserUnavailable("MinerU 返回的文件地址不受信任")
    return url


def _request(transport: httpx.BaseTransport, request: httpx.Request, deadline: float,
             limit: int = _MIB) -> BytesIO:
    # Use the transport directly: Client.send logs signed URLs at INFO. No
    # redirects or shared cookies; only the two API calls carry authorization.
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ParserUnavailable("MinerU 解析超时")
    request.extensions["timeout"] = httpx.Timeout(min(60, remaining)).as_dict()
    response = transport.handle_request(request)
    try:
        if not response.is_success:
            code = str(response.status_code)
            raise ParserUnavailable("MinerU " + _ERRORS.get(code, f"HTTP {code}"))
        buf = BytesIO()
        for chunk in response.iter_bytes():
            if time.monotonic() >= deadline:
                raise ParserUnavailable("MinerU 解析超时")
            if buf.tell() + len(chunk) > limit:
                raise ParserUnavailable("MinerU 返回文件过大")
            buf.write(chunk)
        buf.seek(0)
        return buf
    finally:
        response.close()


def _api(transport: httpx.BaseTransport, path: str, token: str, deadline: float,
         body: dict | None = None) -> dict:
    request = httpx.Request("POST" if body else "GET", API + path, json=body,
                            headers={"Authorization": f"Bearer {token}"})
    result = json.load(_request(transport, request, deadline))
    if result["code"] != 0:
        raise ParserUnavailable("MinerU " + _ERRORS.get(str(result["code"]), "请求失败"))
    return result["data"]


def _poll(transport: httpx.BaseTransport, batch: str, token: str, deadline: float) -> httpx.URL:
    while True:
        data = _api(transport, "/extract-results/batch/" + batch, token, deadline)
        if data["batch_id"] != batch:
            raise ParserUnavailable("MinerU 返回的批次不匹配")
        item, = data["extract_result"]
        state = item["state"]
        if state == "done":
            return _file_url(item["full_zip_url"], _DOWNLOAD)
        if state == "failed":
            raise ParserUnavailable("MinerU " + _ERRORS.get(str(item.get("err_code")), "解析失败"))
        if state not in ("waiting-file", "pending", "running", "converting"):
            raise ParserUnavailable("MinerU 返回未知任务状态")
        time.sleep(3)


def _pages(path: Path) -> int:
    if not 0 < path.stat().st_size <= 200 * _MIB:
        raise ParserUnavailable("MinerU 文件为空或超过 200 MB")
    if path.suffix.lower() in {".jpg", ".jpeg", ".png"}:
        with path.open("rb") as f:
            header = f.read(8)
        if not header.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")):
            raise ParserUnavailable("MinerU 图片格式无效")
        return 1
    if path.suffix.lower() != ".pdf":
        raise ParserUnavailable("MinerU 解析器支持 PDF、JPG 和 PNG")
    from pypdf import PdfReader
    from pypdf.errors import PyPdfError
    try:
        with path.open("rb") as f:
            count = len(PdfReader(f).pages)
    except PyPdfError:
        raise ParserUnavailable("MinerU 无法读取 PDF，请检查文件或移除密码") from None
    if not 1 <= count <= 200:
        raise ParserUnavailable("MinerU 单份 PDF 支持 1–200 页，请先拆分")
    return count


def _block(item: dict) -> Block | None:
    kind = item["type"]
    text = item.get("text") or item.get("code_body") or ""
    if kind == "table":
        text = "\n".join([*item.get("table_caption", []), item.get("table_body") or text,
                          *item.get("table_footnote", [])])
    elif kind == "image":
        text = "\n".join([*item.get("image_caption", []), *item.get("image_footnote", [])])
    elif kind == "list":
        text = "\n".join(item.get("list_items", [])) or text
    if not text.strip():
        return None
    box = item.get("bbox")
    if not (isinstance(box, list) and len(box) == 4
            and all(type(n) in (int, float) and 0 <= n <= 1000 for n in box)
            and box[0] < box[2] and box[1] < box[3]):
        box = None
    return Block(type=kind, text=text, bbox=box)


def _unpack(buf: BytesIO, count: int) -> UDR:
    # Never extract paths or read embedded originals/images. Keep the complete
    # Markdown for extraction and page-level evidence for splitting and review.
    with zipfile.ZipFile(buf) as archive:
        md, = [i for i in archive.infolist() if PurePosixPath(i.filename).name == "full.md"]
        lists = [i for i in archive.infolist()
                 if PurePosixPath(i.filename).name == "content_list.json"
                 or i.filename.endswith("_content_list.json")]
        if md.file_size > 12 * _MIB or any(i.file_size > 32 * _MIB for i in lists):
            raise ParserUnavailable("MinerU 解析内容过大")
        markdown = archive.read(md).decode("utf-8-sig")
        if not markdown.strip():
            raise ParserUnavailable("MinerU 未返回正文")
        if not lists and count == 1:
            return UDR(parser=NAME, full_markdown=markdown, pages=[
                Page(page_no=1, markdown=markdown, blocks=[Block(text=markdown)])])
        content, = lists
        items = json.loads(archive.read(content))
        if not isinstance(items, list):
            raise ParserUnavailable("MinerU 分页列表无效")
        # Blank pages can be absent from the content list. Only accept gaps
        # when the layout confirms that the missing pages really are empty.
        missing = set(range(count)) - {item["page_idx"] for item in items}
        if count > 1 and missing:
            layouts = [i for i in archive.infolist() if PurePosixPath(i.filename).name == "layout.json"]
            if len(layouts) == 1 and layouts[0].file_size <= 32 * _MIB:
                layout = json.loads(archive.read(layouts[0]))
                for p in layout.get("pdf_info", layout.get("pages", [])):
                    if p.get("para_blocks", p.get("blocks")) == []:
                        missing.discard(p["page_idx"])
            if missing:
                raise ParserUnavailable("MinerU 缺少分页内容")
    # MinerU content_list uses normalized coordinates and zero-based page_idx.
    pages = [Page(page_no=n + 1, width=1000, height=1000) for n in range(count)]
    for item in items:
        index = item["page_idx"]
        if type(index) is not int or not 0 <= index < count:
            raise ParserUnavailable("MinerU 页码与原件不符")
        if block := _block(item):
            pages[index].blocks.append(block)
    for page in pages:
        page.markdown = "\n\n".join(b.text for b in page.blocks)
    if count == 1:
        pages[0].markdown = markdown
    elif not any(p.blocks for p in pages):
        raise ParserUnavailable("MinerU 缺少分页内容")
    return UDR(parser=NAME, pages=pages, full_markdown=markdown)


@registry.register("parser", NAME)
class MinerUCloudParser:
    def __init__(self, base_url: str = API, api_key_env: str | None = None):
        if base_url != API or api_key_env:
            raise ParserUnavailable("MinerU 仅支持官方地址和租户 Token")

    def check_connection(self) -> None:
        """Validate the token by requesting one upload slot. No file is sent."""
        self._run(None)

    def parse(self, path: str) -> UDR:
        result = self._run(Path(path))
        assert result is not None
        return result

    def _run(self, path: Path | None) -> UDR | None:
        from app.extraction import byok
        from app.tenancy import current_tenant

        if get_settings().deploy_tier == "air_gapped":
            raise ParserUnavailable("离线部署禁止调用 MinerU 云解析")
        token = byok.get(current_tenant(), NAME)
        if not token:
            raise ParserUnavailable("请先在设置 → 模型通道与密钥中配置 mineru-cloud 的 Token")
        try:
            count = _pages(path) if path else 0
            suffix = path.suffix.lower() if path else ".pdf"
            deadline = time.monotonic() + (300 if path else 30)
            with httpx.HTTPTransport() as transport:
                slot = _api(transport, "/file-urls/batch", token, deadline, {
                    "files": [{"name": "document" + suffix}], "model_version": "vlm"})
                batch = slot["batch_id"]
                if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", batch):
                    raise ParserUnavailable("MinerU 返回无效批次")
                raw, = slot["file_urls"]
                url = _file_url(raw, _UPLOAD)
                if path is None:
                    return None
                with path.open("rb") as source:
                    _request(transport, httpx.Request("PUT", url, content=source), deadline)
                url = _poll(transport, batch, token, deadline)
                buf = _request(transport, httpx.Request("GET", url), deadline, 200 * _MIB)
            return _unpack(buf, count)
        except (httpx.HTTPError, OSError):
            raise ParserUnavailable("MinerU 文件传输失败或超时") from None
        except ParserUnavailable:
            raise
        except (ValueError, KeyError, TypeError, AttributeError, RuntimeError, zlib.error,
                httpx.InvalidURL, zipfile.BadZipFile):
            raise ParserUnavailable("MinerU 文件或解析结果格式异常") from None
