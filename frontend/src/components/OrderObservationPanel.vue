<script setup lang="ts">
import { computed } from "vue";
import { useI18n } from "vue-i18n";
import type { OrderObservation, SourcePosition } from "../api";

const props = defineProps<{ report: OrderObservation }>();
const emit = defineEmits<{ locate: [position: SourcePosition] }>();
const { t, te } = useI18n();
function label(key: string): string {
  return te("orderObservation." + key) ? t("orderObservation." + key) : key;
}
const score = (v?: number | null, digits = 2) => v == null ? "—" : v.toFixed(digits);
const risk = computed(() => props.report.s5);
const scan = computed(() => props.report.mode === "scan_pilot");
const routeLabel = (v: string) => label(scan.value && v !== "recheck" ? "scan_" + v : v);
const reasons = computed(() => Array.from(new Set([
  ...(props.report.flags ?? []), ...props.report.missing,
  ...(risk.value?.flags ?? []), ...(risk.value?.missing ?? []),
  ...(risk.value?.original_review ? ["original"] : []),
])));
</script>

<template>
  <section class="observe" data-testid="order-observation">
    <header>
      <strong>{{ label("title") }}</strong>
      <small>{{ label(scan ? "scan" : "observe") }}</small>
      <b v-if="risk" :class="risk.final_route">{{ routeLabel(risk.final_route) }}</b>
    </header>
    <div v-if="reasons.length" class="reasons">
      <span v-for="item in reasons" :key="item">{{ label(item) }}</span>
    </div>
    <template v-if="report.lines?.length">
      <div class="caption">S4 · {{ label("header") }} <strong>{{ score(report.header_M) }}</strong></div>
      <div class="scroll">
        <table>
          <thead><tr><th v-for="name in ['row','price','baseline','history','diff','match']" :key="name">{{ label(name) }}</th></tr></thead>
          <tbody>
            <tr v-for="(row, i) in report.lines" :key="row.path"
                :class="{ flagged: report.issues?.some(issue => issue.path === row.path || issue.path.startsWith(row.path + '.')) }">
              <td>{{ i + 1 }}</td>
              <td><button v-if="row.location" type="button" :aria-label="t('orderObservation.look', { n: i + 1 })"
                    @click="emit('locate', row.location)">{{ row.price }}</button>
                <template v-else>{{ row.price || '—' }}</template></td>
              <td>{{ row.baseline ?? '—' }}</td><td>{{ row.history_n }}</td>
              <td>{{ row.D == null ? '—' : score(row.D * 100, 1) + '%' }}</td>
              <td><strong>{{ score(row.M) }}</strong></td>
            </tr>
          </tbody>
        </table>
      </div>
    </template>
    <template v-if="risk">
      <div class="caption">S5 · {{ label(scan ? "scanScore" : "text") }}</div>
      <div v-for="a in risk.attempts" :key="a.attempt" class="attempt">
        <strong>{{ t("orderObservation.round", {n: a.attempt}) }} · {{ label(a.risk) }}</strong>
        <span>{{ label("doc") }} {{ score(a.P, 3) }}</span>
        <span>{{ label("risk") }} {{ score(a.R, 3) }}</span>
        <span>{{ label("count") }} {{ a.N }}</span>
        <span>{{ routeLabel(a.route) }}</span>
        <small v-if="a.source_blocks">{{ t("orderObservation.reread", { n: a.source_blocks.length }) }}</small>
      </div>
      <template v-if="scan && risk.engine">
        <small>{{ risk.engine.name }} · {{ risk.engine.version }} · {{ label("charMin") }} {{ score(risk.char_floor) }}</small>
        <details v-for="a in risk.attempts" :key="'f'+a.attempt" :open="a.attempt === 1">
          <summary>{{ t('orderObservation.round', { n:a.attempt }) }} · {{ label("inputs") }}</summary>
          <div class="scroll score-grid">
            <table>
              <thead><tr><th v-for="n in ['field','Q','O','minChar','V','M','C']" :key="n">{{ label(n) }}</th></tr></thead>
              <tbody>
                <tr v-for="(f,key) in a.features" :key="key"
                  :class="{flagged: a.weak?.includes(key) || a.failed?.includes(key) || f.C == null}">
                  <td><button v-if="f.bbox" type="button" :data-field="key"
                    @click="emit('locate', {page:1,bbox:f.bbox})">{{ key }}</button>
                    <template v-else>{{ key }}</template></td>
                  <td>{{ score(f.Q) }}</td><td>{{ score(f.O,3) }}</td><td>{{ score(f.minimum,3) }}</td>
                  <td>{{ score(f.V,0) }}</td><td>{{ score(f.M) }}</td><td>{{ score(f.C,3) }}</td>
                </tr>
              </tbody>
            </table>
          </div>
        </details>
      </template>
      <div class="links">
        <button type="button" v-for="point in risk.locations" :key="point.role"
                @click="emit('locate', point)">{{ label(point.role === 'recheck' ? 'rechecked' : point.role) }}</button>
      </div>
    </template>
    <details v-if="report.snapshot">
      <summary>{{ label("detail") }}</summary>
      <div v-for="(row,i) in report.lines" :key="row.path">
        {{ t("orderObservation.rowEvidence", { n:i+1, g:score(row.G), h:score(row.H), t:score(row.T) }) }}
      </div>
      <div v-for="a in risk?.attempts" :key="a.attempt">
        {{ t("orderObservation.round", { n:a.attempt }) }} · {{ label("totalScore") }} {{ score(a.features.total?.C, 3) }}
      </div>
      <code v-if="report.linked?.invoice">{{ label("invoice") }} {{ report.linked.invoice.slice(0,12) }}</code>
      <code v-if="report.linked?.delivery">{{ label("delivery") }} {{ report.linked.delivery.slice(0,12) }}</code>
      <code>{{ report.policy }} · {{ label("SNAPSHOT") }} {{ report.snapshot.slice(0,12) }}</code>
      <code v-if="report.input_sha256">{{ label("INPUT") }} {{ report.input_sha256.slice(0,12) }} · v{{ report.result_revision }}</code>
    </details>
  </section>
</template>

<style scoped>
.observe { border: 1px solid var(--border); border-radius: 8px; padding: 12px 14px; font-size: 13px; line-height: 1.65; font-variant-numeric: tabular-nums; }
header, .attempt, .links, .reasons { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; }
header strong { font-size: 15px; }
small, .caption, details { color: var(--text-dim); font-size: 12px; }
header b { margin-left: auto; padding: 1px 8px; border-radius: 5px; }
.manual, .flagged { background: var(--bg-hover); color: #ffcf79; }
.auto { color: #79dcad; background: #193a33; }
.reasons { color: #ffcf79; margin-top: 6px; }
.caption { margin: 9px 0 4px; }
.scroll { overflow-x: auto; }
.score-grid { max-height: 210px; }
.score-grid th { position: sticky; top: 0; background: var(--bg-soft); }
table { border-collapse: collapse; width: 100%; white-space: nowrap; font-size: 12px; }
th, td { text-align: right; padding: 4px 6px; border-bottom: 1px solid var(--border); }
th { font-weight: 500; color: var(--text-dim); }
button { font: inherit; padding: 0; color: var(--accent); background: none; border: none; text-decoration: underline; text-underline-offset: 3px; cursor: pointer; }
.links, details { margin-top: 6px; }
summary { cursor: pointer; }
code { display: block; overflow-wrap: anywhere; }
</style>
