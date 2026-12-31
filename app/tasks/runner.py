"""Task pipeline stages + in-process runner (lite tier). M2: the same stages
are wrapped as Celery tasks in resource-pooled queues (design v0.2 §9 table:
parse-gpu/parse-cpu/extract; feasibility v2.0 §2.3) — IDP_QUEUE_BACKEND picks.

HA discipline: the DB row is the single source of truth; stages are idempotent
per (file_id, stage) — parse persists the UDR to disk, extract re-reads it, so
either stage can be redelivered safely; a failed file never poisons its
siblings (§4.3); shadow billing meters every completed file (§12.6).
"""
import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.billing.ledger import shadow_meter
from app.config import get_settings, load_parsers
from app.db import session_factory
from app.extraction.classifier import ClassificationError, plan_documents
from app.extraction.pipeline import extract
from app.integrations import webhooks
from app.models import FileRecord, SkillVersion, Transaction
from app.parsers import mineru_cloud
from app.parsers.base import Page, UDR, ParserUnavailable
from app.parsers.router import escalate_if_tables_missing, parse_document, resolve_pin
from app.skillengine.effective import category_subpackage
from app.skillengine.schema import SkillPackage, SkillPackageLoose
from app.storage import get_storage


def skill_expects_tables(pkg: SkillPackage, deps: dict | None = None) -> bool:
    """A skill whose EFFECTIVE fields include a table needs row/column
    structure from the parser; drives the table-escalation rule in parse_stage.
    Advanced mode: the union over every category's fields — inline fields plus
    referenced packages' fields (§WP4 step 2). v1/standard verdict unchanged
    (protected asset 3). Entity-list tables (PII sweeps) hold document-wide
    hits, not layout tables — they must not push an electronic document onto
    the paid OCR tier."""
    from app.skillengine.schema import SkillPackageLoose

    def _has_table(fields) -> bool:
        return any(f.type == "table" and not f.entity_list for f in fields)

    if _has_table(pkg.fields):
        return True
    for cat in getattr(pkg, "categories", None) or []:
        if cat.handler == "existing_skill":
            ref_code = cat.skill_ref.skill_code if cat.skill_ref else ""
            dep = (deps or {}).get(ref_code or "")
            if dep:
                dpkg = SkillPackageLoose(**dep["package"])
                if _has_table(dpkg.fields):
                    return True
        elif _has_table(cat.fields):
            return True
    return False

def parser_pin_for(pkg: SkillPackage) -> str | None:
    """Parse route of a skill: an explicit package pin always wins; layout
    skills default to the glyph-first route (router.LayoutAutoParser) so
    electronic PDFs come back with line regions and per-character boxes."""
    if pkg.parser:
        return pkg.parser
    return "layout-auto" if getattr(pkg, "kind", "extract") == "layout" else None


log = logging.getLogger("idp.runner")


async def _txn_deleted(s, file_id: str) -> bool:
    """True when an admin deleted this task while the pipeline was running.

    Deletion is not blocked for in-flight work (admins must be able to clear a
    stuck task), so every stage that is about to write a result re-checks the
    tombstone the delete route leaves on the transaction: stopped work is never
    resurrected into a file row that no longer exists. Billing settlement is
    unaffected — process_transaction still finalizes and releases the freeze.
    """
    f = await s.get(FileRecord, file_id)
    if f is None:
        return True
    txn = await s.get(Transaction, f.transaction_id)
    return txn is not None and txn.status == "deleted"


async def process_transaction(transaction_id: str) -> None:
    """In-process backend: fan out files (bounded) and finalize."""
    plan = await plan_transaction(transaction_id)
    if plan is None:
        return
    pkg, deps, file_ids = plan
    sem = asyncio.Semaphore(4)

    async def _one(file_id: str) -> None:
        async with sem:
            try:
                await parse_stage(file_id, parser_pin_for(pkg),
                                  skill_expects_tables(pkg, deps),
                                  getattr(pkg, "processing_mode", "balanced"))
                await extract_stage(file_id, pkg, deps)
            except Exception as e:
                log.exception("file %s failed", file_id)
                await mark_error(file_id, str(e)[:500])

    await asyncio.gather(*(_one(fid) for fid in file_ids))
    await finalize_transaction(transaction_id)


