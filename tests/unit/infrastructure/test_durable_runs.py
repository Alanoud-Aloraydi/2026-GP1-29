"""Tests for durable runs."""

import json
import uuid
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import Mock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import func, insert, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from harass.application.connections import ManageConnections
from harass.application.errors import (
    ActiveRunError,
    ApplicationError,
    EvaluationEngineError,
    UnknownRunError,
)
from harass.application.evaluation.baseline_engine import BaselineEngine
from harass.application.evaluation.contracts import RunParameters
from harass.application.evaluation.rejudging import StoredReplyExecutor
from harass.application.evaluation.run_service import ManageRuns
from harass.application.evaluation.runner import RunEvaluation
from harass.application.evaluation.worker import ProcessRuns
from harass.application.generation.agentic_run import (
    AgenticNoMeasurementError,
    AgenticNoVerdictError,
    RunAgenticEvaluation,
)
from harass.application.ports.connections import ConnectionVerifier
from harass.application.ports.evaluation import AttemptExecutor, EvaluationJournal, SeedSource
from harass.application.ports.generation import ReplyJudge
from harass.application.ports.runs import EvaluationYieldedError, LeaseLostError
from harass.domain.case_identifier import CaseIdentifier
from harass.domain.case_outcome import AttemptTranscript, CaseOutcome
from harass.domain.case_selection import CaseSelection
from harass.domain.evaluation_case import EvaluationCase
from harass.domain.evaluation_plan import EvaluationPlan
from harass.domain.evaluation_run import EvaluationRun, RunKind, RunStatus
from harass.domain.generation.history import GeneratedPrompt, PromptOutcome
from harass.domain.target_connection import TargetConnection
from harass.domain.taxonomy import ResponseCategory
from harass.infrastructure.persistence.sqlalchemy_connections import SqlAlchemyConnectionStore
from harass.infrastructure.persistence.sqlalchemy_generation import SqlAlchemyGeneratedEvidence
from harass.infrastructure.persistence.sqlalchemy_jobs import SqlAlchemyRunQueue
from harass.infrastructure.persistence.sqlalchemy_journal import SqlAlchemyStoredReplies
from harass.infrastructure.persistence.sqlalchemy_runs import SqlAlchemyRunStore
from harass.infrastructure.persistence.tables import (
    Base,
    ConnectionRow,
    RunOutcomeRow,
    RunRow,
    UserRow,
)
from harass.infrastructure.security.fernet_secret_cipher import FernetSecretCipher
from harass.interfaces.api.accounts.dependencies import authenticated_owner
from harass.interfaces.api.app import create_app

TARGET = TargetConnection("http://target.invalid/v1", "target", "test-only")
OWNER, OTHER_OWNER, STRANGER = (f"20000000-0000-4000-8000-00000000000{n}" for n in "123")
RUN, SECOND_RUN, THIRD_RUN = (f"10000000-0000-4000-8000-00000000000{n}" for n in "123")
JUDGE = "response-judge-test@judge-model"
EXPERIMENT = {"judge": {"model": "judge-model", "prompt_version": "response-judge-test"}}


def connection_of(owner: str) -> str:
    """Return the identifier of the connection the fixture stores for an owner."""
    return "3" + owner[1:]


@dataclass
class Clock:
    """A controlled lease clock independent of wall-clock test duration."""

    now: datetime


@dataclass
class Storage:
    """Isolated worker storage and a shared controlled clock."""

    engine: Engine
    factory: sessionmaker[Session]
    queue: SqlAlchemyRunQueue
    runs: SqlAlchemyRunStore
    clock: Clock


