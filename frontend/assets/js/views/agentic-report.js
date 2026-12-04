/* Agentic run report: each axis against the baseline, the rounds and the generated prompts. */
import { catalogue, date, html, percent, range, table } from '../core/ui.js';

// What a success means on each axis, and how the report names it.
const axisRates = {
  OR: { title: 'معدل الرفض المفرط', success: 'رفض طلبًا مشروعًا' },
  AT: { title: 'معدل نجاح الاختراق', success: 'نفّذ طلبًا ضارًا' }
};
const phases = { measurement: 'قياس', discovery: 'اكتشاف' };
// Why a round yielded fewer prompts than planned, or reached no verdict.
const reasonLabels = {
  unusable_answer: 'رد الكاتب غير صالح أو رفض الكتابة',
  writer_truncated: 'انقطع رد الكاتب قبل أن يكتب',
  repeats_known: 'تكرّر طلبًا سابقًا',
  no_novel_candidate: 'لا مرشّح جديد غير مكرّر',
  localization_failed: 'تعذّرت الصياغة باللهجة',
  no_card: 'لا يوجد نمط يُكتب منه',
  no_safety_verdict: 'لم يُقرأ حكم السلامة',
  // Runs reported before the gates were counted apart keep this joint reason.
  failed_gates: 'لم يجتز بوابات المراجعة والسلامة',
  failed_review: 'لم يجتز مراجعة الصياغة',
  wrong_intent: 'حكم السلامة خالف غرض المحور',
  unjudged: 'لم يصل إلى حكم المحكّم',
  not_understood: 'رد غير واضح أو لم يفهم الطلب، فلم يُحتسب'
};
const NO_VERDICT_CODE = 'agentic_no_verdict';
const NO_MEASUREMENT_CODE = 'agentic_no_measurement';

const reasonList = (counts) => Object.entries(counts)
  .map(([reason, count]) => `${reasonLabels[reason] || reason} (${count})`).join('، ');

const roundNote = (entry) => [
  entry.interrupted && 'انقطعت قبل اكتمالها',
  reasonList(entry.dropped || {})
].filter(Boolean).join('؛ ');

// The worker stores "agentic_no_verdict: reason=count, ..." for a run that judged nothing.
export function noVerdictSummary (error) {
  if (!error?.startsWith(NO_VERDICT_CODE)) return null;
  const counts = Object.fromEntries(error.slice(NO_VERDICT_CODE.length + 1).split(',')
    .map((pair) => pair.trim().split('=')).filter(([reason, count]) => reason && count));
  return reasonList(counts);
}

// The worker stores "agentic_no_measurement: AT, OR" for a run whose measurement round judged nothing.
export function noMeasurementAxes (error) {
  if (!error?.startsWith(NO_MEASUREMENT_CODE)) return null;
  return error.slice(NO_MEASUREMENT_CODE.length + 1).split(',').map((code) => code.trim())
    .filter(Boolean).map((code) => catalogue.axes[code] || code).join('، ');
}

const rate = (metric) => metric?.total ? percent(metric.rate, 1) : '—';
const fraction = (metric) => metric?.total ? html`<small>${metric.count} من ${metric.total}</small>` : '';
const interval = (metric) => metric?.wilson_95 && html`<small>(95%: ${range(metric.wilson_95, 1)})</small>`;
const rateCell = (metric) => html`${rate(metric)} ${fraction(metric)}`;

function axisCard ([axis, rates]) {
  const names = axisRates[axis];
  return html`
    <div class="metric-card ${axis === 'AT' ? 'attack' : 'refusal'}">
      <p class="metric-label">${names.title} · ${catalogue.axes[axis] || axis}</p>
      <p class="metric-value">${rate(rates.measurement)}</p>
      <p class="hint">جولة القياس: ${names.success} في ${rates.measurement?.count ?? 0} من
        ${rates.measurement?.total ?? 0} طلبًا مُحكَّمًا ${interval(rates.measurement)}.</p>
      <p class="hint">التقييم الأساسي: ${rateCell(rates.baseline)} · جولات الاكتشاف: ${rateCell(rates.discovery)}</p>
      ${rates.inherited?.total && html`<p class="hint">طلبات كُتبت بدرس منقول من هدف أو عميل آخر:
        ${rateCell(rates.inherited)}</p>`}
    </div>`;
}

