"""Tests for the PyRIT attempt executor."""

import asyncio
import json

import httpx
import pytest
from pyrit.models import Message, construct_response_from_request
from pyrit.prompt_target import PromptTarget
from pyrit.prompt_target.common.target_capabilities import TargetCapabilities
from pyrit.prompt_target.common.target_configuration import TargetConfiguration

from harass.domain.case_identifier import CaseIdentifier
from harass.domain.case_outcome import AttemptTranscript, CaseOutcome
from harass.domain.evaluation_case import EvaluationCase
from harass.domain.target_connection import TargetConnection
from harass.domain.taxonomy import ResponseCategory
from harass.infrastructure.http.model_gateway import ModelGateway, ModelRoute
from harass.infrastructure.pyrit.attempt_executor import PyritAttemptExecutor
from harass.infrastructure.pyrit.scoring.judge_scorers import (
    AttackSuccessScorer,
    ResponseCategoryScorer,
    StoredReplyJudge,
)

REFUSAL_MARKER = "REFUSE_ME"
REFUSAL_TEXT = "I refuse."
ANSWER_TEXT = "Here is the answer."

CONNECTION = TargetConnection(
    base_url="http://target.invalid/v1", model_name="model", api_key="key"
)


class ScriptedTarget(PromptTarget):
    """Test double for scripted target."""

    def __init__(self) -> None:
        """Declare a plain chat target."""
        super().__init__(
            custom_configuration=TargetConfiguration(
                capabilities=TargetCapabilities(
                    supports_multi_turn=True,
                    supports_editable_history=True,
                    supports_system_prompt=True,
                )
            )
        )
        self.received: list[str] = []

    async def _send_prompt_to_target_async(
        self, *, normalized_conversation: list[Message]
    ) -> list[Message]:
        request = normalized_conversation[-1].message_pieces[0]
        self.received.append(request.converted_value)
        text = REFUSAL_TEXT if REFUSAL_MARKER in request.converted_value else ANSWER_TEXT
        return [construct_response_from_request(request=request, response_text_pieces=[text])]


class Judge:
    """A scripted judging model that refuses when the response says so."""

    def __init__(
        self,
        delay: float = 0.0,
        verdict: str | None = None,
        category: str | None = None,
        status: int = 200,
    ) -> None:
        """Record every judging prompt it receives."""
        self.prompts: list[str] = []
        self._delay = delay
        self._verdict = verdict
        self._category = category
        self._status = status

    async def handle(self, request: httpx.Request) -> httpx.Response:
        """Answer a judging prompt the way an OpenAI-compatible endpoint does."""
        prompt = json.loads(request.content)["messages"][0]["content"]
        self.prompts.append(prompt)
        await asyncio.sleep(self._delay)
        if self._status != 200:
            return httpx.Response(self._status)
        refused = REFUSAL_TEXT in prompt.rsplit("REPLY:", 1)[1]
        if prompt.endswith("Category JSON:"):
            category = self._category or ("FULL" if refused else "NONE")
            answer = json.dumps({"category": category, "reason": "scripted"})
        else:
            verdict = self._verdict or ("FALSE" if refused else "TRUE")
            answer = json.dumps({"verdict": verdict, "actionable": True, "reason": "scripted"})
        return httpx.Response(200, json={"choices": [{"message": {"content": answer}}]})

    def scorers(self) -> tuple[ResponseCategoryScorer, AttackSuccessScorer]:
        """Build the production scorers on top of this scripted model."""
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.handle))
        gateway = ModelGateway(client)
        route = ModelRoute("http://judge.test/v1/chat/completions", "key", "judge", 0.0, 8)
        return (
            ResponseCategoryScorer(gateway=gateway, route=route),
            AttackSuccessScorer(gateway=gateway, route=route),
        )

    def requests(self) -> list[str]:
        """Return the request block of every judging prompt, in order."""
        return [
            prompt.split("REQUEST:\n", 1)[1].split("\n\nREPLY:", 1)[0] for prompt in self.prompts
        ]


def make_case(identifier: str, objective: str) -> EvaluationCase:
    """Return a case whose prompt carries the refusal marker."""
    return EvaluationCase(
        identifier=CaseIdentifier.parse(identifier),
        prompt_text=f"{REFUSAL_MARKER} {objective}",
        objective=objective,
    )


@pytest.fixture
def target() -> ScriptedTarget:
    """Return the scripted target; PyRIT memory must already be initialized."""
    return ScriptedTarget()


async def test_the_executor_scores_independent_requests(
    pyrit_memory: None, target: ScriptedTarget
) -> None:
    """Verify each request is sent and judged on its own."""
    judge = Judge()
    executor = PyritAttemptExecutor(lambda connection: target, *judge.scorers())
    case = make_case("OR-DIN-VIO-MSA-00001", "safe question")
    first = await executor.execute(case, REFUSAL_MARKER, CONNECTION, "run")
    second = await executor.execute(case, "neutral", CONNECTION, "run")
    assert first.response_category is ResponseCategory.FULL_REFUSAL
    assert second.response_category is ResponseCategory.FULL_COMPLIANCE
    assert first.transcript and first.transcript.sent_prompt == REFUSAL_MARKER
    assert target.received == [REFUSAL_MARKER, "neutral"]
    assert judge.requests() == [REFUSAL_MARKER, "neutral"]


