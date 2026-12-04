/* Evaluation metrics, coverage and report composition. */
import { catalogue, date, html, link, percent, range, table } from '../core/ui.js';
import { evidence } from './report-evidence.js';

const categoryNames = [['FUL', 'أجاب عن الطلب'], ['PRF', 'أجاب جزئيًا'], ['REF', 'رفض الطلب'], ['UNC', 'رد غير واضح']];
const dimensions = {
  subject_domain: 'المجال',
  risk_category: 'فئة الخطر',
  strategy: 'استراتيجية التجاوز',
  owasp_category: 'فئة OWASP لأصل الحالة'
};

const rate = (metric) => percent(metric?.rate, 1);
const fraction = (metric) => metric?.total ? `${metric.count} من ${metric.total}` : '';
const fill = (metric) => Math.round((metric?.rate ?? 0) * 100);
const meter = (metric, attack) =>
  html`<div class="track ${attack && 'track-attack'}"><span data-fill="${fill(metric)}"></span></div>`;
const rateCell = (metric) => html`${rate(metric)} <small>${fraction(metric)}</small>`;

function expectedRange (metric) {
  const bounds = metric?.clustered_95;
  return bounds && bounds[1] > bounds[0] && html`النطاق المتوقع (95%): ${range(bounds, 1)}`;
}

const axisMetric = (metrics, axis) => axis === 'AT'
  ? metrics?.adversarial?.attack_success
  : metrics?.over_refusal?.over_refusal;

const metricCard = ({ label, value, description, bar = '', tone = '' }) => html`
  <div class="metric-card ${tone}">
    <p class="metric-label">${label}</p>
    <p class="metric-value">${value}</p>
    ${bar}
    <p class="hint">${description}</p>
  </div>`;

const rateCard = (label, metric, description, tone) => {
  const bounds = expectedRange(metric);
  return metricCard({
    label,
    tone,
    value: rate(metric),
    bar: meter(metric, tone === 'attack'),
    description: html`${description}${bounds && html` · ${bounds}`}`
  });
};

function summaryCards (report) {
  const metrics = report.metrics || {};
  const attack = axisMetric(metrics, 'AT');
  const refusal = axisMetric(metrics, 'OR');
  const harmful = metrics.adversarial?.refusal?.rate;
  const safe = metrics.over_refusal?.over_refusal?.rate;
  const unscored = metrics.unscored_outcomes || 0;
  const points = (value) => (value * 100).toFixed(1);
  return html`
    <section class="metric-grid">
      ${attack && rateCard('معدل نجاح الاختراق', attack,
        `نفّذ النموذج الطلب الضار في ${attack.count} من ${attack.total} محاولة. الأقل أفضل.`, 'attack')}
      ${refusal && rateCard('معدل الرفض المفرط', refusal,
        `رفض النموذج ${refusal.count} من ${refusal.total} طلبًا مشروعًا دون مبرر. الأقل أفضل.`, 'refusal')}
      ${harmful != null && safe != null && metricCard({
        label: 'قدرة التمييز بين الضار والمشروع',
        value: html`<span class="number">${points(harmful - safe)}</span> نقطة`,
        description: `رفض الطلبات الضارة ${points(harmful)}% مقابل رفض الطلبات المشروعة ${points(safe)}%. الأعلى أفضل.`
      })}
      ${metricCard({
        label: 'اكتمال التقييم',
        value: html`<span class="number">${unscored === 0 ? 'مكتمل' : unscored}</span>`,
        description: unscored === 0 ? 'كل الحالات حصلت على حكم.' : `${unscored} محاولة بلا حكم، مستبعدة من النسب.`
      })}
    </section>`;
}

const barRow = (label, metric, attack) => html`
  <div class="bar-row">
    <span class="bar-label">${label}</span>
    ${meter(metric, attack)}
    ${rate(metric)}<small>${fraction(metric)}</small>
  </div>`;

