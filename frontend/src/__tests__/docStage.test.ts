import { enableAutoUnmount, flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import * as api from "../api";
import DocStage from "../components/DocStage.vue";
import { i18n } from "../i18n";

const getDocument = vi.hoisted(() => vi.fn());
vi.mock("../pdfjs", () => ({
  PDFJS_ASSETS: {},
  loadPdfjs: async () => ({ getDocument }),
}));

let pixel: Uint8ClampedArray;
enableAutoUnmount(afterEach);
beforeEach(() => {
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  vi.spyOn(api, "fetchBlob").mockResolvedValue({ arrayBuffer: async () => new ArrayBuffer(1) } as Blob);
  pixel = new Uint8ClampedArray([0, 0, 0, 255]);
  vi.spyOn(HTMLCanvasElement.prototype, "getContext").mockReturnValue({
    getImageData: () => ({ data: pixel }),
  } as unknown as CanvasRenderingContext2D);
});
afterEach(() => {
  getDocument.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function pdf(numPages: number, paint: (page: number) => Promise<void> = async () => {}) {
  const render = vi.fn(paint);
  const doc = {
    numPages,
    getPage: async (page: number) => ({
      getViewport: () => ({ width: 600, height: 800 }),
      render: () => ({ promise: render(page), cancel() {} }),
    }),
  };
  getDocument.mockReturnValueOnce({ promise: Promise.resolve(doc), destroy() {} });
  return render;
}

function openStage() {
  return mount(DocStage, {
    props: { src: "/original", fileName: "a.pdf", pages: [], activeBox: null, activePage: 1, annotate: false },
    global: { plugins: [i18n] },
  });
}

it("clears the loading hint after the first page even if later pages are stalled", async () => {
  let finish!: () => void;
  const first = new Promise<void>(resolve => { finish = resolve; });
  const render = pdf(3, n => n === 1 ? first : new Promise(() => {}));
  const view = openStage();
  await flushPromises();
  expect(render).toHaveBeenCalledWith(1);
  expect(view.find(".hint.load").exists()).toBe(true);
  finish();
  await flushPromises();
  expect(view.find(".hint.load").exists()).toBe(false);
});

it("paints a requested distant page without rendering the whole PDF", async () => {
  const render = pdf(50);
  const view = openStage();
  view.vm.gotoPage(40);
  await flushPromises();
  expect(render).toHaveBeenNthCalledWith(1, 40);
  view.vm.gotoPage(15);
  await flushPromises();
  expect(render).toHaveBeenCalledWith(15);
  expect(render).not.toHaveBeenCalledWith(25);
});

it("ignores a late render failure from a superseded file", async () => {
  let fail!: (reason: Error) => void;
  const old = pdf(1, () => new Promise((_, reject) => { fail = reject; }));
  const current = pdf(1);
  const view = openStage();
  await flushPromises();
  expect(old).toHaveBeenCalledOnce();
  await view.setProps({ src: "/other", fileName: "b.pdf" });
  await flushPromises();
  expect(current).toHaveBeenCalledOnce();
  fail(new Error("old page failed"));
  await flushPromises();
  expect(view.find(".stage-error, .page-err, .hint.load").exists()).toBe(false);
});

it("warns on a blank single-page scan and repaints it on retry", async () => {
  pdf(1);
  pdf(1);
  pixel.fill(255);
  const view = openStage();
  await flushPromises();
  expect(view.find(".stage-error.warn").exists()).toBe(true);
  pixel[0] = 0;
  await view.get(".stage-error .primary").trigger("click");
  await flushPromises();
  expect(api.fetchBlob).toHaveBeenCalledTimes(2);
  expect(view.find(".stage-error, .hint.load").exists()).toBe(false);
});

it("uses the original pixel grid for a compact photo and keeps the preview on zoom failure", async () => {
  const preview = vi.spyOn(api, "fetchImagePreview").mockResolvedValue({
    blob: new Blob(), originalSize: { w: 3000, h: 2000 },
  });
  vi.stubGlobal("Image", class {
    naturalWidth = 1600;
    naturalHeight = 1067;
    decode() { return Promise.resolve(); }
  });
  vi.stubGlobal("URL", { createObjectURL: () => "blob:photo", revokeObjectURL: vi.fn() });
  const view = mount(DocStage, {
    props: { src: "/photo", imagePreviewSrc: "/preview?compact=true", fileName: "a.jpg",
      pages: [], activeBox: null, activePage: 1, annotate: false },
    global: { plugins: [i18n] },
  });
  await flushPromises();
  expect(preview).toHaveBeenCalledOnce();
  expect(api.fetchBlob).not.toHaveBeenCalled();
  expect(view.get(".page-inner").attributes("style")).toContain("width: 3000px");
  vi.mocked(api.fetchBlob).mockRejectedValueOnce(new Error("offline"));
  await view.get(".tools .hint").trigger("click");
  await flushPromises();
  expect(api.fetchBlob).toHaveBeenCalledWith("/photo", expect.anything());
  expect(view.get("img").attributes("src")).toBe("blob:photo");
  expect(view.get(".tools .hint").text()).toBe(i18n.global.t("docStage.retry_full_image"));
});

it("does not retry denied image previews against the download endpoint", async () => {
  vi.spyOn(api, "fetchImagePreview").mockRejectedValue(new api.FetchBlobError(404, "", "missing"));
  const view = mount(DocStage, {
    props: { src: "/photo", imagePreviewSrc: "/preview?compact=true", fileName: "a.jpg",
      pages: [], activeBox: null, activePage: 1, annotate: false },
    global: { plugins: [i18n] },
  });
  vi.spyOn(console, "error").mockImplementation(() => {});
  await flushPromises();
  expect(view.find(".stage-error").exists()).toBe(true);
  expect(api.fetchBlob).not.toHaveBeenCalled();
});
