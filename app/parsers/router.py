"""Format normalization + auto routing (design v0.2 §4.3): electronic files go
to text-layer parsers, images/scans go to the tier default OCR parser. A skill
may pin a parser explicitly (skill package "parser" field) which wins over auto.
OFD three-level handling and multi-doc split land in M2.
"""
import logging
from pathlib import Path

from app.config import get_settings, load_parsers
from app.parsers import (  # noqa: F401  register plugins
    electronic, glm_ocr_cloud, mineru_cloud, monkeyocr_http, ofd, opendataloader,
    rapidocr_http, vlm_ocr)
from app.parsers.base import UDR, Parser, ParserUnavailable
from app.parsers.vlm_ocr import VlmOcrParser
from app.plugins.registry import registry

log = logging.getLogger("idp.parsers")

_OFFICE = {".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt"}
_IMAGES = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}

# Upload-surface whitelist: the single source of truth for GET /api/v1/formats
# and the browser upload page. Deliberately NARROWER than the routing sets
# above — every entry here was submitted end-to-end on 2026-08-18; the ones
# left out route fine but die downstream, and offering those in a file picker
# would hand the user a document that can only fail after the billing freeze:
#   .doc/.ppt  markitdown 0.1.7 ships no converter for them
#   .xls       its markitdown path needs xlrd, which is not a dependency
#   .bmp/.webp the lite-tier scan engine (GLM-OCR /layout_parsing) answers
#              HTTP 400 code 1214 "OCR 仅支持 PDF、JPG、PNG、JPEG", and the
#              RapidOCR fallback is not deployed
# Routing itself is left untouched on purpose: existing API integrations keep
# byte-identical behaviour. A deployment whose scan tier can read more formats
# (local vLLM GLM-OCR, or a reachable RapidOCR service) can widen this list.
UPLOAD_SUFFIXES = sorted({".pdf", ".ofd", ".docx", ".xlsx", ".pptx",
                          ".png", ".jpg", ".jpeg"})


def _make(name: str) -> Parser:
    cfg = load_parsers()["parsers"].get(name)
    kwargs = {}
    if cfg and cfg.type == "cloud_api":
        kwargs = {"base_url": cfg.base_url, "api_key_env": cfg.api_key_env}
    elif cfg and cfg.type == "cloud_vlm":
        kwargs = {"provider": cfg.provider or ""}
        if cfg.ocr_prompt:
            kwargs["prompt"] = cfg.ocr_prompt
    return registry.create("parser", name, **kwargs)


def default_scan_parser() -> str:
    tier = get_settings().deploy_tier
    return load_parsers()["default_parser"].get(tier, "glm-ocr-cloud")


def custom_scan_engine(name: str, channel: dict) -> Parser:
    """A console-registered recognition engine (2026-11-20) as a parser: the
    tenant custom channel `channel` (already resolved, key included) reads the
    page images with its own instruction. UDR.parser records it as
    "vlm:custom:<name>"."""
    return VlmOcrParser(provider=f"custom:{name}", channel=channel,
                        prompt=channel.get("ocr_prompt") or "")


def resolve_pin(pinned: str | None, tenant: str) -> tuple[str | None, Parser | None]:
    """Split a skill's `parser` value into (built-in pin, scan engine).

    A built-in parser name stays a pin (whole document through that parser,
    unchanged behaviour). A recognition engine registered from the console is
    NOT a pin: it replaces only the scan reader, so electronic PDFs keep their
    free text-layer parse and Office files keep markitdown — the engine reads
    what actually needs reading. The custom-channel cache must be warm for
    `tenant` (async callers warm it). Anything else is returned unchanged and
    fails in _make with the registry's own message, as before."""
    if not pinned or pinned in load_parsers()["parsers"]:
        return pinned, None
    from app.extraction import custom_providers
    channel = custom_providers.ocr_engine(tenant, pinned)
    if channel is None:
        return pinned, None
    return None, custom_scan_engine(pinned, channel)


def _scan_parse(path: str, engine: Parser | None = None) -> UDR:
    """Degradation chain (HA design v2.0 §2.5): the skill's recognition engine
    when it picked one, then the tier default OCR, RapidOCR CPU as last resort.
    Degradation is logged by the caller via UDR.parser so quality gates can
    see which engine produced the text."""
    if engine is not None:
        try:
            return engine.parse(path)
        except ParserUnavailable as e:
            log.warning("recognition engine failed, falling back to default OCR: %s", e)
    try:
        return _make(default_scan_parser()).parse(path)
    except ParserUnavailable:
        return _make("rapidocr").parse(path)


def _scan(path: str, engine: Parser | None) -> UDR:
    # no engine -> the historical one-argument call, so a stubbed _scan_parse
    # (tests, diagnostics) keeps working unchanged
    return _scan_parse(path, engine) if engine is not None else _scan_parse(path)


def parse_document(path: str, pinned_parser: str | None = None,
                   scan_engine: Parser | None = None) -> UDR:
    if pinned_parser:
        return _make(pinned_parser).parse(path)
    suffix = Path(path).suffix.lower()
    if suffix in _OFFICE:
        return _make("markitdown").parse(path)
    if suffix == ".pdf":
        try:
            # Structured text-layer parse first: headings/reading order/
            # bordered tables with cell-level bbox, zero token cost.
            return _make("opendataloader").parse(path)
        except ParserUnavailable:
            pass                                     # no wheel/Java, or no text
        try:
            return _make("pdfplumber").parse(path)   # pre-upgrade text path
        except ParserUnavailable:
            return _scan(path, scan_engine)          # scanned PDF -> OCR chain
    if suffix in _IMAGES:
        return _scan(path, scan_engine)
    if suffix == ".ofd":
        return _make("ofd").parse(path)      # three-level handling inside
    raise ParserUnavailable(f"unsupported file type: {suffix}")


@registry.register("parser", "layout-auto")
class LayoutAutoParser:
    """Default route of kind="layout" skills (runner.parser_pin_for): an
    electronic PDF goes to pdfplumber FIRST — one region per line with
    per-glyph boxes, so the region map and field hits are value-tight;
    opendataloader merges loose lines into paragraphs (a synthetic resume came
    back as ONE box for the whole page). A PDF without a text layer goes
    straight to the OCR chain; every other format keeps the normal auto route.
    Trade-off: electronic tables arrive as text lines, not table blocks — a
    skill that needs them pins `opendataloader` explicitly."""

    def parse(self, path: str) -> UDR:
        if Path(path).suffix.lower() == ".pdf":
            try:
                return _make("pdfplumber").parse(path)
            except ParserUnavailable:
                return _scan_parse(path)
        return parse_document(path)


def escalate_if_tables_missing(path: str, udr: UDR) -> UDR:
    """Economic escalation (measured on Huaqin SGS-CN samples): opendataloader
    detects bordered tables only — a borderless table degrades to reading-order
    paragraphs. When the skill declares table fields but the structured parse
    found no table blocks, spend the scan-tier engine on this document instead;
    the free first pass already failed to prove table coverage.

    Scoped to opendataloader output on purpose: pdfplumber never emits table
    blocks, so escalating there would silently reroute every legacy text-PDF
    flow to paid OCR. Escalation failure keeps the original UDR — a text-only
    answer still beats an error."""
    if udr.parser != "opendataloader":
        return udr
    if any(b.type == "table" for p in udr.pages for b in p.blocks):
        return udr
    try:
        return _scan_parse(path)
    except ParserUnavailable:
        return udr