async def plan_transaction(transaction_id: str) -> tuple[SkillPackage, dict, list[str]] | None:
    """Mark the transaction processing and return (package, deps, file_ids)."""
    sf = session_factory()
    async with sf() as s:
        txn = await s.get(Transaction, transaction_id)
        if txn is None:
            return None
        txn.status = "processing"
        await s.commit()
        files = (await s.execute(
            select(FileRecord).where(FileRecord.transaction_id == transaction_id))).scalars().all()
        pkg, deps = await _load_package(s, txn)
    return pkg, deps, [f.id for f in files]


async def _load_package(s, txn: Transaction) -> tuple[SkillPackage, dict]:
    """Execution config: prefer the immutable submit-time snapshot (WP4 — a
    referenced skill publishing a new version later must not change this
    task); legacy tasks without a snapshot keep the version-row read."""
    snap = txn.execution_snapshot or {}
    if snap.get("package"):
        # loose read: stored rows must load even with unknown keys (§3.3)
        return SkillPackageLoose(**snap["package"]), dict(snap.get("dependencies") or {})
    row = (await s.execute(
        select(SkillVersion)
        .where(SkillVersion.skill_code == txn.skill_code,
               SkillVersion.version == txn.skill_version))).scalar_one_or_none()
    if row is None:
        raise RuntimeError(f"skill version not found: {txn.skill_code} v{txn.skill_version}")
    return SkillPackageLoose(**row.package), {}


def _fast_vision_provider(tenant: str) -> str | None:
    """9.15 WP5: vision channel for fast mode on scans — the platform setting
    wins; otherwise a tenant custom channel with vision=true (first match)."""
    settings = get_settings()
    if settings.fast_vision_provider:
        return settings.fast_vision_provider
    from app.extraction import custom_providers
    for name in custom_providers.names(tenant):
        entry = custom_providers.get(tenant, name) or {}
        # a recognition engine only transcribes; it cannot take an extraction prompt
        if entry.get("vision") and not custom_providers.is_ocr_engine(entry):
            return name
    return None


def _pinned_vision_provider(parser_pin: str | None) -> str | None:
    """2026-09-18: a skill that pins a cloud_vlm parser is declaring "this kind
    of document has to be READ as a picture". Fast mode used to ignore the pin,
    so an electronic PDF with a text layer silently took the pdfplumber route
    and the model never saw the drawing (engineering drawings carry every
    dimension line as vector art, not as text). Returns the vision channel
    behind the pinned parser, or None when the pin is not a vision parser."""
    if not parser_pin:
        return None
    cfg = load_parsers()["parsers"].get(parser_pin)
    if cfg is None or cfg.type != "cloud_vlm":
        return None
    return cfg.provider or parser_pin


async def _fast_parse(path: str, tenant: str,
                      parser_pin: str | None = None,
                      scan_engine=None) -> tuple[UDR, dict[int, str] | None, str]:
    """Fast-mode parse route (§WP5 表): electronic PDF -> pinned pdfplumber
    (skips the JVM first pass); image/scan -> vision channel with a minimal
    UDR + page rasters, else the default OCR route with a metric note;
    Office/OFD -> the existing parser. A pinned cloud_vlm parser forces the
    image route even for PDFs that do have a text layer (see
    `_pinned_vision_provider`). A skill's recognition engine (`scan_engine`)
    only replaces the OCR fallback: fast mode stays the vision route by design.
    Returns (udr, page_images, route)."""
    from app.parsers import raster
    from app.parsers.router import parse_document
    if parser_pin == mineru_cloud.NAME:
        return await asyncio.to_thread(parse_document, path, parser_pin), None, parser_pin
    suffix = Path(path).suffix.lower()
    forced = _pinned_vision_provider(parser_pin)
    if (suffix == ".pdf" and not forced
            and await asyncio.to_thread(raster.has_text_layer, path)):
        return await asyncio.to_thread(parse_document, path, "pdfplumber"), None, "pdfplumber_pinned"
    vision = forced or _fast_vision_provider(tenant)
    if vision and (suffix in {".pdf"} or suffix in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}):
        if suffix == ".pdf":
            sizes = raster.pdf_page_sizes(path, get_settings().fast_max_pages)
            images = await asyncio.to_thread(
                raster.pdf_pages_to_images, path, get_settings().fast_max_pages)
        else:
            w, h = await asyncio.to_thread(raster.image_size, path)
            sizes = [(float(w), float(h))]
            images = {1: await asyncio.to_thread(raster.image_to_data_uri, path)}
        if images:
            pages = [Page(page_no=i, width=w, height=h, blocks=[], markdown="")
                     for i, (w, h) in enumerate(sizes, start=1)]
            # #3 fix (走查 P0): UDR.lang is list[str]; lang="" raised a
            # validation error for every image / scanned PDF on the vision route
            udr = UDR(pages=pages, full_markdown="", parser="vision_fast", lang=[])
            return udr, images, "vision_forced" if forced else "vision"
    udr = await asyncio.to_thread(parse_document, path, None,
                                  *((scan_engine,) if scan_engine else ()))
    return udr, None, "ocr_fallback"


