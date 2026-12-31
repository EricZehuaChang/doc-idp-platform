export interface ApiGrants { allow_create: boolean; groups: string[]; allowed_skill_codes: string[] | null }
export interface UserRow {
  id: string; email: string; role: string; active: boolean; pending: boolean;
  auth_provider: string; api_grants?: ApiGrants | null; created_at: string;
  tenant_id: string; can_transfer: boolean;
}
export interface TransferTenant { id: string; name: string }
export interface ApiCallRow { id: string; key_id: string; key_name: string; endpoint: string; status_code: number; duration_ms: number; page_count: number | null; size_bytes: number | null; created_at: string }
// API client. Auth-on: Bearer JWT from the session store, 401 kicks back to
// /login. Auth-off (lite/dev): the M1 dev headers keep working unchanged.
import { clearSession, session } from "./session";
import { i18n, translateMessage, type MessageDescriptor } from "./i18n";
import { apiErrorMessage } from "./apiErrors";

export class LocalizedApiError extends Error {
  constructor(readonly display: MessageDescriptor) {
    super(translateMessage(display));
  }
}

async function req<T>(method: string, url: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {
    "X-Tenant-Id": "default",
    "X-User": session.email || localStorage.getItem("idp_user") || "reviewer-1",
    ...(body ? { "Content-Type": "application/json" } : {}),
  };
  if (session.token) headers["Authorization"] = `Bearer ${session.token}`;
  const resp = await fetch(url, {
    method,
    headers,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (resp.status === 401 && url === "/api/v1/auth/login") {
    throw new LocalizedApiError({ key: "login.check_credentials" });
  }
  if (resp.status === 401 && session.authRequired) {
    clearSession();
    window.location.hash = "#/login";
    throw new Error(i18n.global.t("api.session-expired"));
  }
  if (!resp.ok) {
    let detail = "";
    try { detail = _detailText((await resp.json()).detail); } catch { /* non-JSON body */ }
    throw new Error(detail || i18n.global.t("api.request-failed", { status: resp.status }));
  }
  // Sample deletion succeeds with 204 and intentionally has no JSON body.
  if (resp.status === 204) return undefined as T;
  return resp.json() as Promise<T>;
}

/** 9.15 §3.6: new endpoints answer with detail={code,message}; old ones keep a
 *  plain string — normalize both so the UI never shows "[object Object]". */
function _detailText(d: unknown): string {
  return translateMessage(apiErrorMessage(d));
}

/** multipart variant (file uploads); browser sets the boundary header itself */
async function reqForm<T>(url: string, form: FormData): Promise<T> {
  const headers: Record<string, string> = {
    "X-Tenant-Id": "default",
    "X-User": session.email || localStorage.getItem("idp_user") || "reviewer-1",
  };
  if (session.token) headers["Authorization"] = `Bearer ${session.token}`;
  const resp = await fetch(url, { method: "POST", headers, body: form });
  if (resp.status === 401 && session.authRequired) {
    clearSession();
    window.location.hash = "#/login";
    throw new Error(i18n.global.t("api.session-expired"));
  }
  if (!resp.ok) {
    let detail = "";
    try { detail = _detailText((await resp.json()).detail); } catch { /* non-JSON body */ }
    throw new Error(detail || i18n.global.t("api.request-failed", { status: resp.status }));
  }
  return resp.json() as Promise<T>;
}

/** multipart upload WITH byte progress. fetch() exposes no upload progress, so
 *  document submission goes through XHR: on a slow link a 40MB batch takes
 *  minutes, and a fake animation would be lying about where it actually is. */
function reqUpload<T>(url: string, form: FormData,
                      onProgress?: (sent: number, total: number) => void): Promise<T> {
  return new Promise<T>((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open("POST", url);
    xhr.setRequestHeader("X-Tenant-Id", "default");
    xhr.setRequestHeader(
      "X-User", session.email || localStorage.getItem("idp_user") || "reviewer-1");
    if (session.token) xhr.setRequestHeader("Authorization", `Bearer ${session.token}`);
    xhr.upload.onprogress = (e) => {
      if (e.lengthComputable) onProgress?.(e.loaded, e.total);
    };
    xhr.onload = () => {
      if (xhr.status === 401 && session.authRequired) {
        clearSession();
        window.location.hash = "#/login";
        reject(new Error(i18n.global.t("api.session-expired")));
        return;
      }
      if (xhr.status >= 200 && xhr.status < 300) {
        try { resolve(JSON.parse(xhr.responseText) as T); }
        catch { reject(new Error(i18n.global.t("api.invalid-response"))); }
        return;
      }
      let detail = "";
      try { detail = _detailText(JSON.parse(xhr.responseText).detail); } catch { /* non-JSON */ }
      // the reverse proxy rejects oversized bodies with an HTML page, not JSON
      if (!detail && xhr.status === 413) detail = i18n.global.t("api.request-too-large");
      reject(new Error(detail || i18n.global.t("api.upload-failed", { status: xhr.status })));
    };
    xhr.onerror = () => reject(new Error(i18n.global.t("api.network-interrupted")));
    xhr.send(form);
  });
}

export interface QueueItem {
  file_id: string; file_name: string; skill_code: string;
  transaction_id: string; page_count: number;
  assignee: string | null; locked_by: string | null; created_at: string;
  child_count: number; pending_children: number;
}

export interface FieldCell {
  $source?: string;
  $value: string; /** null = 极速模式未评分 */ $confidence: number | null;
  $bbox: number[]; $pages: number | string;
  inferred?: boolean; $reasoning?: string; $corrected?: boolean;
  $rule_failures?: string[];
}

export interface DocumentView {
  doc_index: number; doc_type: string | null; category_id: string | null;
  handler: string | null;
  /** original-file pages (fact source); page_range is display-only */
  source_pages: number[]; page_range: string;
  extraction_status: string;
  effective_fields: string[];
}
export type ReviewFields = Record<string, FieldCell | Record<string, string>[]>;
export interface FieldEdit {
  field: string; record?: number; value?: string; bbox?: number[]; page?: number;
  rows?: Record<string, string>[];
}
export interface TableHeaderInfo {
  columns: string[];
  sources: Record<string, "original" | "positional" | "inferred">;
}
export interface ReviewItem {
  can_review: boolean;
  file_id: string; file_name: string; status: string;
  result: ReviewFields | { records: ReviewFields[] };
  output_shape?: "object" | "list";
  review_reasons?: string[];
  table_columns?: Record<string, string[]>;
  table_headers?: Record<string, TableHeaderInfo>;
  result_revision?: number;
  pages: { page_no: number; width: number; height: number }[];
  locked_by: string | null; verified_by: string | null;
  parent_file_id: string | null; page_count: number; page_offset?: number;
  /** 9.15 WP4: present only on advanced-mode child documents */
  document?: DocumentView | null;
}
export interface ReviewDetail extends ReviewItem {
  children: ReviewItem[]; child_count: number; pending_children: number;
  status_counts: Record<string, number>; active_file_id: string;
}

export interface SkillStat {
  skill_code: string; total: number; decided: number;
  by_status: Record<string, number>;
  corrections: number; correction_rate: number | null;
  straight_through_rate: number | null;
  top_corrected_fields: { field: string; count: number }[];
}

export interface SkillInfo {
  skill_code: string; name: string; kind: string; state: string;
  /** highest published version, null = never published (cannot be submitted to) */
  published_version: number | null;
  /** 9.15 R02: lifecycle stamps for the 最近更新 sort */
  created_at?: string | null;
  updated_at?: string | null;
  /** WP5 (P26-29): one-line description projected from SkillPackage — the
   *  published version's wording, or the newest draft's when never published */
  description?: string | null;
  /** "published_vN" | "draft_vN" — tells draft wording from live wording */
  description_source?: string | null;
}

/** built-in starter template card — enough to choose without opening the editor */
export interface SkillTemplate {
  id: string; name: string; description: string; doc_type_hint: string;
  field_count: number; table_count: number; column_count: number;
  validator_count: number;
}

// —— upload surface ——
export interface UploadLimits {
  extensions: string[]; max_files: number; max_size_mb: number; max_batch_mb: number;
}
export const DEFAULT_UPLOAD_LIMITS: UploadLimits = {
  extensions: [".pdf", ".docx", ".xlsx", ".pptx", ".ofd", ".png", ".jpg", ".jpeg"],
  max_files: 10, max_size_mb: 200, max_batch_mb: 240,
};
export interface SubmitResult {
  transaction_id: string;
  files: { file_id: string; original_filename: string }[];
}
export interface TxnDocument {
  file_id: string; doc_index: number | null; doc_type: string | null;
  category_id: string | null; handler: string | null;
  source_pages: number[]; page_range: string;
  extraction_status: string | null; error: string | null;
  data: Record<string, unknown> | unknown[] | null;
  field_sources?: Record<string, string>;
  review_fields: string[];
  table_headers?: Record<string, TableHeaderInfo>;
  metrics: Record<string, number | string> | null;
  artifacts: Artifact[];
}
export interface TxnDocuments {
  transaction_id: string; purpose: string; status: string;
  skill_code: string; skill_version: number;
  files: { file_id: string; file_name: string; status: string;
           page_count: number | null;
           /** D3 (#8): file-level artifacts — rename produces ONE file for the
            *  whole original, so it hangs off the root, not a document */
           artifacts: Artifact[];
           documents: TxnDocument[] }[];
}
export interface TxnStatus {
  transaction_id: string; status: string; skill_code: string; skill_version: number;
  files: TxnFile[];
}
export interface TxnFile {
  file_id: string; file_name: string; status: string;
  page_count: number; msg: string; parent_file_id: string | null;
  child_count?: number; pending_children?: number;
  status_counts?: Record<string, number>; children?: TxnFile[];
}

// —— Skill Studio types (mirror app/skillengine/schema.py) ——
export interface FieldOutputFormat {
  date_pattern: "YYYY-MM-DD" | "YYYY/MM/DD" | "YYYYMMDD" | "YYYY-MM-DD HH:mm:ss"
    | "DD/MM/YYYY" | "MM/DD/YYYY" | null;
  decimal_places: number | null;
}
export interface ExtractionRule {
  kind: 'anchor' | 'regex' | 'table'; labels: string[]; pattern: string;
  column_aliases: Record<string, string[]>; sheet_name: string | null;
  stop_words: string[]; on_miss: 'model' | 'review';
}
export interface FieldSpec {
  entity_list?: boolean;
  infer_headers?: boolean;
  rule?: ExtractionRule | null;
  name: string; type: string; instruction: string; mode: string; required: boolean;
  anchor_hints: string[]; enum_values: string[]; columns: FieldSpec[];
  /** 9.15 R11: finite display format (dates/numbers) */
  output_format?: FieldOutputFormat | null;
}
export interface ValidatorSpec {
  type: string; field?: string | null; pattern?: string | null;
  target?: string | null; parts: string[];
}
export interface SkillRef {
  skill_code: string; version: number | null;
}
export interface CategorySpec {
  id: string; doc_type: string; recognition_instruction: string;
  is_other: boolean;
  handler: "inline" | "existing_skill" | "classify_only";
  fields: FieldSpec[];
  validators: ValidatorSpec[];
  additional_rules: string;
  output_shape: "object" | "list";
  skill_ref: SkillRef | null;
}
export interface Artifact {
  artifact_id: string; file_id: string; doc_index: number | null;
  action: "rename" | "split"; name: string;
  status: "ready" | "error" | "pending"; error: string | null;
  size: number | null; sha256: string; searchable: boolean;
  created_at: string;
}
export interface OutputConfig {
  enabled: boolean; action: "off" | "rename" | "split";
  naming_rule: string; searchable_pdf: boolean;
}
export interface SkillPackage {
  skill_code: string; name: string; description: string; kind: string;
  doc_type_hint: string;
  /** 9.15 DSL v2: absent on v1 rows until re-saved by the editor */
  schema_version?: number;
  extraction_channel?: "model" | "rules_first";
  processing_mode?: "balanced" | "fast";
  include_markdown?: boolean;
  vision_first?: boolean;
  skill_mode?: "standard" | "advanced";
  document_layout?: "single" | "mixed" | "same_type_independent" | "same_type_continuous";
  classification_rules?: string;
  categories?: CategorySpec[];
  output_shape?: "object" | "list";
  output?: OutputConfig;
  system_prompt: string; fields: FieldSpec[];
  few_shot: { input_excerpt: string; expected_output: Record<string, unknown> }[];
  validators: ValidatorSpec[];
  review_policy: { mode: string; confidence_threshold: number };
  model_binding: { extractor: string; fallback: string | null; challenger: string | null;
                   /** advanced mode: classification model; empty = extractor (F-01) */
                   classifier?: string | null };
  parser: string | null; additional_rules: string;
}
export interface SkillDetail {
  skill_code: string; name: string; kind: string; state: string;
  versions: { version: number; status: string; changelog: string;
              created_at?: string }[];
  selected_version: number | null;
  latest_package: SkillPackage | null;
}
export interface HomeStats {
  remaining_credits: number; used_credits: number; today_usage: number;
  passed_pages: number; passed_docs: number; pending_verification: number;
  queued: number; processing: number; today_completed: number;
}
export interface FileRow {
  can_review: boolean;
  file_id: string; transaction_id: string; file_name: string; skill_code: string;
  /** 9.15 R20: skill display name (falls back to the code server-side) */
  skill_name?: string | null;
  /** 9.15 R21 initiator snapshot (fixed at submit time) */
  initiator_type?: string | null;      // user | api_key | anonymous | unknown
  initiator_label?: string | null;     // null on legacy rows → UI renders "—"
  type: string; size: number | null; page_count: number; status: string;
  created_at: string; updated_at: string | null; verified_by: string | null;
  error: string | null;
  /** pipeline finished stamp + duration (需求1: 任务页处理速度) */
  processed_at: string | null; processing_seconds: number | null;
  child_count: number; pending_children: number; status_counts: Record<string, number>;
}
export interface FilesPage {
  total: number; page: number; page_size: number; total_pages: number; data: FileRow[];
}
/** Operation-log row (audit_log): one append-only entry per audited action. */
export interface AuditRow {
  id: string; actor: string; action: string;
  detail: Record<string, unknown> | null; created_at: string;
}
export interface AuditPage { total: number; page: number; limit: number; data: AuditRow[] }
/** Task-list narrowing (P09). One field per column of the task table, so the
 *  UI can sit each control on the column it narrows. Dates are inclusive
 *  `YYYY-MM-DD` days; `verify` ∈ verified | error | none.
 *  Enumeration columns are multi-select (2026-10-15): they carry the picked
 *  values and each one is sent as its own repeated query param. */
export interface FileFilters {
  source?: "manual" | "api";
  status?: string[]; q?: string; skill_code?: string[];
  /** 发起人 column filter: `user:<label>` / `api_key:<label>` / `unknown` /
   *  `anonymous` — the same values the /files/initiators options carry. */
  initiator?: string[];
  file_name?: string; file_type?: string[];
  pages_min?: number; pages_max?: number; verify?: string[];
  date_from?: string; date_to?: string;
  updated_from?: string; updated_to?: string;
}
/** One selectable 发起人 value with its ledger row count. */
export interface InitiatorOption {
  value: string; label: string;
  type: "user" | "api_key" | "anonymous" | "unknown" | string;
  count: number;
}
export interface SmtpInfo {
  configured: boolean; has_password?: boolean; host?: string; port?: number;
  security?: string; username?: string; from_addr?: string; from_name?: string;
  reply_to?: string;
}
export interface DryRunEntry {
  provider: string; ok: boolean; result?: Record<string, FieldCell>;
  usage?: Record<string, number | string>; error?: string;
  /** page rasters sent with this run; >0 means it was a multimodal call */
  vision_pages?: number;
  /** why a vision-capable channel still ran text-only (unrenderable sample) */
  note?: string;
}

// —— /detect: seal/signature visual detection (design 2026-08-07) ——
export interface DetectRegion {
  page: number; label: string; score: number;
  x: number; y: number; w: number; h: number;   // percent (masking contract)
  bbox_px: number[];                            // page pixels (overlay contract)
  mask: number[][] | null;
}
export interface DetectResult {
  page_count: number;          // total pages in the document
  pages_scanned: number;       // rasterized+detected pages (≤100)
  truncated: boolean;          // true => pages past the cap were NOT examined
  detector: string;
  pages: { page: number; width: number; height: number }[];
  regions: DetectRegion[]; misses: string[];
}
/** DetectRegion + the raster page dims its bbox_px lives in, so DocStage can
 *  rescale into the UDR viewBox (detect rasters at 200 DPI, UDR pages may be
 *  PDF points — the two pixel spaces differ by a constant factor per page). */
export interface RegionOverlay extends DetectRegion {
  pageWidth: number; pageHeight: number;
}

/** One locatable thing on the document stage: a scalar field or a table cell.
 *  `key` is the selection identity shared by the canvas and the field pane so
 *  clicking either side highlights the other (P02). */
export interface StageBox {
  key: string; page: number; bbox: number[]; label: string;
}

/** Provider/parser catalogue for the skill editor's model + parser pickers.
 *  Read-only and non-admin: names and model ids only, never key material —
 *  the settings page stays the admin-gated surface. `custom` marks a channel
 *  registered from the console rather than shipped in providers.yaml. */
export interface SkillOptions {
  providers: { name: string; model: string; active: boolean;
               custom: boolean; vision: boolean }[];
  fallback_chain: string[];
  /** `custom` + `model`: a console-registered recognition engine (2026-11-20),
   *  type "custom_ocr" — reads the skill's scans and images */
  parsers: { name: string; type: string; description: string | null;
             custom?: boolean; model?: string }[];
}

/** Last connection test of a model channel (2026-11-20), drawn as a dot:
 *  ok = green, fail = red, untested / stale (config changed since) = grey. */
export interface ChannelStatus {
  state: "ok" | "fail" | "untested" | "stale";
  at?: string; latency_ms?: number; error?: string; model?: string;
}

/** A console-registered model channel. The key is never returned — `has_key`
 *  is all the UI ever learns about it. */
export interface CustomProvider {
  name: string; model: string; base_url: string;
  vision: boolean; has_key: boolean;
  /** endpoint takes no auth at all (self-hosted vLLM, internal gateway) */
  no_key: boolean;
  extra_body: Record<string, unknown>;
  /** recognition engine: pickable as a skill's parser; `ocr_prompt` "" = platform brief */
  ocr: boolean; ocr_prompt: string;
  status: ChannelStatus;
}

export interface LoginResult {
  access_token: string; token_type: string; role: string;
  tenant_id: string; email: string; must_change_password: boolean;
}

// —— billing (§12) ——
export interface BillingAccount {
  tenant_id: string; plan: string | null;
  paid_balance: number; gift_balance: number; frozen: number; available: number;
  mode: string; byok: boolean;
  rates: Record<string, number>; rates_byok: Record<string, number>;
  gift_review_threshold: number; gift_monthly_cap: number;
}
export interface LedgerRow {
  id: string; kind: string; bucket: string; amount: number;
  transaction_id: string | null; note: string;
  balance_snapshot: number | null; created_at: string | null;
}
export interface GiftRequestRow {
  id: string; target_tenant_id: string; amount: number; campaign: string;
  reason: string; requested_by: string; status: string;
  decided_by: string | null; created_at: string | null;
}

/** structured binary-fetch failure (WP1): HTTP status plus the API's business
 *  code when it answered with a JSON detail object ({code, message}) — callers
 *  can tell "original gone for good" apart from a transient failure */
export class FetchBlobError extends Error {
  readonly status: number;
  readonly code: string;
  constructor(status: number, code: string, message: string) {
    super(message);
    this.name = "FetchBlobError";
    this.status = status;
    this.code = code;
  }
}

/** authenticated binary fetch — <img>/pdf.js/anchor can't carry the Bearer */
async function fetchBinary(url: string, signal?: AbortSignal): Promise<Response> {
  const headers: Record<string, string> = { "X-Tenant-Id": "default" };
  if (session.token) headers["Authorization"] = `Bearer ${session.token}`;
  const resp = await fetch(url, { headers, signal });
  if (resp.status === 401 && session.authRequired) {
    clearSession();
    window.location.hash = "#/login";
    throw new FetchBlobError(401, "", i18n.global.t("api.session-expired"));
  }
  if (!resp.ok) {
    // WP1: the API usually has something useful to say (original_missing, a
    // 422 hint) — read a string detail or a {code,message} object and keep
    // the HTTP status; raw server internals / disk paths never reach the UI
    let code = "";
    let msg = i18n.global.t("api.download-failed", { status: resp.status });
    try {
      const detail = (await resp.json())?.detail;
      if (typeof detail === "string" && detail) msg = _detailText(detail);
      else if (detail && typeof detail === "object") {
        code = String(detail.code ?? "");
        msg = _detailText(detail) || msg;
      }
    } catch { /* non-JSON body: keep the generic line */ }
    throw new FetchBlobError(resp.status, code, msg);
  }
  return resp;
}

export async function fetchBlob(url: string, opts?: { signal?: AbortSignal }): Promise<Blob> {
  return (await fetchBinary(url, opts?.signal)).blob();
}

export async function fetchImagePreview(url: string, signal: AbortSignal) {
  const resp = await fetchBinary(url, signal);
  const w = Number(resp.headers.get("X-Preview-Width"));
  const h = Number(resp.headers.get("X-Preview-Height"));
  const originalSize = Number.isSafeInteger(w) && w > 0 && Number.isSafeInteger(h) && h > 0
    ? { w, h } : null;
  return { blob: await resp.blob(), originalSize };
}

/** authenticated download-to-disk (export links) */
export async function downloadFile(url: string, filename: string): Promise<void> {
  const blob = await fetchBlob(url);
  const obj = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = obj;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(obj);
}

export const api = {
  // upload surface: capability contract + submission + transaction polling
  formats: () => req<UploadLimits>("GET", "/api/v1/formats"),
  submitProcess: (files: File[], skillCode: string,
                  onProgress?: (sent: number, total: number) => void) => {
    const f = new FormData();
    for (const file of files) f.append("files", file, file.name);
    f.append("skill_code", skillCode);
    return reqUpload<SubmitResult>("/api/v1/process", f, onProgress);
  },
  txnStatus: (id: string) => req<TxnStatus>("GET", `/api/v1/status/${id}`),
  // review workbench
  queue: () => req<QueueItem[]>("GET", "/api/v1/review/queue"),
  detail: (id: string) => req<ReviewDetail>("GET", `/api/v1/review/${id}`),
  lock: (id: string) => req("POST", `/api/v1/review/${id}/lock`),
  unlock: (id: string) => req("POST", `/api/v1/review/${id}/unlock`),
  assign: (id: string, assignee: string) =>
    req("POST", `/api/v1/review/${id}/assign`, { assignee }),
  patchFields: (id: string, edits: FieldEdit[], expected_revision?: number) =>
    req("PATCH", `/api/v1/review/${id}/fields`, { edits, expected_revision }),
  addRecord: (id: string, expected_revision?: number) =>
    req<{ record_index: number }>("POST", `/api/v1/review/${id}/records`, { expected_revision }),
  deleteRecord: (id: string, record: number, expectedRevision?: number) =>
    req("DELETE", `/api/v1/review/${id}/records/${record}${expectedRevision === undefined ? "" : `?expected_revision=${expectedRevision}`}`),
  confirm: (id: string) => req("POST", `/api/v1/review/${id}/confirm`, { comment: "" }),
  reject: (id: string) => req("POST", `/api/v1/review/${id}/reject`, { comment: "" }),
  downloadOriginal: (id: string, filename: string) =>
    downloadFile(`/api/v1/files/${id}/download?save=1`, filename),
  downloadUrl: (id: string) => `/api/v1/files/${id}/download`,
  /** renderable original for the review left pane: Office files come back as
   *  a server-converted PDF (需求3), PDF/images stream as-is */
  previewUrl: (id: string) => `/api/v1/files/${id}/preview`,
  // skill studio (batch D)
  skillDetail: (code: string, version?: number) =>
    req<SkillDetail>("GET",
      `/api/v1/skills/${code}${version ? `?version=${version}` : ""}`),
  skillDelete: (code: string) => req("DELETE", `/api/v1/skills/${code}`),
  /** WP4 (P19-23): enable/disable without touching versions */
  skillSetState: (code: string, action: "disable" | "enable") =>
    req<{ skill_code: string; state: string }>(
      "PATCH", `/api/v1/skills/${code}/state`, { action }),
  /** bring an archived (soft-deleted) skill back (需求7) */
  skillRestore: (code: string) =>
    req<{ skill_code: string; state: string }>("POST", `/api/v1/skills/${code}/restore`),
  /** delete exactly one draft version — history is immutable (需求8) */
  skillDeleteVersion: (code: string, version: number) =>
    req("DELETE", `/api/v1/skills/${code}/versions/${version}`),
  skillCreate: (pkg: SkillPackage, changelog = "") =>
    req("POST", "/api/v1/skills", { package: pkg, changelog }),
  skillNewDraft: (code: string, pkg: SkillPackage, changelog = "") =>
    req<{ version: number }>("POST", `/api/v1/skills/${code}/versions`,
                             { package: pkg, changelog }),
  /** Save into the draft being edited. "保存" must not mint a version — only
   *  「新建版本」and publishing move the version pointer (P04). */
  skillSaveDraft: (code: string, version: number, pkg: SkillPackage, changelog = "") =>
    req<{ version: number; status: string; warnings?: string[] }>(
      "PUT", `/api/v1/skills/${code}/versions/${version}`,
      { package: pkg, changelog }),
  skillOptions: () => req<SkillOptions>("GET", "/api/v1/skills/model-options"),
  skillPublish: (code: string, version: number) =>
    req("POST", `/api/v1/skills/${code}/versions/${version}/publish`),
  skillPackageExport: (code: string, version: number) =>
    req<{ file_name: string; content_base64: string; passphrase: string;
          sha256: string; size: number }>(
      "POST", "/api/v1/skill-packages/export", { skill_code: code, version }),
  skillPackageImportPreview: (file: File, passphrase: string) => {
    const fd = new FormData();
    fd.append("zip_file", file);
    fd.append("passphrase", passphrase);
    return reqForm<{
      import_token: string; sha256: string;
      skill: { code: string; name: string; kind: string; version: number;
               status: string; mode: string; processing_mode: string;
               field_count: number; category_count: number };
      conflicts: { code: string; name: string; state: string;
                   recoverable: boolean }[];
      missing_channels: string[]; available_channels: string[];
      references: { category_id: string; doc_type: string;
                    skill_code: string; version: number | null }[];
    }>("/api/v1/skill-packages/import/preview", fd);
  },
  skillPackageImportCommit: (payload: {
    import_token: string; sha256: string;
    channel_map?: Record<string, string>;
    ref_map?: Record<string, string>;
    conflict: "rename" | "overwrite";
    new_code?: string; new_name?: string; overwrite_target?: string; }) =>
    req<{ skill_code: string; version: number; status: string }>(
      "POST", "/api/v1/skill-packages/import/commit", payload),
  skillExportUrl: (code: string, version?: number) =>
    `/api/v1/skills/${code}/export${version ? `?version=${version}` : ""}`,
  /** built-in starter templates: the gallery that replaces a blank editor */
  skillTemplates: () =>
    req<{ templates: SkillTemplate[] }>("GET", "/api/v1/skills/templates"),
  /** instantiate a template as a draft skill (server derives a per-tenant code) */
  skillTemplateImport: (id: string) =>
    req<{ skill_code: string; version: number; name: string }>(
      "POST", `/api/v1/skills/templates/${id}/import`),
  skillImport: (file: File) => {
    const f = new FormData();
    f.append("file", file);
    return reqForm<{ skill_code: string; version: number }>("/api/v1/skills/import", f);
  },
  skillProbe: (file: File, provider?: string) => {
    const f = new FormData();
    f.append("file", file);
    if (provider) f.append("provider", provider);
    return reqForm<{ doc_type: string; fields: FieldSpec[]; provider_used: string }>(
      "/api/v1/skills/probe", f);
  },
  skillDraftFromText: (text: string) =>
    req<{ doc_type: string; fields: FieldSpec[]; provider_used: string }>(
      "POST", "/api/v1/skills/draft-from-text", { text }),
  skillEnrich: (fields: FieldSpec[], doc_type = "") =>
    req<{ fields: { name: string; instruction: string;
                    columns?: { name: string; instruction: string }[] }[];
          provider_used: string }>(
      "POST", "/api/v1/skills/draft-enrich", { fields, doc_type }),
  skillDraftFromTable: (file: File) => {
    const f = new FormData();
    f.append("file", file);
    return reqForm<{ fields: FieldSpec[] }>("/api/v1/skills/draft-from-table", f);
  },
  skillDryRun: (file: File, pkg: SkillPackage, providers: string[]) => {
    const f = new FormData();
    f.append("file", file);
    f.append("package", JSON.stringify(pkg));
    f.append("providers", providers.join(","));
    return reqForm<{ runs: DryRunEntry[] }>("/api/v1/skills/dry-run", f);
  },
  goldenAdd: (code: string, file: File, expected: Record<string, string>) => {
    const f = new FormData();
    f.append("file", file);
    f.append("expected", JSON.stringify(expected));
    return reqForm(`/api/v1/skills/${code}/golden`, f);
  },
  goldenCheck: (code: string, version: number) =>
    req<{ samples: number; avg_match_rate?: number; note?: string;
          reports?: { ok: boolean; match_rate?: number; error?: string;
                      diffs?: Record<string, { expected: string; got: string }> }[] }>(
      "POST", `/api/v1/skills/${code}/versions/${version}/golden-check`),
  // data & stats
  skills: () => req<SkillInfo[]>("GET", "/api/v1/skills"),
  /** roster of one lifecycle bucket; "deleted" is the delete archive (需求7) */
  skillsByState: (state: "active" | "disabled" | "deleted") =>
    req<SkillInfo[]>("GET", `/api/v1/skills?state=${state}`),
  cabinet: (skill: string) =>
    req<{ rows: Record<string, string>[] }>("GET", `/api/v1/cabinet/${skill}`),
  cabinetCsvUrl: (skill: string) => `/api/v1/cabinet/${skill}/export.csv`,
  stats: () => req<{ skills: SkillStat[] }>("GET", "/api/v1/stats/skills"),
  homeStats: (source?: string) => req<HomeStats>("GET", `/api/v1/stats/home${source ? `?source=${source}` : ""}`),
  usageStats: (days: number, skill_code?: string) =>
    req<{ by_day: { date: string; credits: number }[];
          by_skill: { skill_code: string; credits: number }[] }>(
      "GET", `/api/v1/stats/usage?days=${days}${skill_code ? `&skill_code=${skill_code}` : ""}`),
  /** Task ledger with server-side filtering (P09): all narrowing happens in SQL
   *  so paging counts stay honest — never fetch-all-then-filter-in-the-browser. */
  files: (page: number, f: FileFilters = {}) => {
    const q = new URLSearchParams({ page: String(page), page_size: "20" });
    for (const [k, v] of Object.entries(f)) {
      if (v === undefined || v === null || v === "") continue;
      // a multi-select column sends one repeated param per picked value; the
      // server unions them (`?skill_code=a&skill_code=b`)
      for (const pick of Array.isArray(v) ? v : [v])
        if (pick !== "") q.append(k, String(pick));
    }
    return req<FilesPage>("GET", `/api/v1/files?${q}`);
  },
  /** 发起人 filter vocabulary for this tenant (2026-09-19): distinct initiator
   *  values with row counts, over the same population the ledger shows. */
  initiators: (source?: string) =>
    req<{ initiators: InitiatorOption[] }>("GET", `/api/v1/files/initiators${source ? `?source=${source}` : ""}`),
  /** Admin-only hard delete of one task (root file + its split children, the
   *  recognition result and every generated output). The server enforces the
   *  role; the UI only hides the button. */
  deleteTask: (fileId: string) =>
    req<{ file_id: string; transaction_id: string;
          deleted_children: number; deleted_blobs: number }>(
      "DELETE", `/api/v1/files/${fileId}`),
  // seal/signature detection (pure compute, no billing — /locate's visual twin)
  detect: (file: Blob, fileName: string, kinds = "seal,signature") => {
    const f = new FormData();
    f.append("file", file, fileName);
    f.append("kinds", kinds);
    return reqForm<DetectResult>("/api/v1/detect", f);
  },
  // —— 9.15 WP3: skill studio samples + combined field generation ——
  studioUploadSample: async (file: File, skillCode?: string, parser?: string | null) => {
    if (file.size > DEFAULT_UPLOAD_LIMITS.max_size_mb * 1024 * 1024) {
      throw new LocalizedApiError({ key: "api.sample_too_large" });
    }
    const f = new FormData();
    f.append("file", file);
    if (skillCode) f.append("skill_code", skillCode);
    if (parser === "mineru-cloud") f.append("defer_parse", "true");
    return reqForm<{ id: string; file_name: string; pages: {
      page_no: number; width: number; height: number }[];
      parse_error: string | null }>("/api/v1/studio/samples", f);
  },
  studioAdoptSample: (id: string, skillCode: string) =>
    req<{ id: string; skill_code: string }>(
      "PATCH", `/api/v1/studio/samples/${id}`, { skill_code: skillCode }),
  studioSamples: (skillCode?: string) =>
    req<{ samples: { id: string; file_name: string; skill_code: string | null;
                     created_at: string }[] }>(
      "GET", `/api/v1/studio/samples${skillCode ? `?skill_code=${skillCode}` : ""}`),
  studioDeleteSample: (id: string) => req("DELETE", `/api/v1/studio/samples/${id}`),
  // —— 9.15 WP5: Playground test runs (§3.5 documents view) ——
  studioCreateRun: (payload: { skill_code: string; version?: number;
                               sample_ids: string[] }) =>
    req<{ transaction_id: string;
          runs: { run_id: string; sample_id: string; file_id: string | null;
                  status: string }[] }>("POST", "/api/v1/studio/runs", payload),
  studioRuns: (params: { skill_code?: string; sample_id?: string }) => {
    const q = new URLSearchParams();
    if (params.skill_code) q.set("skill_code", params.skill_code);
    if (params.sample_id) q.set("sample_id", params.sample_id);
    const qs = q.toString();
    return req<{ runs: { run_id: string; skill_code: string; version: number;
                         sample_id: string; transaction_id: string;
                         file_id: string | null; status: string;
                         processing_mode: string; duration_ms: number | null;
                         created_by: string; created_at: string }[] }>(
      "GET", `/api/v1/studio/runs${qs ? `?${qs}` : ""}`);
  },
  studioRun: (runId: string) =>
    req<{ s4?: OrderObservation; s5_review?: { status: string; revision: number; corrections: number; snapshot: string };
          run_id: string; version: number; processing_mode: string;
          status: string; duration_ms: number | null; transaction_id: string;
          file_id: string | null; transaction_status: string | null }>(
      "GET", `/api/v1/studio/runs/${runId}`),
  namingPreview: (payload: { pattern: string; searchable_pdf: boolean;
                             action?: string; fields?: string[];
                             sample_id?: string;
                             sample?: Record<string, unknown> }) =>
    req<{ ok: boolean; preview: string; appended_ext: boolean;
          normalized_pattern: string;
          errors: { path: string; token: string; message: string }[];
          tokens: string[]; available_tokens?: string[];
          field_names?: string[]; sample_source?: string }>(
      "POST", "/api/v1/studio/naming-preview", payload),
  fileArtifacts: (fileId: string) =>
    req<{ artifacts: Artifact[] }>("GET", `/api/v1/files/${fileId}/artifacts`),
  txnArtifacts: (txnId: string) =>
    req<{ artifacts: Artifact[] }>("GET", `/api/v1/transactions/${txnId}/artifacts`),
  artifactDownload: (id: string, name: string) =>
    downloadFile(`/api/v1/artifacts/${id}/download`, name),
  txnDocuments: (txnId: string) =>
    req<TxnDocuments>("GET", `/api/v1/transactions/${txnId}/documents`),
  referenceSkills: (exclude?: string) =>
    req<{ skills: { skill_code: string; name: string; published_version: number;
                     field_count: number;
                     fields: { name: string; type: string; instruction: string }[];
                     /** F-01: the referenced skill's own model / channel */
                     extractor?: string; extraction_channel?: string;
                     updated_at?: string }[] }>(
      "GET", `/api/v1/studio/reference-skills${exclude ? `?exclude=${exclude}` : ""}`),
  studioSampleFileUrl: (id: string) => `/api/v1/studio/samples/${id}/file`,
  generateFields: (body: { sample_id?: string; description?: string;
                           provider?: string; parser?: "mineru-cloud" }) =>
    req<{ fields: FieldSpec[]; examples: Record<string, string>;
          pages: { page_no: number; width: number; height: number }[];
          provider_used: string }>("POST", "/api/v1/studio/generate-fields", body),

  // account (§11.8)
  login: (email: string, password: string, tenantId?: string) =>
    req<LoginResult>("POST", "/api/v1/auth/login", { email, password, tenant_id: tenantId }),
  forgot: (email: string) => req("POST", "/api/v1/auth/forgot", { email }),
  reset: (token: string, password: string) =>
    req("POST", "/api/v1/auth/reset", { token, password }),
  activate: (token: string, password: string) =>
    req("POST", "/api/v1/auth/activate", { token, password }),
  changePassword: (old_password: string, new_password: string) =>
    req("POST", "/api/v1/auth/change-password", { old_password, new_password }),
  // admin: users & platform settings (batch E)
  listUsers: () => req<UserRow[]>("GET", "/api/v1/auth/users"),
  transferTenants: () => req<TransferTenant[]>("GET", "/api/v1/auth/transfer-tenants"),
  registerTransferTenant: (id: string, name: string) =>
    req<TransferTenant>("POST", "/api/v1/auth/transfer-tenants", { id, name }),
  transferUser: (userId: string, tenantId: string) =>
    req("POST", `/api/v1/auth/users/${userId}/transfer`, { tenant_id: tenantId }),
  createUser: (email: string, password: string, role: string) =>
    req("POST", "/api/v1/auth/users", { email, password, role }),
  invite: (email: string, role: string) =>
    req("POST", "/api/v1/auth/invite", { email, role }),
  patchUser: (id: string, patch: { active?: boolean; role?: string; api_grants?: ApiGrants | null }) =>
    req("PATCH", `/api/v1/auth/users/${id}`, patch),
  // 2026-09-09: admin resets a user's password (SMTP-less); the account must
  // change it on next login and every older session dies with the reset
  resetUserPassword: (id: string, password: string) =>
    req("POST", `/api/v1/auth/users/${id}/reset-password`, { password }),
  // operation log: admin view over the append-only audit trail
  auditActors: () => req<{ actors: string[] }>("GET", "/api/v1/audit/actors"),
  apiCalls: (p: Record<string, string>) => req<{ total: number; data: ApiCallRow[] }>("GET", `/api/v1/api-calls?${new URLSearchParams(Object.fromEntries(Object.entries(p).filter(([,v]) => v)))}`),
  auditLogs: (p: { actor?: string; date_from?: string; date_to?: string; q?: string; action?: string; page?: number; limit?: number }) =>
    req<AuditPage>("GET",
      `/api/v1/audit/logs?${new URLSearchParams(
        Object.fromEntries(Object.entries(p).filter(([, v]) => v != null && v !== "")
          .map(([k, v]) => [k, String(v)]))).toString()}`),
  getSmtp: () => req<SmtpInfo>("GET", "/api/v1/settings/smtp"),
  putSmtp: (cfg: Record<string, unknown>) => req<SmtpInfo>("PUT", "/api/v1/settings/smtp", cfg),
  testSmtp: (to: string) => req("POST", "/api/v1/settings/smtp/test", { to }),
  // console-registered channels (name + base_url + key); key is write-only
  listCustomProviders: () =>
    req<{ providers: CustomProvider[] }>("GET", "/api/v1/settings/custom-providers"),
  putCustomProvider: (name: string, body: { base_url: string; model?: string;
                                            api_key?: string; no_key?: boolean;
                                            vision?: boolean;
                                            extra_body?: Record<string, unknown>;
                                            ocr?: boolean; ocr_prompt?: string }) =>
    req<CustomProvider>("PUT",
      `/api/v1/settings/custom-providers/${encodeURIComponent(name)}`, body),
  /** Read-only probe: GET {base_url}/models on the endpoint, ids sorted.
   *  Nothing is stored; the key is used for this one call only. */
  discoverModels: (body: { base_url: string; api_key?: string; no_key?: boolean }) =>
    req<{ base_url: string; models: string[] }>(
      "POST", "/api/v1/settings/custom-providers/discover-models", body),
  deleteCustomProvider: (name: string) =>
    req("DELETE", `/api/v1/settings/custom-providers/${encodeURIComponent(name)}`),
  /** a recognition engine answers with the text it read (`reply` is a string,
   *  no usage); a chat channel with its JSON reply + usage */
  testCustomProvider: (name: string) =>
    req<{ provider: string; ok: boolean; model: string;
          reply: Record<string, unknown> | string; usage?: Record<string, number>;
          status: ChannelStatus }>(
      "POST", `/api/v1/settings/custom-providers/${encodeURIComponent(name)}/test`),
  listProviders: () => req<{ providers: { name: string; model: string; active: boolean;
                                          platform_key: boolean; byok_set: boolean;
                                          status: ChannelStatus }[] }>(
    "GET", "/api/v1/settings/providers"),
  /** one real minimal call against a platform channel; the result feeds its dot */
  testProvider: (name: string) =>
    req<{ provider: string; ok: boolean; model: string;
          reply: Record<string, unknown>; usage: Record<string, number>;
          status: ChannelStatus }>(
      "POST", `/api/v1/settings/providers/${encodeURIComponent(name)}/test`),
  listApiKeys: () => req<{ id: string; name: string; prefix: string; active: boolean;
                           quota_mode: string; allocated_balance: number;
                           allocated_frozen: number; created_at: string | null;
                           /** 9.15 WP2: kind/owner/scope/last-use */
                           key_type: string;
                           owner: { user_id: string; email: string | null } | null;
                           allowed_skill_codes: string[] | null;
                           last_used_at: string | null }[]>(
    "GET", "/api/v1/settings/api-keys"),
  keyQuotaMode: (id: string, mode: string) =>
    req("PUT", `/api/v1/settings/api-keys/${id}/quota`, { mode }),
  keyAllocate: (id: string, amount: number) =>
    req<{ allocated_balance: number; allocated_frozen: number }>(
      "POST", `/api/v1/settings/api-keys/${id}/allocate`, { amount }),
  // billing (§12): visibility + platform money ops
  billingAccount: () => req<BillingAccount>("GET", "/api/v1/billing/account"),
  billingLedger: (offset = 0, limit = 20, kind?: string) =>
    req<{ total: number; items: LedgerRow[] }>(
      "GET", `/api/v1/billing/ledger?offset=${offset}&limit=${limit}${kind ? `&kind=${kind}` : ""}`),
  billingConfig: (patch: Record<string, unknown>) =>
    req("PUT", "/api/v1/billing/config", patch),
  billingTopup: (amount: number, voucher_ref: string, note = "") =>
    req<{ available: number }>("POST", "/api/v1/billing/topup",
                               { amount, voucher_ref, note }),
  billingAdjust: (amount: number, bucket: string, reason: string) =>
    req<{ available: number }>("POST", "/api/v1/billing/adjust",
                               { amount, bucket, reason }),
  billingGift: (amount: number, campaign: string, reason: string) =>
    req<{ request_id: string; status: string }>(
      "POST", "/api/v1/billing/gift", { amount, campaign, reason }),
  billingGiftRequests: (status?: string) =>
    req<GiftRequestRow[]>(
      "GET", `/api/v1/billing/gift-requests${status ? `?status=${status}` : ""}`),
  billingGiftDecide: (id: string, decision: "approve" | "reject") =>
    req("POST", `/api/v1/billing/gift-requests/${id}/${decision}`),
  createApiKey: (name: string, keyType = "application",
                 allowedSkillCodes: string[] | null = null) =>
    req<{ id: string; name: string; prefix: string; key_type: string; api_key: string }>(
      "POST", "/api/v1/settings/api-keys",
      { name, key_type: keyType, allowed_skill_codes: allowedSkillCodes }),
  revokeApiKey: (id: string) => req("DELETE", `/api/v1/settings/api-keys/${id}`),
  // —— 9.15 WP2: personal agent keys (any logged-in user) ——
  myKeys: () => req<{ grants: ApiGrants; keys: { id: string; name: string; key_type: string;
                              key_prefix: string; scopes: string[];
                              allowed_skill_codes: string[] | null;
                              created_at: string | null;
                              last_used_at: string | null }[] }>(
    "GET", "/api/v1/me/api-keys"),
  createMyKey: (name: string, allowedSkillCodes: string[] | null = null, groups: string[] = ["process"]) =>
    req<{ id: string; name: string; key_prefix: string; scopes: string[];
          allowed_skill_codes: string[] | null; created_at: string | null;
          key: string }>(
      "POST", "/api/v1/me/api-keys",
      { name, allowed_skill_codes: allowedSkillCodes, groups }),
  revokeMyKey: (id: string) => req("DELETE", `/api/v1/me/api-keys/${id}`),
  oidcEnabled: () => req<{ enabled: boolean }>("GET", "/api/v1/auth/oidc/enabled"),
  getOidc: () => req<{ enabled: boolean; issuer?: string; client_id?: string;
                       has_secret?: boolean }>("GET", "/api/v1/settings/oidc"),
  putOidc: (cfg: { enabled: boolean; issuer: string; client_id: string;
                   client_secret?: string }) => req("PUT", "/api/v1/settings/oidc", cfg),
  putByok: (name: string, api_key: string) =>
    req("PUT", `/api/v1/settings/providers/${name}/key`, { api_key }),
  deleteByok: (name: string) => req("DELETE", `/api/v1/settings/providers/${name}/key`),
  get currentUser() { return session.email || localStorage.getItem("idp_user") || "reviewer-1"; },
};


export interface SourcePosition { page: number; bbox: number[] }
export interface OrderObservation {
  linked?: { invoice?: string; delivery?: string };
  mode: "observe" | "scan_pilot"; policy?: string; snapshot?: string; result_revision?: number;
  input_sha256?: string; package_hash?: string; header_M?: number | null;
  flags?: string[]; missing: string[]; issues?: {code: string; path: string}[];
  lines?: { path: string; price?: string; history_n: number; baseline: string | null;
    location?: SourcePosition | null; G: number | null; T: number | null;
    D: number | null; H: number | null; M: number | null }[];
  s5?: {
    char_floor?: number; weights?: number[]; engine?: {name: string; version: string};
    method?: string; anchor?: string; flags: string[]; missing: string[];
    final_route: "manual" | "auto"; original_review: boolean;
    locations: (SourcePosition & {role: string})[];
    attempts: {attempt: number; source_blocks?: number[]; P: number | null; R: number | null; N: number;
      risk: string; route: string; weak?: string[]; failed?: string[];
      features: Record<string, {C: number | null; Q?: number | null; O?: number | null;
        V?: number | null; M?: number | null; minimum?: number | null; bbox?: number[]}>}[];
  };
}
