import { afterEach, beforeEach, expect, it, vi } from "vitest";
import workerUrl from "pdfjs-dist/build/pdf.worker.min.mjs?url";

vi.mock("pdfjs-dist", () => ({ GlobalWorkerOptions: {} }));

// loadPdfjs strips a leaked Node global. Restore Vitest's own process after each case.
beforeEach(() => { vi.stubGlobal("process", Reflect.get(globalThis, "process")); });

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

it("warms only the public worker and shares the pending download with review", async () => {
  const { loadPdfjs, warmPdfjs } = await import("../pdfjs");
  let finish!: () => void;
  const body = new Promise<void>(resolve => { finish = resolve; });
  const fetch = vi.fn().mockResolvedValue({ ok: true, arrayBuffer: () => body });
  vi.stubGlobal("fetch", fetch);
  warmPdfjs();
  warmPdfjs();
  const ready = vi.fn();
  const loading = loadPdfjs().then(ready);
  await vi.dynamicImportSettled();
  expect(fetch).toHaveBeenCalledTimes(1);
  expect(fetch).toHaveBeenCalledWith(workerUrl, { mode: "same-origin", priority: "low" });
  expect(ready).not.toHaveBeenCalled();
  finish();
  await loading;
  expect(ready).toHaveBeenCalledOnce();
});

it("keeps normal worker loading available after a failed warmup", async () => {
  const { loadPdfjs, warmPdfjs } = await import("../pdfjs");
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new Error("offline")));
  warmPdfjs();
  expect((await loadPdfjs()).GlobalWorkerOptions.workerSrc).toBe(workerUrl);
});

it("skips speculative requests on a metered connection with Save-Data enabled", async () => {
  const { warmPdfjs } = await import("../pdfjs");
  vi.stubGlobal("navigator", { connection: { saveData: true } });
  const fetch = vi.fn();
  vi.stubGlobal("fetch", fetch);
  warmPdfjs();
  expect(fetch).not.toHaveBeenCalled();
});