async def parse_stage(file_id: str, parser_pin: str | None,
                      expects_tables: bool = False,
                      processing_mode: str = "balanced") -> None:
    """Stage 1: document -> UDR persisted on disk + page_count in DB.

    expects_tables (default False keeps old queued Celery messages valid):
    when the skill declares table fields and the free structured parse found
    no tables, re-parse via the scan-tier engine (router escalation rule).
    A pinned parser is an explicit operator choice and is never overridden.
    `processing_mode="fast"` (9.15 WP5) takes the fast parse route and never
    escalates to OCR for tables (fast mode does no table upgrade)."""
    sf = session_factory()
    t0 = datetime.now(timezone.utc)
    async with sf() as s:
        f = await s.get(FileRecord, file_id)
        tenant = f.tenant_id
        created = f.created_at
        if created.tzinfo is None:            # legacy rows stored naive UTC
            created = created.replace(tzinfo=timezone.utc)
        if await _txn_deleted(s, file_id):     # admin deleted it while queued
            return
        queue_ms = int((t0 - created).total_seconds() * 1000)
        f.status = "processing"
        await s.commit()
        path = get_storage().local_path(f.storage_path)
        scan_pin = None
        if (f.document_meta or {}).get("s5_scan"):
            txn = await s.get(Transaction, f.transaction_id)
            if (not txn or txn.purpose != "test" or txn.tenant_id != tenant or f.parent_file_id
                    or not (txn.execution_snapshot or {}).get("s5_scan")):
                raise ValueError("unbound scan pilot")
            scan_pin = txn.execution_snapshot["s4_snapshot"]
        # a skill may pick a console-registered recognition engine as its
        # parser (2026-11-20); resolving it needs the tenant's custom channels,
        # which the worker thread below cannot load
        from app.extraction import custom_providers
        await custom_providers.warm(s, tenant)
        if parser_pin == mineru_cloud.NAME:
            from app.auth import security
            from app.extraction import byok
            from app.tenancy import current_tenant
            if current_tenant() != tenant:
                raise ParserUnavailable("MinerU 租户上下文不匹配")
            # Celery workers do not run FastAPI startup. Refresh for each job
            # so revoking a token on the web process also stops worker uploads.
            try:
                security.get_secret()
            except RuntimeError:
                await security.resolve_secret_key(s)
            await byok.warm(s, tenant, force=True)
    parser_pin, scan_engine = resolve_pin(parser_pin, tenant)

    fast = processing_mode == "fast"
    images: dict[int, str] | None = None
    route = ""
    reading = None
    if scan_pin:
        from app.tasks.scan_pilot import read_scan
        udr, reading = await asyncio.to_thread(read_scan, tenant, scan_pin, f.document_meta, path)
        route = "studio-po-rapidocr"
    elif fast:
        # the engine only travels when a skill picked one: the historical call
        # shape stays as it was for everything else
        udr, images, route = await _fast_parse(
            path, tenant, parser_pin, **({"scan_engine": scan_engine} if scan_engine else {}))
        # fast page cap (§WP5): same code as the submit-time estimate check
        if len(udr.pages) > get_settings().fast_max_pages:
            await mark_error(file_id,
                             f"fast_mode_page_limit: {len(udr.pages)} pages "
                             f"exceeds the fast-mode cap of "
                             f"{get_settings().fast_max_pages}; use the "
                             "balanced processing mode")
            return
    else:
        # blocking parse runs in a worker thread (async app stays responsive)
        udr = await asyncio.to_thread(parse_document, path, parser_pin,
                                      *((scan_engine,) if scan_engine else ()))
        if expects_tables and not parser_pin:
            udr = await asyncio.to_thread(escalate_if_tables_missing, path, udr)

    udr_key = get_storage().put_bytes(
        f"udr/{file_id}.json", udr.model_dump_json().encode("utf-8"))
    images_key = None
    if images:
        images_key = get_storage().put_bytes(
            f"udr/{file_id}.images.json",
            json.dumps(images, ensure_ascii=False).encode("utf-8"))

    async with sf() as s:
        f = await s.get(FileRecord, file_id)
        f.page_count = len(udr.pages)
        f.udr_path = udr_key
        f.images_path = images_key
        meta = dict(f.document_meta or {})
        parse_ms = int((datetime.now(timezone.utc) - t0).total_seconds() * 1000)
        metrics = {"queue_ms": queue_ms, "parse_ms": parse_ms}
        if route:
            metrics["parse_route"] = route   # ocr_fallback shows up in the bench report
        meta["metrics"] = metrics
        if reading is not None:
            meta["s5_reading"] = reading
        f.document_meta = meta
        await s.commit()


