import { flushPromises, mount } from "@vue/test-utils";
import { createMemoryHistory, createRouter, RouterView } from "vue-router";
import { afterEach, expect, it, vi } from "vitest";
import { api, type SkillPackage } from "../api";
import { i18n } from "../i18n";
import SkillEditorView from "../views/SkillEditorView.vue";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllGlobals(); });

it("warns before uploading to MinerU and saves a Markdown-only draft without fields", async () => {
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  const draft: SkillPackage = {
    skill_code: "scan", name: "Scan", kind: "layout", include_markdown: true, fields: [],
    description: "", doc_type_hint: "", system_prompt: "", few_shot: [], validators: [],
    additional_rules: "", parser: "glm-ocr-cloud", model_binding: { extractor: "", fallback: null, challenger: null },
    review_policy: { mode: "never", confidence_threshold: 0 },
  };
  vi.spyOn(api, "skillDetail").mockResolvedValue({
    ...draft, state: "draft", selected_version: 1, latest_package: draft,
    versions: [{ version: 1, status: "draft", changelog: "" }],
  });
  const save = vi.spyOn(api, "skillSaveDraft").mockResolvedValue({ version: 1, status: "draft" });
  vi.spyOn(api, "skillOptions").mockResolvedValue({ providers: [], fallback_chain: [], parsers: [] });
  vi.spyOn(api, "referenceSkills").mockResolvedValue({ skills: [] });
  const router = createRouter({ history: createMemoryHistory(), routes: [
    { path: "/skills/:code", component: SkillEditorView, props: true },
  ] });
  await router.push("/skills/scan");
  const view = mount(RouterView, { global: { plugins: [router, i18n], stubs: { SamplePanel: true } } });
  try {
    await flushPromises();
    const warning = i18n.global.t("skillEditor.mineru_hint");
    expect(view.text()).not.toContain(warning);
    await view.get("input[list=dl-parsers]").setValue("mineru-cloud");
    expect(view.text()).toContain(warning);
    await view.get(".acts > button.primary").trigger("click");
    await flushPromises();
    expect(save.mock.calls[0][2]).toMatchObject({ parser: "mineru-cloud", include_markdown: true, fields: [] });
  } finally { view.unmount(); }
});

it("defers recognition for MinerU samples without changing other uploads", async () => {
  const request = vi.fn().mockImplementation(async () => Response.json({ id: "sample" }));
  vi.stubGlobal("fetch", request);
  const sample = new File(["sample"], "scan.pdf");
  await api.studioUploadSample(sample, "invoice", "mineru-cloud");
  await api.studioUploadSample(sample, "invoice", "glm-ocr-cloud");
  expect(request.mock.calls.map(([, init]) => init.body.get("defer_parse"))).toEqual(["true", null]);
});