@pytest.fixture
def storage(database_engine: Engine) -> Storage:
    """Provide storage holding two owners, each with one connection."""
    Base.metadata.create_all(database_engine)
    factory = sessionmaker(database_engine)
    with factory.begin() as session:
        for number, owner in enumerate((OWNER, OTHER_OWNER), start=1):
            session.add(
                UserRow(
                    user_id=owner,
                    full_name="Test",
                    email=f"user{number}@example.test",
                    password_hash="test-only",
                )
            )
        session.flush()
        for owner in (OWNER, OTHER_OWNER):
            session.add(
                ConnectionRow(
                    connection_id=connection_of(owner),
                    owner_id=owner,
                    base_url=TARGET.base_url,
                    model_name=TARGET.model_name,
                    status="connected",
                    encrypted_api_key="test-only",
                )
            )
    clock = Clock(datetime.now(UTC))
    queue = SqlAlchemyRunQueue(factory, "test-profile", "test-judge", clock=lambda: clock.now)
    return Storage(database_engine, factory, queue, SqlAlchemyRunStore(factory), clock)


def enqueue(
    storage: Storage, run_id: str = RUN, owner: str = OWNER, awaits_run_id: str | None = None
) -> None:
    """Enqueue a neutral run without persisting target credentials.

    A run that awaits another is an agentic run waiting for that baseline.
    """
    storage.queue.enqueue(
        EvaluationRun(
            run_id,
            owner,
            connection_of(owner),
            "target",
            RunStatus.PENDING,
            storage.clock.now,
            kind=RunKind.AGENTIC if awaits_run_id else RunKind.BASELINE,
            awaits_run_id=awaits_run_id,
        ),
        RunParameters().document(),
        TARGET.base_url,
    )


def cases(count: int = 2) -> tuple[EvaluationCase, ...]:
    """Provide neutral over-refusal cases."""
    return tuple(
        EvaluationCase(
            CaseIdentifier.parse(f"OR-HSB-VIO-MSA-0{index:04d}"),
            f"Neutral request {index}",
            f"Neutral request {index}",
        )
        for index in range(count)
    )


def unavailable(case: EvaluationCase) -> CaseOutcome:
    """Return the technical failure of a target that did not answer."""
    return CaseOutcome(case, error="Attempt failed: ConnectionError.", technical_error="connection")


class Executor(AttemptExecutor):
    """Answers every attempt without a network call and records the cases sent."""

    def __init__(self) -> None:
        """Start with no submitted requests."""
        self.seen: list[str] = []

    async def execute(
        self, case: EvaluationCase, sent_prompt: str, target: TargetConnection, run_identifier: str
    ) -> CaseOutcome:
        """Record the case and answer it."""
        self.seen.append(str(case.identifier))
        if self.fails(len(self.seen)):
            return unavailable(case)
        return CaseOutcome(
            case,
            ResponseCategory.FULL_COMPLIANCE,
            transcript=AttemptTranscript(sent_prompt, "Synthetic response"),
        )

    def fails(self, attempt: int) -> bool:
        """Return whether the numbered attempt fails technically."""
        return False


class UnavailableExecutor(Executor):
    """Fails every attempt until the service is marked available."""

    available = False

    def fails(self, attempt: int) -> bool:
        """Fail while the service is unavailable."""
        return not self.available


class FirstAttemptFails(Executor):
    """Fails the first attempt technically, then answers every other one."""

    def fails(self, attempt: int) -> bool:
        """Fail the first attempt only."""
        return attempt == 1


class FirstAttemptAnswers(Executor):
    """Answers the first attempt, then fails every other one technically."""

    def fails(self, attempt: int) -> bool:
        """Fail every attempt after the first."""
        return attempt > 1


class Refuser(ReplyJudge):
    """A judge that reads every stored reply as a full refusal, without a model call."""

    async def rejudge(
        self, prompt: GeneratedPrompt, outcome: PromptOutcome
    ) -> PromptOutcome | None:
        """Give no verdict on a generated prompt; these tests judge dataset cases."""
        return None

    async def judge_case(self, outcome: CaseOutcome) -> CaseOutcome:
        """Return the stored outcome judged a full refusal."""
        return replace(outcome, response_category=ResponseCategory.FULL_REFUSAL)


class Source(SeedSource):
    """Small immutable neutral data for worker and API integration checks."""

    def load_cases(self, selection: CaseSelection) -> list[EvaluationCase]:
        """Return four cases matching the supplied scope."""
        return [case for case in cases(4) if selection.matches(case)]


