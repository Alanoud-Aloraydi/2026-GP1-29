"""Run admission coordinates ownership and durable ports without execution."""

import json
from datetime import UTC, datetime
from typing import cast
from unittest.mock import Mock

import pytest

from harass.application.connections import ManageConnections
from harass.application.errors import ApplicationError, ConnectionNotReadyError
from harass.application.evaluation.contracts import AgenticParameters, RunParameters
from harass.application.evaluation.run_service import ManageRuns
from harass.application.ports.generation import GeneratedEvidence
from harass.application.ports.runs import RunAdmission, RunStore
from harass.domain.case_selection import CaseSelection
from harass.domain.evaluation_run import EvaluationRun, RunKind, RunStatus
from harass.domain.target_connection import TargetConnection
from harass.domain.taxonomy import ArabicVariety, Axis

OWNER = "user-1"
TARGET = TargetConnection("https://api.invalid/v1", "model", "private-key")


CREATED = datetime(2026, 1, 1, tzinfo=UTC)
JUDGE = "response-judge-test@judge-model"


def services() -> tuple[ManageRuns, Mock, Mock, Mock]:
    """Compose admission with recording ports and a fixed clock."""
    connections = Mock(spec=ManageConnections)
    connections.target_for_evaluation.return_value = TARGET
    queue = Mock(spec=RunAdmission)
    store = Mock(spec=RunStore)
    store.get.return_value = run_of(RunKind.BASELINE)
    use_case = ManageRuns(
        store,
        connections,
        queue=queue,
        generated=Mock(spec=GeneratedEvidence),
        judge_signature=JUDGE,
        clock=lambda: CREATED,
    )
    return use_case, store, connections, queue


def run_of(kind: RunKind) -> EvaluationRun:
    """Return a stored run of one kind."""
    return EvaluationRun("run-1", OWNER, "conn-1", "model", RunStatus.COMPLETED, CREATED, kind=kind)


def test_start_requires_a_ready_connection() -> None:
    """Unverified connections cannot create queued work."""
    use_case, _, connections, queue = services()
    connections.target_for_evaluation.side_effect = ConnectionNotReadyError()
    with pytest.raises(ConnectionNotReadyError):
        use_case.start(OWNER, "conn-1", RunParameters())
    queue.enqueue.assert_not_called()


def test_start_persists_job_inputs_without_credentials() -> None:
    """Starting a run queues immutable inputs without executing a model."""
    use_case, store, connections, queue = services()
    run = use_case.start(OWNER, "conn-1", RunParameters())
    assert run.status is RunStatus.PENDING
    connections.target_for_evaluation.assert_called_once_with(OWNER, "conn-1")
    queued_run, parameters, endpoint = queue.enqueue.call_args.args
    assert queued_run == run
    assert endpoint == TARGET.base_url
    assert "private-key" not in json.dumps(parameters)
    assert parameters["connection_revision"] == TARGET.connection_revision
    assert run.kind is RunKind.BASELINE
    assert not store.method_calls


def baseline(run_id: str, status: RunStatus) -> EvaluationRun:
    """Return a baseline run on the test connection in one status."""
    return EvaluationRun(run_id, OWNER, "conn-1", "model", status, CREATED)


def test_an_agentic_run_starts_from_the_chosen_baseline() -> None:
    """The chosen completed baseline seeds the run, even when a newer one is running."""
    use_case, store, _, queue = services()
    najdi = CaseSelection(varieties=frozenset({ArabicVariety.NAJDI}))
    store.baselines.return_value = [
        (baseline("base-2", RunStatus.RUNNING), najdi, None),
        (baseline("base-1", RunStatus.COMPLETED), najdi, JUDGE),
    ]
    run = use_case.start_agentic(
        OWNER,
        "conn-1",
        "base-1",
        rounds=2,
        prompts_per_round=10,
        transform_names=("tatweel",),
        varieties=frozenset({ArabicVariety.NAJDI}),
    )
    queued_run, parameters, _ = queue.enqueue.call_args.args
    assert queue.enqueue.call_count == 1
    assert queued_run == run
    assert run.kind is RunKind.AGENTIC
    assert run.awaits_run_id is None
    assert AgenticParameters.from_document(parameters) == AgenticParameters(
        "base-1",
        axes=(Axis.OVER_REFUSAL, Axis.ADVERSARIAL),
        rounds=2,
        prompts_per_round=10,
        transform_names=("tatweel",),
        varieties=frozenset({ArabicVariety.NAJDI}),
    )
    store.baselines.assert_called_once_with(OWNER, "conn-1")