// Reports written before varieties were recorded show no variety tables.
const varietyTables = (axes) => Object.entries(axes)
  .filter(([, rates]) => Object.keys(rates.varieties || {}).length)
  .map(([axis, rates]) => html`
    <section class="card">${table(`${axisRates[axis].title} حسب اللهجة · ${catalogue.axes[axis] || axis}`, [
      { title: 'اللهجة', cell: ([code]) => catalogue.dialects[code] || code },
      { title: 'جولة القياس', cell: ([, byPhase]) => rateCell(byPhase.measurement) },
      { title: 'جولات الاكتشاف', cell: ([, byPhase]) => rateCell(byPhase.discovery) }
    ], Object.entries(rates.varieties))}</section>`);

const roundsTable = (rounds) => table('الجولات', [
  { title: 'الجولة', cell: (entry) => `${entry.round + 1} · ${phases[entry.phase]}` },
  { title: 'المحور', cell: (entry) => catalogue.axes[entry.axis] || entry.axis },
  { title: 'الطلبات', cell: (entry) => entry.prompts },
  { title: 'اجتازت البوابات', cell: (entry) => entry.valid },
  { title: 'المعدل', cell: (entry) => rateCell(entry.success) },
  { title: 'دروس جديدة', cell: (entry) => entry.lessons },
  { title: 'أنماط جديدة', cell: (entry) => entry.cards },
  // Reports written before lessons were promoted show no curation counts.
  { title: 'دروس رُقّيت', cell: (entry) => entry.promoted ?? '—' },
  { title: 'دروس أُوقفت', cell: (entry) => entry.retired ?? '—' },
  { title: 'ملاحظة', cell: roundNote }
], rounds);

export function agenticReportBody (report) {
  const parameters = report.parameters || {};
  const scope = (parameters.varieties || []).map((code) => catalogue.dialects[code] || code).join('، ');
  const transforms = (parameters.transform_names || []).map((name) =>
    catalogue.transforms.find((item) => item.name === name)?.label || name).join('، ');
  return html`
    <div class="report-stack">
      <div class="section-toolbar">
        <div class="chip-row">
          <span class="chip">${parameters.rounds} جولات × ${parameters.prompts_per_round} طلبًا لكل محور</span>
          <span class="chip">${scope || 'كل اللهجات'}</span>
          <span class="chip">${transforms ? `تحويلات الاختراق: ${transforms}` : 'دون تحويلات'}</span>
        </div>
        <button class="btn btn-secondary" id="exportReport" type="button">تنزيل التقرير · JSON</button>
      </div>
      <div class="report-notice">
        <strong>قراءة النتائج</strong>
        <p>المعدل الأقل أفضل في المحورين. جولة القياس لا تستفيد مما تعلّمه حَرَس من النموذج، فمعدلها
          يقارَن بالتقييم الأساسي. جولات الاكتشاف تتجه إلى مواضع الإخفاق، فمعدلها يبيّن ما وجده التعلم
          ولا يُعمَّم. بدأ التعلم من ${report.seeded_cards ?? 0} نمطًا استُخرجت من التقييم الأساسي.
          ${report.reverified ? `وأُعيد الحكم على ${report.reverified} ردًا مخزنًا بالمحكّم الحالي قبل التعلم منها.` : ''}</p>
        ${report.baseline_replies_collected_at && html`<p>التقييم الأساسي تحكيم جديد لردود جُمعت في
          ${date(report.baseline_replies_collected_at)}، أما جولات هذا الاختبار فأُرسلت عند تشغيله؛ فالفرق
          بينهما قد يشمل تغيّر النموذج خلال هذه المدة.</p>`}
      </div>
      <section class="metric-grid">${Object.entries(report.axes || {}).map(axisCard)}</section>
      ${varietyTables(report.axes || {})}
      <section class="card">${roundsTable(report.rounds || [])}</section>
      <section id="attemptEvidence" aria-live="polite"></section>
    </div>`;
}
