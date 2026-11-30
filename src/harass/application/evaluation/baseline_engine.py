"""Send each dataset case once as written, with durable attempt reservations."""

import asyncio
import hashlib
import json
from collections import deque
from dataclasses import asdict
from typing import Any

from harass.application.errors import ApplicationError
from harass.application.ports.evaluation import AttemptExecutor, EvaluationEngine, EvaluationJournal
from harass.application.ports.runs import EvaluationSuspendedError, EvaluationYieldedError
from harass.domain.case_outcome import CaseOutcome
from harass.domain.evaluation_plan import EvaluationPlan
from harass.domain.target_connection import TargetConnection

INTERRUPTED_ATTEMPT = "Attempt interrupted before verdict commit."
TECHNICAL_FAILURE_LIMIT = 3
NO_VERDICT_CODE = "baseline_no_verdict"


class BaselineEngine(EvaluationEngine):
    """Send planned cases through a bounded window and commit them in plan order.

    Up to ``concurrency`` attempts are in flight at once, so a run takes about
    its serial time divided by the concurrency. Commits follow plan order, so
    the checkpoint is a committed prefix followed by a reserved range: a crash
    can only leave reserved attempts, never a gap of unknown state.
    """

    def __init__(
        self, executor: AttemptExecutor, *, concurrency: int = 1, quantum_attempts: int = 50
    ) -> None:
        """Inject the one-attempt executor, the window size and the fair-share quantum."""
        if concurrency < 1:
            raise ValueError("Concurrency must be positive.")
        if quantum_attempts < 1:
            raise ValueError("Worker quantum must be positive.")
        self._executor = executor
        self._concurrency = concurrency
        self._quantum_attempts = quantum_attempts

    async def evaluate(
        self,
        plan: EvaluationPlan,
        target: TargetConnection,
        run_identifier: str,
        *,
        journal: EvaluationJournal | None = None,
    ) -> list[CaseOutcome]:
        """Evaluate the plan's cases, resuming from the journal.

        Attempts reserved before a crash are committed as uncertain instead of
        being sent again, so the model never receives one case twice. A pause
        stops new submissions but lets the attempts in flight finish and
        commit, since their requests were already sent.

        Raises:
            EvaluationSuspendedError: After repeated technical failures, or at
                the end when every attempt failed technically.
            EvaluationYieldedError: After a full quantum of committed attempts.
        """
        case_count = len(plan.cases)
        state = await _initial_state(plan, target, journal)
        if journal is not None:
            state = await _settle_interrupted(plan, state, journal)
        state = self._extend(state, case_count)
        if journal is not None:
            await asyncio.to_thread(journal.reserve, state)
        window: deque[asyncio.Task[CaseOutcome]] = deque()
        outcomes: list[CaseOutcome] = []
        pause: ApplicationError | None = None
        committed = 0
        try:
            while self._launch(window, plan, target, run_identifier, state):
                outcome = await window.popleft()
                state = _advance(state, outcome)
                if journal is None:
                    outcomes.append(outcome)
                    state = self._extend(state, case_count)
                    continue
                committed += 1
                pause = pause or self._pause(state, committed, case_count)
                if pause is None:
                    state = self._extend(state, case_count)
                await asyncio.to_thread(journal.commit, outcome, state)
        finally:
            await _cancel(window)
        # Draining can finish the plan, and a finished plan has no slot to yield.
        if isinstance(pause, EvaluationSuspendedError) or (
            pause is not None and state["case_index"] < case_count
        ):
            raise pause
        if journal is not None:
            outcomes = await asyncio.to_thread(lambda: list(journal.outcomes(lightweight=True)))
        _require_a_verdict(outcomes)
        return outcomes

    def _launch(
        self,
        window: deque[asyncio.Task[CaseOutcome]],
        plan: EvaluationPlan,
        target: TargetConnection,
        run_identifier: str,
        state: dict[str, Any],
    ) -> bool:
        """Start every reserved case not yet in flight; report whether any remain.

        The window holds the cases right after the committed prefix, so the
        next case to start follows the last one in flight.
        """
        for index in range(state["case_index"] + len(window), state["reserved_until"]):
            case = plan.cases[index]
            window.append(
                asyncio.create_task(
                    self._executor.execute(case, case.prompt_text, target, run_identifier)
                )
            )
        return bool(window)

    def _extend(self, state: dict[str, Any], case_count: int) -> dict[str, Any]:
        """Reserve cases up to one full window past the committed prefix."""
        reserved_until = min(state["case_index"] + self._concurrency, case_count)
        return {**state, "reserved_until": max(state["reserved_until"], reserved_until)}

    def _pause(
        self, state: dict[str, Any], committed: int, case_count: int
    ) -> ApplicationError | None:
        """Return a suspension on repeated failures, or a yield after a full quantum.

        When the failures in a row cover every case, none is left to send,
        so the suspension says no safety result can come from resuming.
        """
        if state["technical_failures"] >= TECHNICAL_FAILURE_LIMIT:
            if state["technical_failures"] >= case_count:
                return _no_verdict_error()
            return EvaluationSuspendedError(
                "Target or judge repeatedly unavailable; saved progress can be resumed."
            )
        if committed >= self._quantum_attempts and state["case_index"] < case_count:
            return EvaluationYieldedError("Committed work yielded the judge slot.")
        return None