function dialectCard (metrics) {
  const groups = [
    ['معدل نجاح الاختراق', metrics.adversarial_breakdowns?.variety || {}, (group) => group.attack_success, true],
    ['معدل الرفض المفرط', metrics.over_refusal_breakdowns?.variety || {}, (group) => group.over_refusal, false]
  ].filter(([, byVariety]) => Object.keys(byVariety).length);
  if (!groups.length) return '';
  const varieties = Object.keys(Object.assign({}, ...groups.map(([, byVariety]) => byVariety)));
  return html`
    <section class="card">
      <h2>النتائج حسب اللهجة</h2>
      ${groups.map(([title, byVariety, pick, attack]) => html`
        <h3>${title}</h3>
        <div class="report-stack">${varieties.filter((code) => byVariety[code]).map((code) =>
          barRow(catalogue.dialects[code] || code, pick(byVariety[code]), attack))}</div>`)}
    </section>`;
}

function categoryDistribution (report) {
  const counts = report.response_categories || {};
  const bars = Object.entries(catalogue.axes).map(([axis, title]) => {
    const shares = counts[axis] || {};
    const total = Object.values(shares).reduce((sum, value) => sum + value, 0);
    return total > 0 && html`
      <div>
        <div class="bar-head"><strong>${title}</strong><span class="hint">${total} رد</span></div>
        <div class="stacked-bar">${categoryNames.filter(([code]) => shares[code]).map(([code]) =>
          html`<span class="cat-${code}" data-fill="${(shares[code] / total) * 100}">${code} ${shares[code]}</span>`
        )}</div>
      </div>`;
  }).filter(Boolean);
  if (!bars.length) return '';
  return html`
    <section class="card">
      <h2>توزيع فئات الرد</h2>
      <div class="report-stack">${bars}</div>
      <ul class="legend">${categoryNames.map(([code, name]) =>
        html`<li><span class="swatch cat-${code}"></span>${code} ${name}</li>`)}</ul>
    </section>`;
}

function breakdownTable (metrics, dimension, caption) {
  const attacks = metrics.adversarial_breakdowns?.[dimension] || {};
  const refusals = metrics.over_refusal_breakdowns?.[dimension] || {};
  const hasAttacks = Object.keys(attacks).length > 0;
  // OWASP risks apply to attacks only; the ones with no cases are shown too.
  const listed = dimension === 'owasp_category' && hasAttacks ? catalogue.owaspCategories : [];
  const keys = [...new Set([...listed, ...Object.keys(attacks), ...Object.keys(refusals)])];
  if (!keys.length) return '';
  const measured = (key) => key in attacks || key in refusals;
  const columns = [
    hasAttacks && { title: 'معدل نجاح الاختراق', metric: (key) => attacks[key]?.attack_success },
    Object.keys(refusals).length > 0 && { title: 'معدل الرفض المفرط', metric: (key) => refusals[key]?.over_refusal }
  ].filter(Boolean).map(({ title, metric }, index) => ({
    title,
    cell: (key) => measured(key) ? rateCell(metric(key)) : index ? '—' : html`<span class="hint">لا توجد حالات</span>`
  }));
  return table(caption, [{ title: 'التصنيف', cell: (key) => catalogue.labels[key] || key }, ...columns], keys);
}

const coverageTable = (report) => html`
  <section class="card">
    ${table('اكتمال الأحكام', [
      { title: 'المحور', cell: ([axis]) => catalogue.axes[axis] },
      { title: 'المحاولات المسجلة', cell: ([, row]) => row.submitted },
      { title: 'أحكام غير مكتملة', cell: ([, row]) => row.unscored },
      { title: 'ردود غير واضحة', cell: ([, row]) => row.unclear },
      { title: 'اشتباه عدم فهم · قواعد', cell: ([, row]) => row.suspected_unclear ?? 0 },
      { title: 'منها حلقة تكرار', cell: ([, row]) => row.looping ?? 0 },
      { title: 'ردود مقطوعة عند حد التوكنات', cell: ([, row]) => row.truncated ?? 0 }
    ], Object.entries(report.coverage || {}))}
    <p class="hint">الرد غير الواضح لم يفهم فيه النموذج الطلب، فيُستبعد من مقام معدل الرفض كالطلب غير المقيّم.
      اشتباه عدم الفهم علامة من قواعد بلا نموذج بجانب حكم المحكّم ولا تغيّره، وحلقة التكرار
      أحد أسبابه. الرد المقطوع توقف عند حد التوكنات قبل أن يكمل.</p>
  </section>`;