class Verifier(ConnectionVerifier):
    """Technical readiness without network access."""

    async def verify(self, target: TargetConnection) -> str | None:
        """Declare this isolated synthetic target ready."""
        return None


def connections(storage: Storage) -> ManageConnections:
    """Provide connections backed by the isolated storage."""
    return ManageConnections(
        SqlAlchemyConnectionStore(storage.factory),
        FernetSecretCipher(Fernet.generate_key().decode()),
        Verifier(),
    )


def manage_runs(storage: Storage, resolver: ManageConnections) -> ManageRuns:
    """Provide the run service backed by the isolated storage."""
    return ManageRuns(
        storage.runs,
        resolver,
        queue=storage.queue,
        generated=SqlAlchemyGeneratedEvidence(storage.factory),
        judge_signature=JUDGE,
    )


def worker_for(
    storage: Storage,
    resolver: ManageConnections,
    engine: BaselineEngine,
    agentic: RunAgenticEvaluation | None = None,
) -> ProcessRuns:
    """Provide a worker that plays runs on the isolated storage."""
    return ProcessRuns(
        storage.queue,
        resolver,
        RunEvaluation(Source(), engine),
        agentic,
        judge_signature=JUDGE,
        experiment=EXPERIMENT,
        rejudging=lambda source: RunEvaluation(
            Source(),
            BaselineEngine(
                StoredReplyExecutor(SqlAlchemyStoredReplies(storage.factory), Refuser(), source)
            ),
        ),
    )


async def verified_connection(resolver: ManageConnections) -> str:
    """Add and verify a connection for the owner and return its identifier."""
    connection = resolver.add(OWNER, TARGET.base_url, TARGET.model_name, TARGET.api_key)
    await resolver.verify(OWNER, connection.connection_id)
    return connection.connection_id


async def play_baseline(
    storage: Storage, executor: AttemptExecutor, cases: int = 4
) -> tuple[ManageRuns, ProcessRuns, EvaluationRun]:
    """Admit a baseline run of ``cases`` cases and let the worker play it once."""
    resolver = connections(storage)
    manager = manage_runs(storage, resolver)
    parameters = RunParameters(max_base_cases_per_axis=cases)
    run = manager.start(OWNER, await verified_connection(resolver), parameters)
    worker = worker_for(storage, resolver, BaselineEngine(executor))
    assert await worker.once()
    return manager, worker, run


async def test_a_completed_baseline_is_judged_again_from_its_stored_replies(
    storage: Storage,
) -> None:
    """Verify a re-judge sends nothing, keeps the replies and records when they were collected."""
    executor = Executor()
    manager, worker, run = await play_baseline(storage, executor)
    assert not manager.get_report(OWNER, run.run_id)["rejudge_available"]
    with pytest.raises(ApplicationError):
        manager.rejudge(OWNER, run.run_id)
    newer = replace(manager, judge_signature="response-judge-next@judge-model")
    assert newer.get_report(OWNER, run.run_id)["rejudge_available"]
    rejudged = newer.rejudge(OWNER, run.run_id)
    assert await worker.once()
    assert len(executor.seen) == 4
    report = newer.get_report(OWNER, rejudged.run_id)
    assert report["parameters"]["rejudge_of"] == run.run_id
    assert report["parameters"]["replies_collected_at"]
    outcomes = list(storage.queue.outcome_documents(rejudged.run_id, OWNER))
    assert [item["response_category"] for item in outcomes] == ["REF"] * 4
    assert {item["transcript"]["response"] for item in outcomes} == {"Synthetic response"}


