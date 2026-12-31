import { mount } from "@vue/test-utils";
import { expect, it } from "vitest";
import type { OrderObservation } from "../api";
import { i18n } from "../i18n";
import Panel from "../components/OrderObservationPanel.vue";

const location = { page: 1, bbox: [120, 20, 135, 40] };
const report: OrderObservation = {
  mode: "observe", missing: [], header_M: 0.7, flags: ["PRICE_DEVIATION"],
  lines: [{path: "lines[0]", price: "115.00", location, history_n: 5, baseline: "100.00",
           D: 0.15, M: 0.7, G: 1, H: 0.25, T: 1}],
  s5: { original_review: false, final_route: "manual", flags: ["PRICE_DEVIATION"], missing: [],
        attempts: [], locations: [{role: "corrected", ...location}] },
};
it("shows one copy of the alert and opens only the chosen source", async () => {
  i18n.global.locale.value = "zh";
  const wrapper = mount(Panel, { props: {report}, global: { plugins: [i18n] } });
  expect(wrapper.text()).toContain("15.0%");
  expect(wrapper.text()).toContain("建议人工复核");
  expect(wrapper.findAll(".reasons span")).toHaveLength(1);
  await wrapper.get("td button").trigger("click");
  await wrapper.get(".links button").trigger("click");
  expect(wrapper.emitted("locate")).toEqual([[location], [report.s5!.locations[0]]]);
  await wrapper.setProps({report: {mode: "observe", missing: ["SPLIT_UNSUPPORTED"]}});
  expect(wrapper.text()).not.toContain("115.00");
  expect(wrapper.text()).toContain("暂不支持拆分订单");
  expect(wrapper.find("button").exists()).toBe(false);
});

it("keeps zero OCR, missing quality and clickable pixel bounds distinct", async () => {
  i18n.global.locale.value = "zh";
  const scan: OrderObservation = { ...report, mode: "scan_pilot",
    s5: { ...report.s5!, engine: {name:"RapidOCR",version:"1"}, char_floor:.65,
      attempts:[{attempt:1, N:0, P:null, R:null, risk:"unknown", route:"manual",
        features:{ total:{O:0, minimum:0, Q:null, V:1, M:1, C:null, bbox:location.bbox} }}] }};
  const w = mount(Panel, {props:{report:scan},global:{plugins:[i18n]}});
  expect(w.text()).toContain("转入复核");
  expect(w.text()).not.toContain("仅观察");
  expect(w.get(".score-grid tbody").text()).toContain("—0.0000.000");
  await w.get("[data-field=total]").trigger("click");
  expect(w.emitted("locate")).toEqual([[{page:1,bbox:location.bbox}]]);
});
