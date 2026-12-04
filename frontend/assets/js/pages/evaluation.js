/* New evaluation form with a live summary of the choices. */
import { api } from '../core/api-client.js';
import { start } from '../core/bootstrap.js';
import { bindSubmit, formError } from '../core/forms.js';
import { busy, catalogue, date, html, showError } from '../core/ui.js';

const transformOption = (transform) => html`
  <label>
    <input type="checkbox" name="transform" value="${transform.name}">
    ${transform.label}
  </label>`;

const baselineOption = (run) => new Option(
  `${date(run.created_at)} · ${run.total_cases} حالة${run.status === 'completed' ? '' : ' · لم يكتمل بعد'}`,
  run.run_id
);

async function evaluationForm () {
  const form = document.getElementById('evaluationForm');
  const button = document.getElementById('start');
  const checked = (name) => form.querySelector(`[name=${name}]:checked`);
  const chosenTitle = (name) => checked(name).closest('label').querySelector('strong').textContent;
  const values = (name) => Array.from(form.querySelectorAll(`[name=${name}]:checked`), (input) => input.value);
  const agentic = () => checked('kind').value === 'agentic';
  const summary = {
    connection: () => form.connection.selectedOptions[0].textContent,
    kind: () => chosenTitle('kind'),
    axis: () => agentic()
      ? `${chosenTitle('axis')} · ${form.rounds.value} جولات × ${form.prompts_per_round.value} طلبًا`
      : chosenTitle('axis'),
    variety: () => `${values('variety').length} من ${form.querySelectorAll('[name=variety]').length}`
  };
  const update = () => {
    document.getElementById('agenticStep').hidden = !agentic();
    // Transforms reach attack prompts only, so a run without attacks takes none.
    const attacks = checked('axis').value !== 'OR';
    form.querySelectorAll('[name=transform]').forEach((input) => {
      input.disabled = !attacks;
      input.checked &&= attacks;
    });
    document.querySelectorAll('[data-summary]').forEach((element) => {
      element.textContent = summary[element.dataset.summary]();
    });
  };

  const loadBaselines = async () => {
    if (!agentic() || !form.connection.value) return;
    const axis = checked('axis').value;
    const runs = await api.listBaselines(form.connection.value, axis === 'all' ? null : axis, values('variety'));
    form.baseline.replaceChildren(...runs.map(baselineOption));
    const largest = runs.reduce((best, run) => (run.total_cases > (best?.total_cases ?? -1) ? run : best), null);
    form.baseline.value = largest?.run_id ?? '';
    document.getElementById('noBaseline').hidden = runs.length > 0;
  };

  busy(button, true);
  const ready = (await api.listConnections()).filter((item) => item.status === 'connected');
  form.connection.replaceChildren(
    new Option('اختر اتصالًا', ''),
    ...ready.map((item) => new Option(item.model_name, item.connection_id))
  );
  document.getElementById('transforms').innerHTML = html`${catalogue.transforms.map(transformOption)}`;
  form.addEventListener('change', update);
  form.addEventListener('input', update);
  form.addEventListener('change', (event) => {
    if (event.target !== form.baseline) loadBaselines().catch((error) => showError(error.message));
  });
  update();
  if (!ready.length) {
    showError('لا يوجد اتصال جاهز. أضف اتصالًا واختبره من صفحة اتصالات النماذج.');
    return;
  }
  busy(button, false);
  bindSubmit(form, async () => {
    if (!values('variety').length) formError('يرجى اختيار العربية الفصحى أو إحدى اللهجات العربية على الأقل قبل بدء التقييم.', form.querySelector('[name=variety]'));
    if (agentic() && !form.baseline.value) formError('اختر التقييم الأساسي الذي يبدأ منه الاختبار الوكيلي.', form.baseline);
    const selection = { axis: checked('axis').value === 'all' ? null : checked('axis').value, varieties: values('variety') };
    const run = await api.startRun(agentic()
      ? {
          connection_id: form.connection.value,
          kind: 'agentic',
          selection,
          agentic: {
            baseline_run_id: form.baseline.value,
            rounds: Number(form.rounds.value),
            prompts_per_round: Number(form.prompts_per_round.value),
            transform_names: values('transform')
          }
        }
      : { connection_id: form.connection.value, selection });
    location.href = 'evaluation-run.html?run_id=' + encodeURIComponent(run.run_id);
  });
}

start(evaluationForm);