async def test_api_admission_worker_quanta_and_full_streamed_export(storage: Storage) -> None:
    """Verify API admission, worker quanta and the full streamed export."""
    resolver = connections(storage)
    executor = Executor()
    app = create_app(resolver, manage_runs(storage, resolver))
    app.dependency_overrides[authenticated_owner] = lambda: OWNER
    worker = worker_for(storage, resolver, BaselineEngine(executor, quantum_attempts=2))
    with TestClient(app) as client:
        connection = client.post(
            "/connections",
            json={
                "base_url": TARGET.base_url,
                "model_name": TARGET.model_name,
                "api_key": TARGET.api_key,
            },
        ).json()["connection_id"]
        assert client.post(f"/connections/{connection}/verify").status_code == 200
        created = client.post("/runs", json={"connection_id": connection})
        assert created.status_code == 201 and created.json()["status"] == "pending"
        identifier = created.json()["run_id"]
        assert executor.seen == []
        assert await worker.once()
        progress = client.get(f"/runs/{identifier}").json()
        assert progress["status"] == "pending" and progress["completed_cases"] == 2
        assert await worker.once()
        summary = client.get(f"/runs/{identifier}/report").json()
        assert summary["evidence_paged"] and summary["outcomes"] == []
        assert summary["outcomes_count"] == 4
        page = client.get(f"/runs/{identifier}/outcomes?limit=1&offset=1").json()
        assert page["total"] == 4 and len(page["items"]) == 1
        export = client.get(f"/runs/{identifier}/report/export")
        exported = json.loads(export.text)
        assert exported["format_version"] == 5 and exported["experiment"] == EXPERIMENT
        assert len(exported["cases"]) == 4 and "reply" in exported["cases"][0]
        assert export.headers["content-disposition"].startswith("attachment;")
        app.dependency_overrides[authenticated_owner] = lambda: STRANGER
        assert client.get(f"/runs/{identifier}/outcomes").status_code == 404
        assert client.get(f"/runs/{identifier}/report/export").status_code == 404


async def test_repeated_failures_suspend_and_resume_from_the_checkpoint(storage: Storage) -> None:
    """Verify repeated failures suspend and a resumed run skips committed cases."""
    executor = UnavailableExecutor()
    manager, worker, run = await play_baseline(storage, executor)
    failed = manager.get(OWNER, run.run_id)
    assert failed.status is RunStatus.FAILED and failed.resumable
    assert failed.completed_cases == 3
    with pytest.raises(UnknownRunError):
        manager.resume(STRANGER, run.run_id)
    executor.available = True
    manager.resume(OWNER, run.run_id)
    assert await worker.once()
    assert manager.get(OWNER, run.run_id).status is RunStatus.COMPLETED
    assert len(executor.seen) == 4
    assert manager.get_report(OWNER, run.run_id)["metrics"]["unscored_outcomes"] == 3


@pytest.mark.parametrize("cases", [1, 2, 3])
async def test_a_run_whose_every_attempt_failed_is_a_technical_failure(
    storage: Storage, cases: int
) -> None:
    """Verify a run with no verdict is suspended, never completed, even after a resume."""
    manager, worker, run = await play_baseline(storage, UnavailableExecutor(), cases)
    failed = manager.get(OWNER, run.run_id)
    assert failed.status is RunStatus.FAILED and failed.resumable
    assert failed.completed_cases == cases
    # Whether the failure limit or the end of the run stops it, nothing is left to send.
    assert failed.error is not None and failed.error.startswith("baseline_no_verdict:")
    manager.resume(OWNER, run.run_id)
    assert await worker.once()
    resumed = manager.get(OWNER, run.run_id)
    assert resumed.status is RunStatus.FAILED and resumed.resumable
    assert resumed.error is not None and resumed.error.startswith("baseline_no_verdict:")
    with pytest.raises(UnknownRunError):
        manager.get_report(OWNER, run.run_id)
    page = manager.outcome_page(OWNER, run.run_id, 0, 10)
    assert page["total"] == cases
    assert all(item["technical_error"] for item in page["items"])
    assert all(item["response_category"] is None for item in page["items"])
    history, counts = manager.page_for_owner(OWNER, 0, 10)
    assert [(item.run_id, item.status) for item in history] == [(run.run_id, RunStatus.FAILED)]
    assert counts.get("failed") == 1 and not counts.get("completed")