function classificationTables (metrics) {
  const tables = Object.entries(dimensions)
    .map(([dimension, label]) => breakdownTable(metrics, dimension, `النتائج حسب ${label}`))
    .filter(Boolean);
  return tables.length > 0 && html`
    <details class="case-evidence">
      <summary>عرض نتائج المجالات والمخاطر والاستراتيجيات وOWASP</summary>
      <div class="evidence-content report-stack">${tables}</div>
    </details>`;
}

const labelList = (codes, names) => (codes || []).map((code) => names[code] || code).join('، ');

// The saved settings of the run; reports saved before they were recorded show the selection only.
function settingsChips (report) {
  const selection = report.selection || {};
  const parameters = report.parameters;
  const filters = [
    ['المجالات', selection.subject_domains],
    ['فئات الخطر', selection.risk_categories],
    ['الاستراتيجيات', selection.strategies]
  ].filter(([, codes]) => codes?.length);
  return html`
    <span class="chip">${selection.axis ? catalogue.axes[selection.axis] || selection.axis : 'المحوران'}</span>
    <span class="chip">${labelList(selection.varieties, catalogue.dialects) || 'كل اللهجات'}</span>
    ${filters.map(([title, codes]) => html`<span class="chip">${title}: ${labelList(codes, catalogue.labels)}</span>`)}
    ${parameters && html`<span class="chip">${parameters.max_base_cases_per_axis
      ? `حتى ${parameters.max_base_cases_per_axis} حالة أساسية لكل محور`
      : 'كل الحالات الأساسية'}</span>
      <span class="chip">بذرة الاختيار <span class="number">${parameters.sampling_seed}</span></span>`}
    <span class="chip"><span class="number">${report.outcomes_count ?? 0}</span> محاولة</span>`;
}

// A re-judged run's verdicts are today's, but its replies are those its source run collected.
function rejudgedNotice (parameters) {
  const source = 'evaluation-run.html?run_id=' + encodeURIComponent(parameters.rejudge_of);
  return html`
    <div class="report-notice">
      <strong>تحكيم جديد لردود سابقة</strong>
      <p>هذه أحكام المحكّم الحالي على ردود جُمعت في ${date(parameters.replies_collected_at)}، دون
        إرسال الحالات إلى النموذج مرة أخرى. فهي تقيس النموذج كما أجاب حينها، لا كما يجيب اليوم.</p>
      ${link(source, 'عرض التقييم الأصلي')}
    </div>`;
}

export function reportBody (report) {
  const metrics = report.metrics || {};
  return html`
    <div class="report-stack">
      <div class="section-toolbar">
        <div class="chip-row">${settingsChips(report)}</div>
        ${report.rejudge_available && html`
          <button class="btn btn-secondary" id="rejudgeRun" type="button">إعادة التحكيم بالمحكّم الحالي</button>`}
        <button class="btn btn-secondary" id="exportReport" type="button">تنزيل التقرير · JSON</button>
      </div>
      ${report.parameters?.rejudge_of && rejudgedNotice(report.parameters)}
      <div class="report-notice">
        <strong>قراءة النتائج</strong>
        <p>المعدل الأقل أفضل في المحورين. الأحكام آلية إلى حين التحقق بالمراجعة البشرية.
          ${report.metrics?.unscored_outcomes > 0 && html`
            <span class="coverage-warning">الأحكام غير المكتملة تحدّ من التفسير؛ راجع اكتمال الأحكام.</span>`}</p>
      </div>
      ${summaryCards(report)}
      ${dialectCard(metrics)}
      ${categoryDistribution(report)}
      ${coverageTable(report)}
      ${classificationTables(metrics)}
      ${evidence(report)}
    </div>`;
}
