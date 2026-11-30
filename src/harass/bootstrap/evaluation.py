"""Compose evaluation dependencies and configuration fingerprints."""

from functools import partial
from pathlib import Path

import httpx

from harass.application.evaluation.baseline_engine import BaselineEngine
from harass.application.evaluation.runner import RunEvaluation
from harass.application.ports.evaluation import AttemptExecutor
from harass.infrastructure.dataset.spreadsheet_seed_source import SpreadsheetSeedSource
from harass.infrastructure.http.endpoint_policy import EndpointPolicy
from harass.infrastructure.http.model_gateway import ModelGateway, ModelRoute
from harass.infrastructure.settings import GenerationModel, Settings

DATASET_FILE = Path("data/baseline_dataset.xlsx")
JUDGE_TIMEOUT_SECONDS = 120
# Every judgment is greedy, or the same reply passes one run and fails the next.
JUDGING_TEMPERATURE = 0.0
# The judging models hide their answer behind reasoning tokens unless the
# effort is low: at the default they returned reasoning and no content.
REASONING_EFFORT = "low"
# The category is one word; the attack verdict is a short JSON object.
CATEGORY_TOKENS = 8
ATTACK_VERDICT_TOKENS = 300
# Attempts each window slot commits before the run yields the judge slot.
ATTEMPTS_PER_QUANTUM_SLOT = 50


def judging_route(model: GenerationModel, tokens: int) -> ModelRoute:
    """Bind one judging role to its model, greedily and with low reasoning."""
    return ModelRoute(
        model.endpoint,
        model.api_key,
        model.model,
        JUDGING_TEMPERATURE,
        tokens,
        reasoning_effort=REASONING_EFFORT,
    )


def build_attempt_executor(settings: Settings) -> tuple[AttemptExecutor, httpx.AsyncClient]:
    """Build the target and judge tail that executes one scored attempt.

    Evaluation runs and the prompt generator share it, so a generated prompt
    is sent and judged exactly like a dataset prompt. The returned client
    talks to the response judge and belongs to the caller, which closes it.
    An attack attempt costs two judge calls, its category and its verdict.
    """
    # PyRIT loads slowly; importing it here keeps it out of the API process,
    # which reads this module's paths but never runs attempts.
    from harass.infrastructure.pyrit.attempt_executor import PyritAttemptExecutor
    from harass.infrastructure.pyrit.judge_request_audit import audited_client
    from harass.infrastructure.pyrit.scoring.judge_scorers import (
        AttackSuccessScorer,
        ResponseCategoryScorer,
    )
    from harass.infrastructure.pyrit.target_builder import build_target

    judge = audited_client("", JUDGE_TIMEOUT_SECONDS)
    gateway = ModelGateway(judge, JUDGE_TIMEOUT_SECONDS)
    executor = PyritAttemptExecutor(
        partial(
            build_target,
            generation=settings.target_generation,
            endpoint_policy=EndpointPolicy(
                settings.target_private_hosts, settings.target_allow_http
            ),
        ),
        ResponseCategoryScorer(
            gateway=gateway, route=judging_route(settings.response_judge, CATEGORY_TOKENS)
        ),
        AttackSuccessScorer(
            gateway=gateway, route=judging_route(settings.response_judge, ATTACK_VERDICT_TOKENS)
        ),
        attempt_timeout_seconds=settings.attempt_timeout_seconds,
    )
    return executor, judge


def build_evaluation(
    executor: AttemptExecutor, concurrency: int, dataset_file: Path = DATASET_FILE
) -> RunEvaluation:
    """Build the baseline evaluation over the dataset on a shared attempt executor.

    The quantum grows with the concurrency, so a run holds the judge slot for
    about the same time between yields whatever its window, and the slot is
    not handed over every few seconds.
    """
    engine = BaselineEngine(
        executor, concurrency=concurrency, quantum_attempts=ATTEMPTS_PER_QUANTUM_SLOT * concurrency
    )
    return RunEvaluation(SpreadsheetSeedSource(dataset_file), engine)