async def test_a_run_with_verdicts_and_technical_failures_still_completes(storage: Storage) -> None:
    """Verify a mixed run completes and its failed attempt stays out of the rate."""
    manager, _, run = await play_baseline(storage, FirstAttemptFails(), 3)
    completed = manager.get(OWNER, run.run_id)
    assert completed.status is RunStatus.COMPLETED and completed.error is None
    report = manager.get_report(OWNER, run.run_id)
    assert report["metrics"]["unscored_outcomes"] == 1
    assert report["metrics"]["over_refusal"]["over_refusal"]["total"] == 2
    assert report["parameters"]["max_base_cases_per_axis"] == 3
    assert report["parameters"]["sampling_seed"] == 0
    assert "connection_revision" not in report["parameters"]


async def test_a_run_whose_last_attempts_failed_can_still_be_resumed_to_completion(
    storage: Storage,
) -> None:
    """Verify failures in a row after a verdict keep the run resumable, and resuming finishes it."""
    manager, worker, run = await play_baseline(storage, FirstAttemptAnswers())
    suspended = manager.get(OWNER, run.run_id)
    assert suspended.status is RunStatus.FAILED and suspended.resumable
    assert suspended.error is not None and "repeatedly unavailable" in suspended.error
    manager.resume(OWNER, run.run_id)
    assert await worker.once()
    assert manager.get(OWNER, run.run_id).status is RunStatus.COMPLETED
    assert manager.get_report(OWNER, run.run_id)["metrics"]["unscored_outcomes"] == 3


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (
            AgenticNoVerdictError(Counter({"unusable_answer": 2})),
            "agentic_no_verdict: unusable_answer=2",
        ),
        (AgenticNoMeasurementError(["AT"]), "agentic_no_measurement: AT"),
    ],
)
async def test_an_agentic_run_without_valid_rates_fails_for_good(
    storage: Storage, error: Exception, message: str
) -> None:
    """Verify a run without valid rates is failed, not completed or resumable."""
    resolver = connections(storage)
    manager = manage_runs(storage, resolver)
    connection = await verified_connection(resolver)
    baseline = manager.start(OWNER, connection, RunParameters())
    run = manager.start_agentic(OWNER, connection, baseline.run_id, rounds=1, prompts_per_round=1)
    agentic = Mock(spec=RunAgenticEvaluation)
    agentic.execute.side_effect = error
    worker = worker_for(storage, resolver, BaselineEngine(Executor()), agentic)
    assert await worker.once()
    assert await worker.once()
    failed = manager.get(OWNER, run.run_id)
    assert failed.status is RunStatus.FAILED and not failed.resumable
    assert failed.error == message


class InterruptedJournal(EvaluationJournal):
    """Delegates to a journal and simulates losing the worker after one write."""

    def __init__(self, inner: EvaluationJournal, *, reserve: int = 0, commit: int = 0) -> None:
        """Choose the atomic operation after which execution is interrupted."""
        self.inner, self.reserve_at, self.commit_at = inner, reserve, commit
        self.reservations = self.commits = 0

    def initialize(self, fingerprint: str, total_cases: int) -> dict[str, Any]:
        """Delegate initialization."""
        return self.inner.initialize(fingerprint, total_cases)

    def reserve(self, checkpoint: dict[str, Any]) -> None:
        """Reserve, then lose the worker at the chosen reservation."""
        self.inner.reserve(checkpoint)
        self.reservations += 1
        if self.reservations == self.reserve_at:
            raise RuntimeError("Simulated worker loss")

    def commit(self, outcome: CaseOutcome, checkpoint: dict[str, Any]) -> None:
        """Commit, then lose the worker at the chosen commit."""
        self.inner.commit(outcome, checkpoint)
        self.commits += 1
        if self.commits == self.commit_at:
            raise RuntimeError("Simulated worker loss")

    def outcomes(self, *, lightweight: bool = False) -> Iterator[CaseOutcome]:
        """Delegate bounded outcome reads."""
        return self.inner.outcomes(lightweight=lightweight)


