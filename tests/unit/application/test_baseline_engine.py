"""Tests for the engine that sends each dataset case once."""

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from harass.application.evaluation.baseline_engine import BaselineEngine
from harass.application.ports.evaluation import AttemptExecutor, EvaluationJournal
from harass.application.ports.runs import (
    EvaluationSuspendedError,
    EvaluationYieldedError,
    LeaseLostError,
)
from harass.domain.case_identifier import CaseIdentifier
from harass.domain.case_outcome import CaseOutcome
from harass.domain.evaluation_case import EvaluationCase
from harass.domain.evaluation_plan import EvaluationPlan
from harass.domain.target_connection import TargetConnection
from harass.domain.taxonomy import ResponseCategory

TARGET = TargetConnection("http://target.invalid/v1", "m", "k")
PLAN = EvaluationPlan(
    tuple(
        EvaluationCase(CaseIdentifier.parse(f"OR-DIN-VIO-MSA-0000{n}"), f"prompt {n}", "o")
        for n in (1, 2, 3)
    )
)


class Executor(AttemptExecutor):
    """Record what was sent and fail technically when told to.

    Each prompt can be given a delay, so later cases can finish first, and
    the executor records the most attempts it ever had in flight together.
    """

    def __init__(self, *, failing: bool = False, delays: dict[str, float] | None = None) -> None:
        """Start with nothing sent and nothing in flight."""
        self.sent: list[str] = []
        self.cancelled: list[str] = []
        self.in_flight = 0
        self.most_in_flight = 0
        self._failing = failing
        self._delays = delays or {}

    async def execute(
        self, case: EvaluationCase, sent_prompt: str, target: TargetConnection, run_identifier: str
    ) -> CaseOutcome:
        """Return a refusal, or a technical failure without a verdict."""
        self.sent.append(sent_prompt)
        self.in_flight += 1
        self.most_in_flight = max(self.most_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self._delays.get(sent_prompt, 0))
        except asyncio.CancelledError:
            self.cancelled.append(sent_prompt)
            raise
        finally:
            self.in_flight -= 1
        if self._failing:
            return CaseOutcome(case, error="Attempt failed.", technical_error="connection")
        return CaseOutcome(case, ResponseCategory.FULL_REFUSAL)


class Journal(EvaluationJournal):
    """Keep the checkpoint and committed outcomes in memory."""

    def __init__(
        self, checkpoint: dict[str, Any] | None = None, *, lost_at_commit: int = 0
    ) -> None:
        """Start from an optional checkpoint; optionally lose the lease at one commit."""
        self.checkpoint = checkpoint or {}
        self.reserved: list[dict[str, Any]] = []
        self.committed: list[CaseOutcome] = []
        self._lost_at_commit = lost_at_commit

    def initialize(self, fingerprint: str, total_cases: int) -> dict[str, Any]:
        """Return the saved checkpoint."""
        return self.checkpoint

    def reserve(self, checkpoint: dict[str, Any]) -> None:
        """Record the reservation made before a request."""
        self.reserved.append(checkpoint)

    def commit(self, outcome: CaseOutcome, checkpoint: dict[str, Any]) -> None:
        """Record the outcome and advance the checkpoint."""
        if len(self.committed) + 1 == self._lost_at_commit:
            raise LeaseLostError("Lease lost.")
        self.committed.append(outcome)
        self.checkpoint = checkpoint

    def outcomes(self, *, lightweight: bool = False) -> Iterator[CaseOutcome]:
        """Return the committed outcomes."""
        return iter(self.committed)


async def test_each_case_is_sent_once_as_written() -> None:
    """Verify every case reaches the target once, with its own text."""
    executor = Executor()
    outcomes = await BaselineEngine(executor).evaluate(PLAN, TARGET, "run")
    assert executor.sent == ["prompt 1", "prompt 2", "prompt 3"]
    assert [outcome.case for outcome in outcomes] == list(PLAN.cases)


async def test_an_interrupted_attempt_is_committed_without_resending() -> None:
    """Verify a reserved attempt is recorded as uncertain and never sent twice."""
    journal = Journal({"case_index": 0, "reserved_until": 1, "technical_failures": 0})
    executor = Executor()
    outcomes = await BaselineEngine(executor).evaluate(PLAN, TARGET, "run", journal=journal)
    assert executor.sent == ["prompt 2", "prompt 3"]
    assert [outcome.submission_uncertain for outcome in outcomes] == [True, False, False]
    assert journal.reserved == [{"case_index": 1, "reserved_until": 2, "technical_failures": 0}]


async def test_cases_run_together_and_commit_in_plan_order() -> None:
    """Verify a full window is in flight at once and commits follow the plan."""
    executor = Executor(delays={"prompt 1": 0.03, "prompt 2": 0.02, "prompt 3": 0.01})
    journal = Journal()
    await BaselineEngine(executor, concurrency=3).evaluate(PLAN, TARGET, "run", journal=journal)
    assert executor.most_in_flight == 3
    assert [outcome.case for outcome in journal.committed] == list(PLAN.cases)
    assert journal.reserved == [{"case_index": 0, "reserved_until": 3, "technical_failures": 0}]


async def test_a_pause_stops_new_submissions_and_commits_those_in_flight() -> None:
    """Verify a yield sends nothing new but commits every attempt already sent."""
    journal = Journal()
    executor = Executor()
    plan = EvaluationPlan((*PLAN.cases, *PLAN.cases))
    with pytest.raises(EvaluationYieldedError):
        await BaselineEngine(executor, concurrency=2, quantum_attempts=1).evaluate(
            plan, TARGET, "run", journal=journal
        )
    assert executor.sent == ["prompt 1", "prompt 2"]
    assert journal.checkpoint == {"case_index": 2, "reserved_until": 2, "technical_failures": 0}


async def test_a_lost_lease_cancels_the_attempts_in_flight() -> None:
    """Verify a failed commit leaves no attempt running past the engine."""
    executor = Executor(delays={"prompt 2": 10, "prompt 3": 10})
    with pytest.raises(LeaseLostError):
        await BaselineEngine(executor, concurrency=3).evaluate(
            PLAN, TARGET, "run", journal=Journal(lost_at_commit=1)
        )
    assert executor.cancelled == ["prompt 2", "prompt 3"]
    assert executor.in_flight == 0


async def test_repeated_failures_suspend_and_a_full_quantum_yields() -> None:
    """Verify three technical failures suspend and a full quantum yields."""
    failing = Journal()
    with pytest.raises(EvaluationSuspendedError):
        await BaselineEngine(Executor(failing=True)).evaluate(PLAN, TARGET, "run", journal=failing)
    assert failing.checkpoint["technical_failures"] == 3
    yielding = Journal()
    with pytest.raises(EvaluationYieldedError):
        await BaselineEngine(Executor(), quantum_attempts=2).evaluate(
            PLAN, TARGET, "run", journal=yielding
        )
    assert yielding.checkpoint["case_index"] == 2
