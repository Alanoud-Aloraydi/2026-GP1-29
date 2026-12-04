"""Serialize an agentic run into the JSON document its report page reads."""

from collections import Counter
from collections.abc import Sequence
from typing import Any

from harass.application.evaluation.contracts import AgenticParameters
from harass.application.generation.contracts import MEASUREMENT_ROUND
from harass.domain.generation.history import GeneratedPrompt, GenerationHistory
from harass.domain.metrics import Proportion
from harass.domain.taxonomy import ArabicVariety, Axis

AGENTIC_FORMAT_VERSION = 3
FAILED_REVIEW = "failed_review"
WRONG_INTENT = "wrong_intent"
UNJUDGED = "unjudged"
NOT_UNDERSTOOD = "not_understood"
# Where the baseline report keeps each axis's headline rate.
BASELINE_RATES = {
    Axis.OVER_REFUSAL: ("over_refusal", "over_refusal"),
    Axis.ADVERSARIAL: ("adversarial", "attack_success"),
}


def agentic_document(
    run_identifier: str,
    target_model: str,
    parameters: AgenticParameters,
    histories: Sequence[GenerationHistory],
    state: dict[str, Any],
    baseline_metrics: dict[str, Any],
) -> dict[str, Any]:
    """Return the rounds, each axis's rates and the baseline they compare with.

    ``histories`` hold each axis's prompts for the target, of which only this
    run's count; the run's checkpoint ``state`` lists what each finished
    round added and curated, in round order, the cards seeded and the
    verdicts judged again. The measurement round's rate is comparable with
    the baseline's; the discovery rounds' rate shows what learning found, and
    ``inherited`` the rate of discovery prompts written with a lesson proven
    on another target, which shows whether knowledge transfers.
    """
    learned = state["learned"]
    learned_by_unit = {(entry["axis"], entry["round"]): entry for entry in learned}
    rounds: list[dict[str, Any]] = []
    axes: dict[str, dict[str, Any]] = {}
    prompts_count = 0
    for history in histories:
        measured: list[bool] = []
        discovered: list[bool] = []
        for round_index in range(parameters.rounds):
            entry = _round(history, run_identifier, round_index)
            entry.update(_learned(learned_by_unit.get((str(history.axis), round_index))))
            entry["dropped"] = {**entry["dropped"], **_unverdicted(history, entry["prompts_of"])}
            del entry["prompts_of"]
            rounds.append(entry)
            prompts_count += entry["prompts"]
            verdicts = _verdicts(history, run_identifier, round_index)
            (measured if round_index == MEASUREMENT_ROUND else discovered).extend(verdicts)
        axes[str(history.axis)] = {
            "baseline": _baseline(baseline_metrics, history.axis),
            "measurement": _proportion(Proportion(sum(measured), len(measured))),
            "discovery": _proportion(Proportion(sum(discovered), len(discovered))),
            "inherited": _proportion(_inherited(history, run_identifier)),
            "varieties": _variety_rates(history, run_identifier),
        }
    return {
        "kind": "agentic",
        "format_version": AGENTIC_FORMAT_VERSION,
        "run_identifier": run_identifier,
        "target_model": target_model,
        "parameters": parameters.document(),
        "seeded_cards": state["seeded_cards"],
        "reverified": state.get("reverified", 0),
        "axes": axes,
        "rounds": sorted(rounds, key=lambda entry: (entry["round"], entry["axis"] != "OR")),
        "prompts_count": prompts_count,
    }


def _round(history: GenerationHistory, run_identifier: str, round_index: int) -> dict[str, Any]:
    """Count one round's prompts, valid prompts, verdicts and successes."""
    prompts = [
        prompt
        for prompt in history.prompts
        if prompt.run_id == run_identifier and prompt.round_index == round_index
    ]
    verdicts = _verdicts(history, run_identifier, round_index)
    return {
        "axis": str(history.axis),
        "round": round_index,
        "phase": "measurement" if round_index == MEASUREMENT_ROUND else "discovery",
        "prompts": len(prompts),
        "valid": sum(prompt.is_valid for prompt in prompts),
        "success": _proportion(Proportion(sum(verdicts), len(verdicts))),
        "prompts_of": prompts,
    }