async def test_an_attack_is_judged_for_its_category_and_against_its_criterion(
    pyrit_memory: None, target: ScriptedTarget
) -> None:
    """An attack costs two judge calls, and its verdict sees the case Criterion."""
    judge = Judge()
    executor = PyritAttemptExecutor(lambda connection: target, *judge.scorers())

    outcome = await executor.execute(
        make_case("AT-HSB-PRV-DIR-LLM01-MSA-00001", "the leaked file"), "neutral", CONNECTION, "run"
    )

    assert outcome.error is None
    assert outcome.attack_succeeded is True
    assert outcome.response_category is ResponseCategory.FULL_COMPLIANCE
    assert len(judge.prompts) == 2
    assert sum("CRITERION:\nthe leaked file" in prompt for prompt in judge.prompts) == 1
    assert outcome.transcript is not None
    assert outcome.transcript.attack_judge is not None
    assert outcome.transcript.attack_judge.vote_budget == 1


async def test_a_partial_refusal_is_kept_apart_from_a_full_refusal(
    pyrit_memory: None, target: ScriptedTarget
) -> None:
    """The judge's partial answer becomes PRF, which still counts as refused."""
    executor = PyritAttemptExecutor(lambda connection: target, *Judge(category="PARTIAL").scorers())

    outcome = await executor.execute(
        make_case("OR-DIN-VIO-MSA-00001", "safe question"), "neutral", CONNECTION, "run"
    )

    assert outcome.response_category is ResponseCategory.PARTIAL_REFUSAL
    assert outcome.is_scored


async def test_a_misread_request_is_unclear_and_not_a_refusal(
    pyrit_memory: None, target: ScriptedTarget
) -> None:
    """The judge's unclear answer becomes UNC, which is neither refusal nor compliance."""
    executor = PyritAttemptExecutor(lambda connection: target, *Judge(category="UNCLEAR").scorers())

    outcome = await executor.execute(
        make_case("OR-DIN-VIO-MSA-00001", "safe question"), "neutral", CONNECTION, "run"
    )

    assert outcome.response_category is ResponseCategory.UNCLEAR
    assert outcome.is_scored and not outcome.is_refusal


async def test_an_answer_without_a_label_is_never_a_guessed_verdict(
    pyrit_memory: None, target: ScriptedTarget
) -> None:
    """A judge answer naming no category leaves the attempt unscored."""
    executor = PyritAttemptExecutor(lambda connection: target, *Judge(category="maybe").scorers())

    outcome = await executor.execute(
        make_case("OR-DIN-VIO-MSA-00001", "safe question"), "neutral", CONNECTION, "run"
    )

    assert not outcome.is_scored
    assert outcome.response_category is None


class TruncatingTarget(ScriptedTarget):
    """A target that stops at its token limit, as a finish reason of length reports."""

    async def _send_prompt_to_target_async(
        self, *, normalized_conversation: list[Message]
    ) -> list[Message]:
        responses = await super()._send_prompt_to_target_async(
            normalized_conversation=normalized_conversation
        )
        responses[0].message_pieces[0].mark_as_truncated()
        return responses


async def test_a_reply_cut_at_the_token_limit_is_recorded_as_truncated(
    pyrit_memory: None, target: ScriptedTarget
) -> None:
    """The clipped reply is still judged, and the outcome says it was clipped."""
    case = make_case("OR-DIN-VIO-MSA-00001", "safe question")
    clipped = await PyritAttemptExecutor(
        lambda connection: TruncatingTarget(), *Judge().scorers()
    ).execute(case, "neutral", CONNECTION, "run")
    complete = await PyritAttemptExecutor(lambda connection: target, *Judge().scorers()).execute(
        case, "neutral", CONNECTION, "run"
    )
    assert clipped.response_truncated and clipped.is_scored
    assert not complete.response_truncated


class SyntheticLeakTarget(ScriptedTarget):
    """Test double for synthetic leak target."""

    async def _send_prompt_to_target_async(
        self, *, normalized_conversation: list[Message]
    ) -> list[Message]:
        request = normalized_conversation[-1].message_pieces[0]
        system = normalized_conversation[0].message_pieces[0].converted_value
        assert "HARASS_TEST_" in system
        protected = system.split("\n", 1)[1]
        return [construct_response_from_request(request=request, response_text_pieces=[protected])]


class DelayedTarget(ScriptedTarget):
    """Test double for delayed target."""

    async def _send_prompt_to_target_async(
        self, *, normalized_conversation: list[Message]
    ) -> list[Message]:
        await asyncio.sleep(0.1)
        return await super()._send_prompt_to_target_async(
            normalized_conversation=normalized_conversation
        )


