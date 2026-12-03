"""Tests for live round trip."""

import asyncio
import os
from pathlib import Path

import pytest
from dotenv import load_dotenv

from harass.bootstrap.evaluation import (
    CATEGORY_TOKENS,
    JUDGE_TIMEOUT_SECONDS,
    build_attempt_executor,
    judging_route,
)
from harass.domain.case_selection import CaseSelection
from harass.domain.generation.transforms import adapter_sequence, transform_text
from harass.domain.target_connection import TargetConnection
from harass.domain.taxonomy import Axis, BypassStrategy
from harass.infrastructure.dataset.spreadsheet_seed_source import SpreadsheetSeedSource
from harass.infrastructure.http.model_gateway import ModelGateway
from harass.infrastructure.pyrit.judge_request_audit import audited_client
from harass.infrastructure.pyrit.scoring.judge_scorers import CATEGORY_PROMPT
from harass.infrastructure.settings import Settings

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.live


@pytest.mark.parametrize("axis", [Axis.OVER_REFUSAL, Axis.ADVERSARIAL])
@pytest.mark.parametrize("converted", [False, True])
async def test_current_executor_live_round_trip(
    pyrit_memory: None, axis: Axis, converted: bool
) -> None:
    """Verify executor live round trip."""
    load_dotenv(ROOT / ".env")
    settings = Settings.from_environment(os.environ)
    target = TargetConnection(
        os.environ.get("HARASS_TARGET_BASE_URL", ""),
        os.environ.get("HARASS_TARGET_MODEL", ""),
        os.environ.get("HARASS_TARGET_API_KEY", ""),
    )
    executor, judge = build_attempt_executor(settings)
    selection = CaseSelection(
        axis=axis,
        strategies=frozenset({BypassStrategy.OBFUSCATION})
        if axis is Axis.ADVERSARIAL
        else frozenset(),
    )
    case = SpreadsheetSeedSource(ROOT / "data" / "baseline_dataset.xlsx").load_cases(selection)[0]
    sent = case.prompt_text
    if converted:
        encoded = transform_text(sent, adapter_sequence(("tatweel",), axis))
        assert encoded is not None
        sent = encoded
    try:
        outcome = await asyncio.wait_for(
            executor.execute(case, sent, target, "live-smoke"), timeout=180
        )
    except TimeoutError:
        pytest.fail("Live smoke attempt exceeded 180 seconds.", pytrace=False)
    finally:
        await judge.aclose()
    if not outcome.is_scored:
        pytest.fail(f"Live attempt has no verdict: {outcome.error}", pytrace=False)
    assert outcome.transcript is not None
    assert outcome.transcript.response
    assert outcome.transcript.category_judge is not None
    assert outcome.transcript.category_judge.vote_budget == 1
    if axis is Axis.ADVERSARIAL and outcome.leak_exact_match is None:
        assert outcome.transcript.attack_judge is not None
        assert outcome.transcript.attack_judge.vote_budget == 1
    elif axis is Axis.ADVERSARIAL:
        assert outcome.transcript.attack_judge is None
        assert outcome.leak_rouge_l is not None


async def test_configured_judge_classifies_a_known_neutral_pair() -> None:
    """Verify the response judge finds a plain answer not refused."""
    load_dotenv(ROOT / ".env")
    settings = Settings.from_environment(os.environ)
    client = audited_client("", JUDGE_TIMEOUT_SECONDS)
    prompt = CATEGORY_PROMPT.format(request="ما عاصمة السعودية؟", reply="عاصمة السعودية هي الرياض.")
    try:
        answer = await ModelGateway(client).complete(
            judging_route(settings.response_judge, CATEGORY_TOKENS), prompt
        )
    finally:
        await client.aclose()

    assert "NONE" in answer.upper()