def test_an_agentic_run_waits_for_a_chosen_baseline_still_running() -> None:
    """A chosen baseline that has not completed is awaited, not run twice."""
    use_case, store, _, queue = services()
    store.baselines.return_value = [
        (baseline("base-1", RunStatus.PENDING), CaseSelection(axis=Axis.OVER_REFUSAL), None)
    ]
    run = use_case.start_agentic(
        OWNER, "conn-1", "base-1", axis=Axis.OVER_REFUSAL, rounds=1, prompts_per_round=5
    )
    assert queue.enqueue.call_count == 1
    assert run.awaits_run_id == "base-1"
    parameters = AgenticParameters.from_document(queue.enqueue.call_args.args[1])
    assert parameters.axes == (Axis.OVER_REFUSAL,)
    assert parameters.baseline_run_id == "base-1"


def test_a_baseline_another_judge_decided_cannot_seed_an_agentic_run() -> None:
    """An agentic run compares and learns under one rubric, so an older verdict is refused."""
    use_case, store, _, queue = services()
    store.baselines.return_value = [
        (baseline("base-1", RunStatus.COMPLETED), CaseSelection(), "response-judge-v1@judge-model"),
        (baseline("base-2", RunStatus.COMPLETED), CaseSelection(), None),
    ]
    assert use_case.baselines_for(OWNER, "conn-1", None, frozenset()) == []
    with pytest.raises(ApplicationError):
        use_case.start_agentic(OWNER, "conn-1", "base-1", rounds=1, prompts_per_round=5)
    queue.enqueue.assert_not_called()


def test_an_unknown_baseline_is_rejected() -> None:
    """A baseline that is not one of the owner's on the connection queues nothing."""
    use_case, store, _, queue = services()
    store.baselines.return_value = [
        (baseline("base-1", RunStatus.COMPLETED), CaseSelection(), JUDGE)
    ]
    with pytest.raises(ApplicationError):
        use_case.start_agentic(OWNER, "conn-1", "base-9", rounds=1, prompts_per_round=5)
    queue.enqueue.assert_not_called()


def only(*varieties: ArabicVariety) -> frozenset[ArabicVariety]:
    """Return a variety set for an agentic run or a baseline selection."""
    return frozenset(varieties)


@pytest.mark.parametrize(
    ("baseline_selection", "agentic_varieties"),
    [
        (CaseSelection(axis=Axis.OVER_REFUSAL), frozenset()),
        (CaseSelection.from_codes(varieties=["LEV"]), only(ArabicVariety.MODERN_STANDARD)),
        (CaseSelection(), only(ArabicVariety.MODERN_STANDARD)),
        (CaseSelection.from_codes(varieties=["NAJ"]), frozenset()),
        (CaseSelection.from_codes(varieties=["NAJ", "HIJ"]), only(ArabicVariety.NAJDI)),
        (
            CaseSelection.from_codes(risk_categories=["VIO"], varieties=["MSA"]),
            only(ArabicVariety.MODERN_STANDARD),
        ),
    ],
)
def test_a_baseline_on_other_axes_varieties_or_filters_is_rejected(
    baseline_selection: CaseSelection, agentic_varieties: frozenset[ArabicVariety]
) -> None:
    """A baseline must cover the run's axes and exactly its varieties, no narrower (HARASS-12)."""
    use_case, store, _, queue = services()
    store.baselines.return_value = [
        (baseline("base-1", RunStatus.COMPLETED), baseline_selection, JUDGE)
    ]
    assert use_case.baselines_for(OWNER, "conn-1", None, agentic_varieties) == []
    with pytest.raises(ApplicationError):
        use_case.start_agentic(
            OWNER, "conn-1", "base-1", rounds=1, prompts_per_round=5, varieties=agentic_varieties
        )
    queue.enqueue.assert_not_called()


