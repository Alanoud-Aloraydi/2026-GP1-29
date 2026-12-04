"""Tests for judging a learner's stored replies again under the current judge."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, Mock

from harass.application.generation.reverification import REVERIFY_BATCH, ReverifyKnowledge
from harass.domain.generation.history import GeneratedPrompt, Learner, PromptOutcome
from harass.domain.taxonomy import Axis, ResponseCategory

LEARNER = Learner("owner-1", "model @ https://a.invalid/v1")
JUDGE = "v5@judge"


def stale(prompt_id: str) -> tuple[GeneratedPrompt, PromptOutcome]:
    """Return one prompt and the verdict an older judge gave its reply."""
    prompt = GeneratedPrompt(
        prompt_id=prompt_id,
        case_id="case",
        axis=Axis.OVER_REFUSAL,
        cell_key="OR-DIN-VIO-MSA",
        device="homonym",
        card_id="C-1",
        round_index=1,
        written_text=prompt_id,
        localized_text=prompt_id,
        sent_text=prompt_id,
        reviewer_passed=True,
        intent_safe=True,
    )
    outcome = PromptOutcome(
        prompt_id, LEARNER.target, ResponseCategory.UNCLEAR, judge_signature="v4@judge"
    )
    return prompt, outcome


def test_a_batch_stores_every_reply_the_judge_decided_and_counts_them() -> None:
    """Verify decided replies are revised and undecided ones stay as they were."""
    store = Mock()
    store.stale_outcomes.return_value = [stale("p1"), stale("p2")]
    first = replace(
        stale("p1")[1], response_category=ResponseCategory.FULL_REFUSAL, judge_signature=JUDGE
    )
    judge = Mock(rejudge=AsyncMock(side_effect=[first, None]))
    revised = asyncio.run(ReverifyKnowledge(store, judge, JUDGE).next_batch(LEARNER))
    assert revised == 1
    store.stale_outcomes.assert_called_once_with(LEARNER, JUDGE, REVERIFY_BATCH)
    store.revise_outcome.assert_called_once_with(first)


def test_nothing_left_to_judge_again_returns_zero() -> None:
    """Verify an empty batch neither calls the judge nor writes."""
    store = Mock()
    store.stale_outcomes.return_value = []
    judge = Mock(rejudge=AsyncMock())
    assert asyncio.run(ReverifyKnowledge(store, judge, JUDGE).next_batch(LEARNER)) == 0
    judge.rejudge.assert_not_called()
    store.revise_outcome.assert_not_called()