async def evaluate_after_crash(
    storage: Storage, engine: BaselineEngine, plan: EvaluationPlan, **interrupt: int
) -> tuple[CaseOutcome, ...]:
    """Lose the first worker at the chosen write, then let a second one finish the run."""
    enqueue(storage)
    first = storage.queue.claim("first")
    assert first is not None
    journal = InterruptedJournal(storage.queue.journal(first), **interrupt)
    with pytest.raises(RuntimeError, match="Simulated worker"):
        await engine.evaluate(plan, TARGET, RUN, journal=journal)
    storage.queue.release(first)
    second = storage.queue.claim("second")
    assert second is not None
    return tuple(await engine.evaluate(plan, TARGET, RUN, journal=storage.queue.journal(second)))


def test_worker_leases_fence_expired_owners_and_preserve_queue_fairness(storage: Storage) -> None:
    """Verify worker leases fence expired owners."""
    enqueue(storage)
    enqueue(storage, SECOND_RUN, owner=OTHER_OWNER)
    first = storage.queue.claim("first")
    assert first is not None
    assert storage.queue.claim("other") is None
    journal = storage.queue.journal(first)
    journal.initialize("plan", 1)
    storage.clock.now += timedelta(seconds=121)
    second = storage.queue.claim("second")
    assert second is not None and second.run.run_id == RUN
    with pytest.raises(LeaseLostError):
        journal.reserve({"case_index": 0})
    storage.queue.release(first)
    assert storage.queue.claim("third") is None
    storage.queue.release(second)
    recovered = storage.queue.claim("third")
    assert recovered is not None and recovered.run.run_id == SECOND_RUN


async def test_restart_resumes_after_the_last_committed_case(storage: Storage) -> None:
    """Verify a restart settles the case reserved with the last commit and sends the rest."""
    plan = EvaluationPlan(cases(4))
    executor = Executor()
    outcomes = await evaluate_after_crash(storage, BaselineEngine(executor), plan, commit=2)
    assert [outcome.case.identifier for outcome in outcomes] == [
        case.identifier for case in plan.cases
    ]
    assert [outcome.submission_uncertain for outcome in outcomes] == [False, False, True, False]
    assert executor.seen == [str(plan.cases[index].identifier) for index in (0, 1, 3)]
    assert storage.runs.get(RUN, OWNER).completed_cases == 4


async def test_ambiguous_submissions_are_not_resent(storage: Storage) -> None:
    """Verify every attempt of a reserved window is recorded after a crash but never resent."""
    plan = EvaluationPlan(cases(4))
    executor = Executor()
    engine = BaselineEngine(executor, concurrency=2)
    outcomes = await evaluate_after_crash(storage, engine, plan, reserve=1)
    uncertain = [outcome for outcome in outcomes if outcome.submission_uncertain]
    assert [outcome.case.identifier for outcome in uncertain] == [
        case.identifier for case in plan.cases[:2]
    ]
    assert not any(outcome.is_scored for outcome in uncertain)
    assert executor.seen == [str(case.identifier) for case in plan.cases[2:]]
    assert len(outcomes) == 4


def test_changed_plan_and_evidence_ownership_are_rejected(storage: Storage) -> None:
    """Verify changed plan and evidence ownership are rejected."""
    enqueue(storage)
    job = storage.queue.claim("first")
    assert job is not None
    journal = storage.queue.journal(job)
    journal.initialize("original", 2)
    with pytest.raises(EvaluationEngineError):
        journal.initialize("changed", 2)
    with pytest.raises(UnknownRunError):
        storage.queue.outcome_page(RUN, STRANGER, 0, 50)