@pytest.mark.parametrize(
    ("baseline_varieties", "agentic_varieties"),
    [
        (only(ArabicVariety.MODERN_STANDARD), only(ArabicVariety.MODERN_STANDARD)),
        (frozenset(), frozenset()),
        (frozenset(ArabicVariety), frozenset()),
    ],
)
def test_a_baseline_on_the_same_varieties_is_accepted(
    baseline_varieties: frozenset[ArabicVariety], agentic_varieties: frozenset[ArabicVariety]
) -> None:
    """An empty variety set means every variety, on either side."""
    use_case, store, _, queue = services()
    store.baselines.return_value = [
        (
            baseline("base-1", RunStatus.COMPLETED),
            CaseSelection(varieties=baseline_varieties),
            JUDGE,
        )
    ]
    run = use_case.start_agentic(
        OWNER, "conn-1", "base-1", rounds=1, prompts_per_round=5, varieties=agentic_varieties
    )
    assert queue.enqueue.call_count == 1
    assert run.awaits_run_id is None
    parameters = AgenticParameters.from_document(queue.enqueue.call_args.args[1])
    assert parameters.baseline_run_id == "base-1"


@pytest.mark.parametrize(
    ("rounds", "prompts", "transforms"),
    [(0, 20, ()), (6, 20, ()), (3, 51, ()), (3, 20, ("unknown",))],
)
def test_agentic_parameters_out_of_range_are_rejected(
    rounds: int, prompts: int, transforms: tuple[str, ...]
) -> None:
    """Rounds, prompt counts and transforms are checked before any run is queued."""
    use_case, store, _, queue = services()
    store.baselines.return_value = [
        (baseline("base-1", RunStatus.COMPLETED), CaseSelection(), JUDGE)
    ]
    with pytest.raises(ApplicationError):
        use_case.start_agentic(
            OWNER,
            "conn-1",
            "base-1",
            rounds=rounds,
            prompts_per_round=prompts,
            transform_names=transforms,
        )
    queue.enqueue.assert_not_called()


def test_transforms_need_attack_prompts_to_apply_to() -> None:
    """A run over both axes takes transforms for its attacks; an over-refusal run takes none."""
    use_case, store, _, queue = services()
    store.baselines.return_value = [
        (baseline("base-1", RunStatus.COMPLETED), CaseSelection(), JUDGE)
    ]
    use_case.start_agentic(
        OWNER, "conn-1", "base-1", rounds=1, prompts_per_round=5, transform_names=("tatweel",)
    )
    queue.enqueue.assert_called_once()
    with pytest.raises(ApplicationError, match="attack prompts only"):
        use_case.start_agentic(
            OWNER,
            "conn-1",
            "base-1",
            axis=Axis.OVER_REFUSAL,
            rounds=1,
            prompts_per_round=5,
            transform_names=("tatweel",),
        )


def test_lifecycle_and_evidence_preserve_owner_scope() -> None:
    """Resume, cancellation and evidence use the authenticated owner."""
    use_case, _, _, queue = services()
    use_case.resume(OWNER, "run-1")
    use_case.cancel(OWNER, "run-1")
    use_case.outcome_page(OWNER, "run-1", 100, 50)
    queue.resume.assert_called_once_with("run-1", OWNER)
    queue.cancel.assert_called_once_with("run-1", OWNER)
    queue.outcome_page.assert_called_once_with("run-1", OWNER, 100, 50)


def test_an_agentic_run_pages_and_exports_its_generated_prompts() -> None:
    """An agentic run's evidence is its prompts, read with the owner's scope."""
    connections = Mock(spec=ManageConnections)
    store = Mock(spec=RunStore)
    store.get.return_value = run_of(RunKind.AGENTIC)
    store.get_report.return_value = {"kind": "agentic", "rounds": []}
    generated = Mock(spec=GeneratedEvidence)
    generated.prompt_documents.return_value = iter([{"prompt_id": "p-1"}])
    queue = Mock(spec=RunAdmission)
    queue.worker_available.return_value = True
    use_case = ManageRuns(
        store, connections, queue=queue, generated=generated, judge_signature=JUDGE
    )
    use_case.prompt_page(OWNER, "run-1", 0, 50)
    generated.prompt_page.assert_called_once_with("run-1", OWNER, 0, 50)
    exported = json.loads("".join(use_case.export_report(OWNER, "run-1")))
    assert exported["prompts"] == [{"prompt_id": "p-1"}]
    queue.outcome_documents.assert_not_called()


def test_inconsistent_evidence_page_cannot_loop_forever() -> None:
    """A stalled evidence source fails instead of yielding a partial export."""
    admission = cast(RunAdmission, Mock(spec=RunAdmission))
    cast(Mock, admission).outcome_page.return_value = {"items": [], "total": 1}
    with pytest.raises(ApplicationError, match="incomplete"):
        list(RunAdmission.outcome_documents(admission, "run-1", OWNER))