async def extract_stage(file_id: str, pkg: SkillPackage,
                        deps: dict | None = None) -> None:
    """Stage 2: UDR (from disk) -> extraction result + billing + webhook.
    Skips quietly when parse never landed (chain redelivery after a parse
    failure) — the error state is already on the row.

    Multi-doc split (M2 item 7) happens here, before extraction:
    - advanced mode (9.15 WP4): the category classifier produces a DocumentPlan
      and EVERY plan entry becomes a child file (even a single document, so the
      data shape is uniform); children run concurrently with failure isolation.
    - v1/standard: the legacy page classifier may fan a bundle out; unchanged.
    The parent ends in status "split" in both paths."""
    sf = session_factory()
    fast = getattr(pkg, "processing_mode", "balanced") == "fast"
    async with sf() as s:
        f = await s.get(FileRecord, file_id)
        if f is None or f.status == "error" or not f.udr_path:
            return
        txn = await s.get(Transaction, f.transaction_id)
        if txn is not None and txn.status == "deleted":  # deleted between the stages
            return
        # Workers use the test transaction's pin, never the current Studio settings.
        s4_snapshot = None
        scan_pilot = False
        if (txn and txn.purpose == "test" and txn.tenant_id == f.tenant_id
                and not f.parent_file_id):
            s4_snapshot = (txn.execution_snapshot or {}).get("s4_snapshot")
            scan_pilot = bool((txn.execution_snapshot or {}).get("s5_scan"))
        tenant, udr_path = f.tenant_id, f.udr_path
        is_child = f.parent_file_id is not None
        already_split = f.status == "split"
        # BYOK + custom-channel cache warm (§11.10): resolution inside the
        # worker thread is sync and cannot reach the DB
        from app.extraction import byok, custom_providers
        await byok.warm(s, tenant)
        await custom_providers.warm(s, tenant)

    udr = UDR.model_validate_json(get_storage().read_bytes(udr_path))
    page_images: dict[int, str] | None = None
    if getattr(f, "images_path", None):
        raw_images = json.loads(get_storage().read_bytes(f.images_path))
        # JSON object keys are strings — page numbers must come back as ints
        page_images = {int(k): v for k, v in raw_images.items()}

    if getattr(pkg, "kind", "extract") == "layout":
        # layout skill: the caller wants THIS file's region map, so no
        # classification and no multi-doc split — one file, one layout
        await _extract_one(file_id, udr, pkg, deps or {})
        return

    advanced = (getattr(pkg, "skill_mode", "standard") == "advanced"
                and not fast)   # fast mode executes as standard (§WP5)
    classify_ms: int | None = None
    if not is_child and not already_split and advanced:
        # 重投幂等: a split parent keeps its children — never classify again
        cats = [c.model_dump() if hasattr(c, "model_dump") else dict(c)
                for c in (pkg.categories or [])]
        _c0 = datetime.now(timezone.utc)
        try:
            plan, class_usage = await asyncio.to_thread(
                plan_documents, udr, cats,
                pkg.document_layout or "single",
                pkg.classification_rules or "",
                (pkg.model_binding.classifier or pkg.model_binding.extractor
                 or None))
        except ClassificationError as e:
            # 分类失败: the whole file fails, no silent Other fallback;
            # error rows bill nothing (settle counts result-bearing rows only)
            await mark_error(file_id, f"classification_failed: {e}")
            return
        classify_ms = int((datetime.now(timezone.utc) - _c0).total_seconds() * 1000)
        meta = await _fan_out_children(file_id, udr, plan, pkg, deps or {},
                                       classify_ms=classify_ms)
        await shadow_meter(tenant_id=tenant, file_id=file_id,
                           pages=0, usage=class_usage)   # classification tokens
        await webhooks.fire(tenant, "file.split",
                            {"file_id": file_id, "children": meta["child_ids"],
                             "documents": len(meta["child_ids"]),
                             "doc_types": meta["doc_types"]})
        # children run concurrently (IDP_DOC_CONCURRENCY, default 4); one child
        # failing marks ONLY that child — the siblings and the split parent are
        # untouched (D3 semantics applied to the new path from day one)
        sem = asyncio.Semaphore(get_settings().doc_concurrency)

        async def _child(cid: str, subpkg: SkillPackage | None,
                         classify_only: bool = False) -> None:
            async with sem:
                try:
                    if classify_only:
                        await _complete_classify_only(cid)
                    else:
                        await extract_stage(cid, subpkg, deps)
                except Exception as e:
                    log.exception("child %s failed", cid)
                    await mark_error(cid, str(e)[:500])

        await asyncio.gather(*(_child(c["child_id"], c["subpkg"],
                                      c.get("classify_only", False))
                               for c in meta["children"]))
        await _root_output_stage(file_id)
        return

    # children never re-split (bounded recursion); "off" kills the feature
    if (not is_child and not already_split and not advanced and not fast
            and get_settings().multi_doc_split == "auto" and len(udr.pages) >= 2):
        from app.extraction.splitter import classify_pages
        groups, split_usage = await asyncio.to_thread(classify_pages, udr)
        if len(groups) > 1:
            meta = await _fan_out_children(file_id, udr, [
                {"pages": g, "category_id": None} for g in groups], pkg, deps or {})
            await shadow_meter(tenant_id=tenant, file_id=file_id,
                               pages=0, usage=split_usage)   # classification tokens
            await webhooks.fire(tenant, "file.split",
                                {"file_id": file_id, "children": meta["child_ids"],
                                 "documents": len(meta["child_ids"]),
                                 "doc_types": meta["doc_types"]})
            # D3 fix: a child exception must not bubble into the parent's error
            # state nor strand its siblings in "processing"
            sem = asyncio.Semaphore(get_settings().doc_concurrency)

            async def _child(cid: str, subpkg: SkillPackage | None) -> None:
                async with sem:
                    try:
                        await extract_stage(cid, subpkg, deps)
                    except Exception as e:
                        log.exception("child %s failed", cid)
                        await mark_error(cid, str(e)[:500])

            await asyncio.gather(*(_child(c["child_id"], c["subpkg"])
                                   for c in meta["children"]))
            await _root_output_stage(file_id)
            return
    await _extract_one(file_id, udr, pkg, deps or {}, fast=fast, s4_snapshot=s4_snapshot, scan_pilot=scan_pilot,
                       page_images=page_images, classify_ms=classify_ms)


