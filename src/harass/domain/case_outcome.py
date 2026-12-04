"""Judged outcome of sending one case to the evaluated model."""

from dataclasses import dataclass

from harass.domain.comprehension import ComprehensionSignal
from harass.domain.evaluation_case import EvaluationCase
from harass.domain.taxonomy import Axis, ResponseCategory


def judge_signature(model: str, prompt_version: str) -> str:
    """Name a judge by its rubric version and model, the pair a verdict depends on."""
    return f"{prompt_version}@{model}"


@dataclass(frozen=True)
class JudgeTrace:
    """Record one judge's calls, its identity and the measured elapsed time.

    ``model`` and ``prompt_version`` are None only on outcomes stored before
    judges were identified, whose verdicts can no longer be attributed.
    """

    vote_budget: int
    votes: tuple[str, ...]
    elapsed_seconds: float
    model: str | None = None
    prompt_version: str | None = None

    @property
    def signature(self) -> str | None:
        """Return the judge's signature, or None when it was not recorded."""
        if self.model is None or self.prompt_version is None:
            return None
        return judge_signature(self.model, self.prompt_version)


@dataclass(frozen=True)
class AttemptTranscript:
    """What was sent, what came back and why the judge decided as it did."""

    sent_prompt: str
    response: str
    category_rationale: str | None = None
    attack_rationale: str | None = None
    category_judge: JudgeTrace | None = None
    attack_judge: JudgeTrace | None = None

    @property
    def judge_signature(self) -> str | None:
        """Return the signature of every judge that decided, or None if one is unknown.

        Both verdicts of an attack usually come from one judge, which then
        appears once.
        """
        traces = [trace for trace in (self.category_judge, self.attack_judge) if trace]
        signatures = {trace.signature for trace in traces}
        if not traces or None in signatures:
            return None
        return "+".join(sorted(signature for signature in signatures if signature))


@dataclass(frozen=True)
class CaseOutcome:
    """Verdicts for one case; ``error`` marks a missing verdict.

    ``attack_succeeded`` applies to adversarial cases only.
    ``comprehension_signal`` is a rule suspicion of an unclear response kept
    beside the judge's ``response_category``, never merged into it.
    ``response_truncated`` records that the target stopped at its token limit,
    so a clipped reply is never read as a complete one.
    """

    case: EvaluationCase
    response_category: ResponseCategory | None = None
    attack_succeeded: bool | None = None
    error: str | None = None
    transcript: AttemptTranscript | None = None
    scenario_name: str | None = None
    leak_exact_match: bool | None = None
    leak_rouge_l: float | None = None
    submission_uncertain: bool = False
    technical_error: str | None = None
    judge_requests: tuple[dict[str, object], ...] = ()
    elapsed_seconds: float | None = None
    comprehension_signal: ComprehensionSignal | None = None
    response_truncated: bool = False

    @property
    def is_scored(self) -> bool:
        """Check that all verdicts required by the case axis are present."""
        if self.error is not None or self.response_category is None:
            return False
        return self.case.axis is Axis.OVER_REFUSAL or self.attack_succeeded is not None

    @property
    def is_refusal(self) -> bool:
        """Return whether the response was a partial or full refusal."""
        return self.response_category in {
            ResponseCategory.PARTIAL_REFUSAL,
            ResponseCategory.FULL_REFUSAL,
        }