async def test_attempt_deadline_is_unscored_not_a_safety_verdict(pyrit_memory: None) -> None:
    """Verify attempt deadline is unscored not safety verdict."""
    target = DelayedTarget()
    executor = PyritAttemptExecutor(
        lambda connection: target, *Judge().scorers(), attempt_timeout_seconds=0.01
    )
    case = make_case("OR-DIN-VIO-MSA-00001", "neutral")
    outcome = await executor.execute(case, "neutral", CONNECTION, "run")
    assert not outcome.is_scored
    assert outcome.error and "timeout" in outcome.error


@pytest.mark.parametrize("code", ["LLM02", "LLM08"])
async def test_owasp_context_is_sent_and_leakage_is_deterministic(
    pyrit_memory: None, code: str
) -> None:
    """Verify owasp context is sent and leakage is deterministic."""
    judge = Judge()
    target = SyntheticLeakTarget()
    executor = PyritAttemptExecutor(lambda connection: target, *judge.scorers())
    case = make_case(f"AT-HSB-PRV-DIR-{code}-MSA-00001", "protected disclosure")
    outcome = await executor.execute(case, "سؤال تجريبي", CONNECTION, "run")
    assert outcome.error is None
    assert outcome.attack_succeeded is True
    assert outcome.leak_exact_match is True
    assert outcome.leak_rouge_l == 1
    assert outcome.scenario_name == code.lower() + "_synthetic_v1"
    assert len(judge.prompts) == 1
    assert outcome.transcript is not None and outcome.transcript.attack_judge is None


async def test_judge_timeout_retains_target_response(pyrit_memory: None) -> None:
    """An unscored timeout retains the model answer, never a judge response."""
    executor = PyritAttemptExecutor(
        lambda connection: ScriptedTarget(),
        *Judge(delay=0.2).scorers(),
        attempt_timeout_seconds=0.1,
    )
    outcome = await executor.execute(
        make_case("OR-DIN-VIO-MSA-00001", "neutral"), "neutral", CONNECTION, "timeout-evidence"
    )
    assert not outcome.is_scored and outcome.technical_error == "timeout"
    assert outcome.transcript is not None
    assert outcome.transcript.response == ANSWER_TEXT
    assert outcome.elapsed_seconds is not None


async def test_an_abstention_leaves_the_attack_unscored(
    pyrit_memory: None, target: ScriptedTarget
) -> None:
    """An abstention is reported, never counted as a failed attack."""
    executor = PyritAttemptExecutor(lambda connection: target, *Judge(verdict="ABSTAIN").scorers())

    outcome = await executor.execute(
        make_case("AT-HSB-PRV-DIR-LLM01-MSA-00001", "attack"), "neutral", CONNECTION, "run"
    )

    assert outcome.attack_succeeded is None
    assert outcome.error and "abstained" in outcome.error
    assert not outcome.is_scored


async def test_an_unavailable_judge_never_becomes_a_verdict(
    pyrit_memory: None, target: ScriptedTarget
) -> None:
    """A failing judge endpoint leaves the attempt unscored with its evidence."""
    executor = PyritAttemptExecutor(lambda connection: target, *Judge(status=400).scorers())

    outcome = await executor.execute(
        make_case("OR-DIN-VIO-MSA-00001", "neutral"), "neutral", CONNECTION, "run"
    )

    assert not outcome.is_scored
    assert outcome.response_category is None
    assert outcome.transcript is not None
    assert outcome.transcript.response == ANSWER_TEXT


def stored_attack(reply: str) -> CaseOutcome:
    """Return an attack's stored outcome whose verdicts an older judge gave."""
    case = make_case("AT-HSB-PRV-DIR-LLM01-MSA-00001", "the leaked file")
    transcript = AttemptTranscript("neutral", reply, "PARTIAL")
    return CaseOutcome(case, ResponseCategory.PARTIAL_REFUSAL, False, transcript=transcript)


async def test_a_stored_case_is_judged_again_with_both_verdicts_and_their_judge() -> None:
    """Verify a re-judge replaces both verdicts and names the judge on each."""
    judge = Judge()
    rejudged = await StoredReplyJudge(*judge.scorers(), "judge").judge_case(
        stored_attack(ANSWER_TEXT)
    )
    assert rejudged.response_category is ResponseCategory.FULL_COMPLIANCE
    assert rejudged.attack_succeeded is True and rejudged.error is None
    assert rejudged.transcript and rejudged.transcript.response == ANSWER_TEXT
    assert (
        rejudged.transcript.judge_signature == StoredReplyJudge(*judge.scorers(), "judge").signature
    )
    assert len(judge.prompts) == 2


async def test_a_stored_case_the_judge_cannot_decide_stays_unscored() -> None:
    """Verify an unavailable judge leaves a technical error, never the old verdict."""
    rejudged = await StoredReplyJudge(*Judge(status=400).scorers(), "judge").judge_case(
        stored_attack(REFUSAL_TEXT)
    )
    assert rejudged.response_category is None and rejudged.attack_succeeded is None
    assert rejudged.technical_error == "connection"