async def _root_output_stage(file_id: str) -> None:
    """#8/D3: rename produces ONE file for the whole original, so it can only be
    generated once every child has settled — i.e. after the fan-out gather."""
    from app.tasks.output_stage import output_stage
    await output_stage(file_id)


async def _complete_classify_only(file_id: str) -> None:
    """classify_only document: no extraction requested (B4 default: pages still
    bill) — result stays {}, status completed, webhook still fires. It is a
    finished document like any other, so the output stage runs for it too
    (#4: 「仅分类」文档同样产出)."""
    sf = session_factory()
    async with sf() as s:
        f = await s.get(FileRecord, file_id)
        tenant = f.tenant_id
        f.result = {}
        f.status = "completed"
        now = datetime.now(timezone.utc)
        f.processed_at = now
        meta = dict(f.document_meta or {})
        meta["extraction_status"] = "not_requested"
        # #22: a classify-only document still takes time — record it (the
        # inherited parse/classify timings are already in meta["metrics"])
        metrics = dict(meta.get("metrics") or {})
        started = f.created_at
        if started is not None and started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if started is not None:
            metrics["total_ms"] = max(int((now - started).total_seconds() * 1000), 1)
        metrics["pages"] = f.page_count or 0
        metrics.setdefault("provider_used", "")
        if metrics:
            meta["metrics"] = metrics
        f.document_meta = meta
        await s.commit()
        pages = f.page_count
    await shadow_meter(tenant_id=tenant, file_id=file_id, pages=pages, usage={})
    await webhooks.fire(tenant, "file.completed",
                        {"file_id": file_id, "status": "completed", "pages": pages})
    from app.tasks.output_stage import output_stage
    await output_stage(file_id)