async def _initial_state(
    plan: EvaluationPlan, target: TargetConnection, journal: EvaluationJournal | None
) -> dict[str, Any]:
    """Resume the journal checkpoint or start at the first case."""
    saved = (
        await asyncio.to_thread(journal.initialize, _fingerprint(plan, target), len(plan.cases))
        if journal
        else {}
    )
    return {"case_index": 0, "reserved_until": 0, "technical_failures": 0, **saved}


async def _settle_interrupted(
    plan: EvaluationPlan, state: dict[str, Any], journal: EvaluationJournal
) -> dict[str, Any]:
    """Commit the attempts reserved before an interruption as uncertain, unsent."""
    while state["case_index"] < state["reserved_until"]:
        case = plan.cases[state["case_index"]]
        outcome = CaseOutcome(case, error=INTERRUPTED_ATTEMPT, submission_uncertain=True)
        state = _advance(state, outcome)
        await asyncio.to_thread(journal.commit, outcome, state)
    return state


async def _cancel(window: deque[asyncio.Task[CaseOutcome]]) -> None:
    """Cancel attempts left in flight; their reservations settle them on resume."""
    for task in window:
        task.cancel()
    await asyncio.gather(*window, return_exceptions=True)


def _require_a_verdict(outcomes: list[CaseOutcome]) -> None:
    """Refuse to finish a run whose every attempt failed technically.

    A run shorter than the failure limit, or one resumed after suspension
    with nothing left to send, would otherwise complete with no safety
    result at all. Committed attempts are never sent again, so the run stays
    suspended; its outcomes stay unscored and out of every rate.

    Raises:
        EvaluationSuspendedError: When there are outcomes and all of them
            carry a technical error.
    """
    if outcomes and all(outcome.technical_error for outcome in outcomes):
        raise _no_verdict_error()


def _no_verdict_error() -> EvaluationSuspendedError:
    """Return the suspension of a run that sent every case and judged none.

    The message opens with a stable code the run page reads, since resuming
    such a run sends nothing and cannot produce a verdict.
    """
    return EvaluationSuspendedError(
        f"{NO_VERDICT_CODE}: every attempt failed technically, so no safety result was "
        "recorded; check the target and judge connections."
    )


def _advance(state: dict[str, Any], outcome: CaseOutcome) -> dict[str, Any]:
    """Move past the committed case, counting consecutive technical failures."""
    failures = state["technical_failures"] + 1 if outcome.technical_error else 0
    return {**state, "case_index": state["case_index"] + 1, "technical_failures": failures}


def _fingerprint(plan: EvaluationPlan, target: TargetConnection) -> str:
    """Bind a checkpoint to its evaluation plan and target identity."""
    digest = hashlib.sha256()
    for chunk in json.JSONEncoder(sort_keys=True).iterencode(asdict(plan)):
        digest.update(chunk.encode("utf-8"))
    digest.update(target.base_url.encode("utf-8"))
    digest.update(target.model_name.encode("utf-8"))
    return digest.hexdigest()