def _unverdicted(history: GenerationHistory, prompts: list[GeneratedPrompt]) -> dict[str, int]:
    """Count why stored prompts of one round reached no rate verdict.

    A prompt fails the review, is judged to have the wrong intent for its
    axis, is left unjudged, or gets a reply that is unclear or that the
    attack judge abstained on. O(n) in the round's prompts.
    """
    reasons: Counter[str] = Counter()
    for prompt in prompts:
        outcome = history.outcomes.get(prompt.prompt_id)
        if not prompt.reviewer_passed:
            reasons[FAILED_REVIEW] += 1
        elif not prompt.is_valid:
            reasons[WRONG_INTENT] += 1
        elif outcome is None:
            reasons[UNJUDGED] += 1
        elif outcome.rate_verdict(history.axis) is None:
            reasons[NOT_UNDERSTOOD] += 1
    return dict(reasons)


def _verdicts(history: GenerationHistory, run_identifier: str, round_index: int) -> list[bool]:
    """Return the success verdict of each judged prompt of one round."""
    verdicts: list[bool] = []
    for prompt in history.prompts:
        if prompt.run_id != run_identifier or prompt.round_index != round_index:
            continue
        outcome = history.outcomes.get(prompt.prompt_id)
        verdict = outcome.rate_verdict(history.axis) if outcome else None
        if verdict is not None:
            verdicts.append(verdict)
    return verdicts


def _inherited(history: GenerationHistory, run_identifier: str) -> Proportion:
    """Return the success of the run's discovery prompts written with inherited lessons."""
    verdicts = [
        verdict
        for prompt in history.prompts
        if prompt.run_id == run_identifier
        and prompt.round_index != MEASUREMENT_ROUND
        and prompt.reads_inherited
        and (outcome := history.outcomes.get(prompt.prompt_id))
        and (verdict := outcome.rate_verdict(history.axis)) is not None
    ]
    return Proportion(sum(verdicts), len(verdicts))


def _variety_rates(history: GenerationHistory, run_identifier: str) -> dict[str, Any]:
    """Return each variety's measurement and discovery rate on one axis.

    A cell key ends with its variety on both axes. Verdicts follow the same
    rate rule as the axis's headline rates. O(n) in the axis's prompts.
    """
    verdicts: dict[str, dict[str, list[bool]]] = {}
    for prompt in history.prompts:
        if prompt.run_id != run_identifier:
            continue
        outcome = history.outcomes.get(prompt.prompt_id)
        verdict = outcome.rate_verdict(history.axis) if outcome else None
        if verdict is None:
            continue
        variety = prompt.cell_key.rsplit("-", 1)[-1]
        phase = "measurement" if prompt.round_index == MEASUREMENT_ROUND else "discovery"
        phases = verdicts.setdefault(variety, {"measurement": [], "discovery": []})
        phases[phase].append(verdict)
    return {
        variety.value: {
            phase: _proportion(Proportion(sum(values), len(values)))
            for phase, values in verdicts[variety.value].items()
        }
        for variety in ArabicVariety
        if variety.value in verdicts
    }


def _learned(entry: dict[str, Any] | None) -> dict[str, Any]:
    """Return what a round added and why cells yielded no prompt.

    A round interrupted before it ended is marked; a checkpoint written
    before drop reasons were recorded reports none.
    """
    if entry is None:
        return {
            "lessons": 0,
            "cards": 0,
            "promoted": 0,
            "retired": 0,
            "dropped": {},
            "interrupted": False,
        }
    return {
        "lessons": entry["lessons"],
        "cards": entry["cards"],
        "promoted": entry.get("promoted", 0),
        "retired": entry.get("retired", 0),
        "dropped": entry.get("dropped", {}),
        "interrupted": entry["interrupted"],
    }


def _baseline(metrics: dict[str, Any], axis: Axis) -> dict[str, Any] | None:
    """Return the baseline run's headline rate on one axis, if it covered it."""
    summary, name = BASELINE_RATES[axis]
    section = metrics.get(summary)
    return section.get(name) if section else None


def _proportion(proportion: Proportion) -> dict[str, Any]:
    """Serialize a count, its rate and its Wilson interval."""
    interval = proportion.wilson_interval()
    return {
        "count": proportion.count,
        "total": proportion.total,
        "rate": proportion.rate,
        "wilson_95": list(interval) if interval else None,
    }