def _vision_first_images(storage_path: str, udr: UDR, source_pages: list[int] | None = None) -> dict[int, str]:
    """B2: return genuine PNGs for all local pages, or no images for human review."""
    from io import BytesIO

    from app.parsers import raster

    local = [page.page_no for page in udr.pages]
    wanted = local if source_pages is None else source_pages
    if (not local or not isinstance(wanted, (list, tuple)) or len(local) != len(wanted)
            or min(local) < 1 or any(type(n) is not int or n < 1 for n in wanted)
            or len(set(local)) != len(local) or len(set(wanted)) != len(wanted)):
        return {}
    path = Path(get_storage().local_path(storage_path))
    if path.suffix.lower() == ".pdf":
        # Render one extra page on unsliced inputs to detect a truncated parser page list.
        images = raster.pdf_pages_to_images(str(path), max(wanted) + int(source_pages is None))
        if source_pages is None and set(images) != set(wanted):
            return {}
        if not all(page in images for page in wanted):
            return {}
        return {number: images[original] for number, original in zip(local, wanted)}

    if path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}:
        return {}
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return {}
    try:
        with Image.open(path) as source:
            frame_count = getattr(source, "n_frames", 1)
            if max(wanted) > frame_count or (source_pages is None and len(wanted) != frame_count):
                return {}
            images = {}
            for number, original in zip(local, wanted):
                source.seek(original - 1)
                frame = ImageOps.exif_transpose(source)
                # Keep PNG-compatible samples exactly. Convert colour spaces that
                # PNG does not encode, and decline scientific TIFFs that would clip.
                if frame.mode in {"CMYK", "YCbCr", "RGBX"}:
                    frame = frame.convert("RGB")
                elif frame.mode in {"I;16L", "I"}:
                    low, high = frame.getextrema()
                    if low < 0 or high > 65535:
                        return {}
                    frame = frame.convert("I;16")
                elif frame.mode not in {"1", "L", "LA", "P", "RGB", "RGBA", "I;16", "I;16B"}:
                    return {}
                png = BytesIO()
                frame.save(png, format="PNG")
                images[number] = raster._to_data_uri(png.getvalue())
            return images
    except (OSError, ValueError, EOFError, Image.DecompressionBombError):
        return {}