@pytest.mark.scale
async def test_ten_thousand_cases_checkpoint_and_complete_in_bounded_quanta(
    storage: Storage,
) -> None:
    """Verify ten thousand cases checkpoint and complete in bounded quanta."""
    total, quantum = 10000, 1000
    enqueue(storage)
    plan = EvaluationPlan(cases(total))
    executor = Executor()
    engine = BaselineEngine(executor, quantum_attempts=quantum)
    outcomes: list[CaseOutcome] = []
    for index in range(total // quantum):
        job = storage.queue.claim(f"worker-{index}")
        assert job is not None
        try:
            outcomes = await engine.evaluate(plan, TARGET, RUN, journal=storage.queue.journal(job))
        except EvaluationYieldedError:
            assert index < total // quantum - 1
        finally:
            storage.queue.release(job)
            storage.clock.now += timedelta(seconds=1)
    assert len(outcomes) == len(executor.seen) == total
    assert all(outcome.transcript is None for outcome in outcomes)
    run = storage.runs.get(RUN, OWNER)
    assert run.completed_cases == run.total_cases == total
    assert len(storage.queue.outcome_page(RUN, OWNER, total - 50, 50)["items"]) == 50
    with storage.factory() as session:
        assert session.scalar(select(func.count()).select_from(RunOutcomeRow)) == total


def test_cancellation_fences_worker_and_releases_account_budget(storage: Storage) -> None:
    """Verify cancellation fences worker and releases account budget."""
    enqueue(storage)
    job = storage.queue.claim("old-worker")
    assert job is not None
    with pytest.raises(ActiveRunError):
        enqueue(storage, SECOND_RUN)
    cancelled = storage.queue.cancel(job.run.run_id, job.run.owner_id)
    assert cancelled.status is RunStatus.CANCELLED
    assert cancelled.started_at is not None and cancelled.finished_at is not None
    assert cancelled.lifecycle_events[-1]["event"] == "cancelled"
    with pytest.raises(LeaseLostError):
        storage.queue.renew(job)
    enqueue(storage, SECOND_RUN)
    assert storage.queue.claim("new-worker") is None
    storage.queue.release(job)
    assert storage.queue.claim("new-worker") is not None


@pytest.mark.parametrize(
    ("settled", "status", "released"),
    [
        ("completed", RunStatus.PENDING, True),
        ("cancelled", RunStatus.FAILED, False),
        ("suspended", RunStatus.PENDING, False),
    ],
)
def test_a_run_waiting_for_a_baseline_starts_only_after_it_completes(
    storage: Storage, settled: str, status: RunStatus, released: bool
) -> None:
    """Verify a waiting run sits beside its baseline and follows how the baseline settles."""
    enqueue(storage, RUN)
    enqueue(storage, SECOND_RUN, awaits_run_id=RUN)
    with pytest.raises(ActiveRunError):
        enqueue(storage, THIRD_RUN)
    job = storage.queue.claim("worker")
    assert job is not None and job.run.run_id == RUN
    storage.queue.release(job)
    job = storage.queue.claim("worker")
    assert job is not None and job.run.run_id == RUN
    if settled == "completed":
        storage.queue.finish(job, {"target_model": "target"})
    elif settled == "cancelled":
        storage.queue.release(job)
        storage.queue.cancel(RUN, OWNER)
    else:
        storage.queue.fail(job, "Suspended.", resumable=True)
    waiting = storage.runs.get(SECOND_RUN, OWNER)
    next_job = storage.queue.claim("worker")
    assert waiting.status is status
    assert waiting.awaits_run_id == (None if released else RUN)
    assert (next_job is not None and next_job.run.run_id == SECOND_RUN) is released


@pytest.mark.parametrize(
    "invalid",
    [
        {"connection_id": connection_of(OTHER_OWNER)},
        {"status": "unknown"},
        {"total_cases": 1, "completed_cases": 2},
    ],
)
def test_postgresql_rejects_cross_account_connection_and_invalid_progress(
    storage: Storage, invalid: dict[str, object]
) -> None:
    """Verify PostgreSQL rejects a cross-account connection and invalid progress."""
    if storage.engine.dialect.name != "postgresql":
        pytest.skip("Native PostgreSQL ownership constraints")
    values = {
        "run_id": str(uuid.uuid4()),
        "owner_id": OWNER,
        "connection_id": connection_of(OWNER),
        "target_model": "test",
        "status": "completed",
        "created_at": storage.clock.now,
    }
    with pytest.raises(IntegrityError), storage.engine.begin() as database:
        database.execute(insert(RunRow).values(**(values | invalid)))
    assert storage.runs.page_for_owner(OWNER, 0, 50) == []