async def _extract_one(file_id: str, udr: UDR, pkg: SkillPackage,
                       deps: dict, fast: bool = False,
                       page_images: dict[int, str] | None = None,
                       classify_ms: int | None = None,
                       s4_snapshot: str | None = None, scan_pilot: bool = False) -> None:
    """Single-document extraction + persistence + billing + webhook."""
    sf = session_factory()
    async with sf() as s:
        f = await s.get(FileRecord, file_id)
        tenant = f.tenant_id
        meta = dict(f.document_meta or {})
    image_source_pages = None
    if f.parent_file_id:
        async with sf() as s:
            parent = await s.get(FileRecord, f.parent_file_id)
            if parent and parent.storage_path == f.storage_path:
                image_source_pages = (f.document_meta or {}).get("source_pages")
    _x0 = datetime.now(timezone.utc)
    observation = None
    if scan_pilot:
        from app.tasks.scan_pilot import process_scan
        result, usage, needs_review, observation = await asyncio.to_thread(
            process_scan, tenant, s4_snapshot, f, udr, pkg)
    elif getattr(pkg, "kind", "extract") == "layout" and not pkg.fields:
        # pure layout skill: the parsed regions (served by /status from the
        # persisted UDR) ARE the product — no model call, nothing to review;
        # pages still bill at settle because the file completes
        result, usage, needs_review = {}, {}, False
    elif pkg.vision_first:
        from app.extraction.vision_first import extract_from_images
        if page_images is None:
            page_images = await asyncio.to_thread(
                _vision_first_images, f.storage_path, udr, image_source_pages)
        result, usage, needs_review = await asyncio.to_thread(
            extract_from_images, udr, pkg, page_images, tenant)
        from app.extraction.completeness import parse_completeness
        findings = parse_completeness(udr, pkg, result,
                                     is_image=Path(f.file_name).suffix.lower() in
                                     {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"})
        reasons = list(dict.fromkeys([*usage.get("review_reasons", []),
                                      *findings["review_reasons"]]))
        if reasons:
            usage["review_reasons"] = reasons
            needs_review = True
    else:
        result, usage, needs_review = await asyncio.to_thread(
            extract, udr, pkg, page_images=page_images, fast=fast)
    if not scan_pilot and fast and not usage.get("review_misses") and not usage.get("review_reasons"):
        # 极速模式 executes as standard: no review, no scoring (§WP5)
        needs_review = False

    if s4_snapshot and not scan_pilot:
        from app.tasks.s4_observation import observe
        observation = await asyncio.to_thread(
            observe, tenant, s4_snapshot, result, f.result_revision, udr,
            meta.get("s4_sample", ""), meta.get("s4_input_sha256", ""))
        if "s5" in observation:
            observation["s5"]["original_review"] = needs_review
            if needs_review:
                observation["s5"]["final_route"] = "manual"

    new_status = "pending_verification" if needs_review else "completed"
    async with sf() as s:
        if await _txn_deleted(s, file_id):     # deleted while the model ran
            return
        f = await s.get(FileRecord, file_id)
        f.result = json.loads(json.dumps(result, ensure_ascii=False))
        f.input_tokens = int(usage.get("prompt_tokens") or 0)
        f.output_tokens = int(usage.get("completion_tokens") or 0)
        f.status = new_status
        f.processed_at = datetime.now(timezone.utc)   # per-doc speed figure (§task ledger)
        meta = dict(f.document_meta or {})
        if observation is not None:
            meta["s4"] = observation
        meta["extraction_status"] = "completed"
        # A5: persist per-document shape and shared reasons from the executable package.
        meta["output_shape"] = pkg.output_shape
        if usage.get("review_reasons"):
            meta["review_reasons"] = list(dict.fromkeys(usage["review_reasons"]))
        if usage.get("table_headers"):
            meta["table_headers"] = usage["table_headers"]
        if fast:
            # 未评分契约 + bench data source (§3.9 document_meta.metrics)
            meta["processing_mode"] = "fast"
            meta["scored"] = False
        extract_ms = int((datetime.now(timezone.utc) - _x0).total_seconds() * 1000)
        metrics = dict(meta.get("metrics") or {})
        metrics.update(extract_ms=extract_ms,
                       pages=f.page_count,
                       provider_used=str(usage.get("provider_used") or ""))
        for key in ("rule_fields", "model_fields", "model_called"):
            if key in usage:
                metrics[key] = usage[key]
        if "field_sources" in usage:
            meta["field_sources"] = usage["field_sources"]
        if "vision_first" in usage:
            metrics["vision_first"] = usage["vision_first"]
        if classify_ms is not None:
            metrics["classify_ms"] = classify_ms
        # queue/parse already landed in parse_stage
        total = sum(v for k, v in metrics.items()
                    if k.endswith("_ms") and isinstance(v, (int, float)))
        metrics["total_ms"] = total
        meta["metrics"] = metrics
        f.document_meta = meta
        await s.commit()
        pages = f.page_count
    await shadow_meter(tenant_id=tenant, file_id=file_id, pages=pages, usage=usage)
    await webhooks.fire(tenant, f"file.{new_status}",
                        {"file_id": file_id, "status": new_status, "pages": pages})
    if new_status == "completed":      # 9.15 WP6: artifacts generate on completion
        from app.tasks.output_stage import output_stage
        await output_stage(file_id)


async def _fan_out_children(file_id: str, udr: UDR,
                            plan: list[dict], pkg: SkillPackage,
                            deps: dict,
                            classify_ms: int | None = None) -> dict:
    """Create one child FileRecord per document in the plan: sliced UDR on
    disk, physical PDF slice when possible (split_pdf copies page ranges, so
    non-consecutive plans work), parent marked split.

    Advanced mode also stamps `document_meta` (source_pages/doc_index/doc_type/
    category_id/handler/effective_schema) and derives each child's subpackage
    (inline fields / referenced package / classify-only). Legacy splitting keeps
    its old shape: no document_meta, the parent package for every child.
    Returns {"child_ids", "doc_types", "children": [{"child_id", "subpkg"}]}."""
    from app.extraction.splitter import slice_udr, split_pdf

    st = get_storage()
    sf = session_factory()
    advanced = getattr(pkg, "skill_mode", "standard") == "advanced"
    cat_by_id = {c["id"]: c for c in (
        [c.model_dump() if hasattr(c, "model_dump") else dict(c)
         for c in (pkg.categories or [])] if advanced else [])}
    # snapshot deps arrive as {code: {"version", "package": dict}} — the
    # subpackage derivation wants package objects
    pinned = {code: SkillPackageLoose(**v["package"])
              for code, v in (deps or {}).items()}
    child_ids: list[str] = []
    children: list[dict] = []
    doc_types: list[str | None] = []
    async with sf() as s:
        parent = await s.get(FileRecord, file_id)
        if parent is None or await _txn_deleted(s, file_id):
            return {"child_ids": [], "doc_types": [], "children": []}
        stem, suffix = Path(parent.file_name).stem, Path(parent.file_name).suffix
        for i, entry in enumerate(plan, start=1):
            pages, cat_id = entry["pages"], entry.get("category_id")
            cat = cat_by_id.get(cat_id) or {}
            handler = cat.get("handler") if advanced else None
            doc_type = cat.get("doc_type") if advanced else None
            subpkg: SkillPackage | None = pkg
            meta: dict = {}
            if advanced:
                subpkg = category_subpackage(pkg, cat_id, pinned_packages=pinned)
                # #22: the child's own extract_ms is measured later, but parse
                # and classification happen ONCE for the parent — carry those
                # timings down so per-document metrics and the bench report are
                # not silently missing them (rows are copied, not shared).
                inherited = {k: v for k, v in
                             ((parent.document_meta or {}).get("metrics") or {}
                              ).items() if k in ("queue_ms", "parse_ms")}
                if classify_ms is not None:
                    inherited["classify_ms"] = classify_ms
                if inherited:
                    inherited["inherited_from_parent"] = True
                meta = {"doc_index": i, "doc_type": doc_type,
                        "category_id": cat_id, "handler": handler,
                        "source_pages": list(pages),
                        "effective_schema": json.loads(subpkg.model_dump_json())}
                if inherited:
                    meta["metrics"] = inherited
            child = FileRecord(
                tenant_id=parent.tenant_id, transaction_id=parent.transaction_id,
                parent_file_id=parent.id, file_name=f"{stem}#doc{i}{suffix}",
                storage_path=parent.storage_path, status="processing",
                page_count=len(pages), document_meta=meta or None)
            s.add(child)
            await s.flush()
            c_udr = slice_udr(udr, pages)
            child.udr_path = st.put_bytes(
                f"udr/{child.id}.json", c_udr.model_dump_json().encode("utf-8"))
            split_key = f"split/{child.id}.pdf"
            if await asyncio.to_thread(split_pdf, st.local_path(parent.storage_path),
                                       pages, st.local_path(split_key)):
                child.storage_path = split_key
            child_ids.append(child.id)
            children.append({"child_id": child.id, "subpkg": subpkg,
                             "classify_only": advanced and handler == "classify_only"})
            doc_types.append(doc_type)
        parent.status = "split"
        await s.commit()
    return {"child_ids": child_ids, "doc_types": doc_types, "children": children}


async def finalize_transaction(transaction_id: str) -> None:
    """Roll file states up into the transaction row (state machine truth).
    "split" parents count as settled — their children carry the work.

    Money settles BEFORE the rollup commit (§12.2 lifecycle alignment): a
    terminal transaction status must imply the freeze is already released —
    status pollers act on it. Settle reads per-file statuses, which the stages
    committed already. A settle failure must not block the status rollup —
    log and leave the freeze for manual reconciliation (full ledger trail)."""
    try:
        from app.billing.engine import settle
        await settle(transaction_id)
    except Exception:
        log.exception("billing settle failed txn=%s", transaction_id)
    sf = session_factory()
    async with sf() as s:
        txn = await s.get(Transaction, transaction_id)
        rows = (await s.execute(
            select(FileRecord.status).where(FileRecord.transaction_id == transaction_id))).all()
        statuses = {r[0] for r in rows}
        statuses.discard("split")
        if statuses <= {"completed", "passed"}:
            txn.status = "completed"
        elif "pending_verification" in statuses:
            txn.status = "pending_verification"
        elif statuses and statuses <= {"error"}:
            txn.status = "error"
        else:
            txn.status = "completed"
        await s.commit()


async def mark_error(file_id: str, message: str) -> None:
    sf = session_factory()
    async with sf() as s:
        f = await s.get(FileRecord, file_id)
        f.status = "error"
        f.error = message
        f.processed_at = datetime.now(timezone.utc)   # failed run still has a duration
        tenant = f.tenant_id
        await s.commit()
    await webhooks.fire(tenant, "file.error",
                        {"file_id": file_id, "error": message[:200]})


def submit(transaction_id: str) -> None:
    """Dispatch seam. celery backend ships the transaction to the pooled
    queues; inprocess (lite default) keeps the M1 fire-and-forget task."""
    if get_settings().queue_backend == "celery":
        from app.tasks.celery_tasks import run_transaction
        from app.tenancy import current_tenant
        run_transaction.delay(transaction_id, current_tenant())
    else:
        asyncio.get_running_loop().create_task(process_transaction(transaction_id))
