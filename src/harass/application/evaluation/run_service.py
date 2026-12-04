"""Manage evaluation admission, lifecycle and stored reports."""

import json
import uuid
from collections.abc import Callable, Iterator
from dataclasses import KW_ONLY, dataclass, replace
from datetime import UTC, datetime
from typing import Any

from harass.application.connections import ManageConnections
from harass.application.errors import ApplicationError
from harass.application.evaluation.contracts import AgenticParameters, RunParameters
from harass.application.ports.generation import GeneratedEvidence
from harass.application.ports.runs import RunAdmission, RunStore
from harass.application.reporting.export import export_case, export_summary, exportable
from harass.domain.case_selection import CaseSelection
from harass.domain.evaluation_run import EvaluationRun, RunKind, RunStatus
from harass.domain.generation.transforms import adapter_sequence
from harass.domain.taxonomy import ArabicVariety, Axis

AGENTIC_AXES = (Axis.OVER_REFUSAL, Axis.ADVERSARIAL)


@dataclass(frozen=True)
class ManageRuns:
    """Coordinate verified connections and evaluation persistence.

    ``generated`` reads the prompts that are an agentic run's evidence, and
    ``judge_signature`` names the current response judge, the only one whose
    baseline verdicts an agentic run may be compared with and learn from.
    """

    run_store: RunStore
    connections: ManageConnections
    _: KW_ONLY
    queue: RunAdmission
    generated: GeneratedEvidence
    judge_signature: str
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)

    def resume(self, owner_id: str, run_id: str) -> EvaluationRun:
        """Resume suspended work from its durable checkpoint."""
        return self.queue.resume(run_id, owner_id)

    def outcome_page(self, owner_id: str, run_id: str, offset: int, limit: int) -> dict[str, Any]:
        """Read a bounded page of a baseline run's owner-scoped attempt evidence."""
        return self.queue.outcome_page(run_id, owner_id, offset, limit)

    def prompt_page(self, owner_id: str, run_id: str, offset: int, limit: int) -> dict[str, Any]:
        """Read a bounded page of an agentic run's generated prompts with their replies."""
        return self.generated.prompt_page(run_id, owner_id, offset, limit)

    def export_report(self, owner_id: str, run_id: str) -> Iterator[str]:
        """Stream a complete report without loading all evidence.

        The report is read before streaming starts, so a missing or foreign run
        fails as an error response rather than halfway through a download. A
        report that records its experiment is reshaped into the shared export
        format; an older one is streamed as it was stored.
        """
        document = {**self.get_report(owner_id, run_id)}
        document.pop("outcomes", None)
        agentic = document.get("kind") == RunKind.AGENTIC
        records = (
            self.generated.prompt_documents(run_id, owner_id)
            if agentic
            else self.queue.outcome_documents(run_id, owner_id)
        )
        if not exportable(document):
            return _report_chunks(document, "prompts" if agentic else "outcomes", records)
        return _report_chunks(export_summary(document), "cases", map(export_case, records))

    def get(self, owner_id: str, run_id: str) -> EvaluationRun:
        """Read an owned run and the current worker availability."""
        run = self.run_store.get(run_id, owner_id)
        return replace(run, worker_available=self.queue.worker_available())

    def get_report(self, owner_id: str, run_id: str) -> dict[str, Any]:
        """Return the stored report document of the owner's completed run.

        ``rejudge_available`` tells the page whether the current judge may
        judge the run's stored replies again.

        Raises: UnknownRunError: If the run or its report does not exist for
        the owner.
        """
        run = self.get(owner_id, run_id)
        report = self.run_store.get_report(run_id, owner_id)
        return {
            **report,
            "rejudge_available": self._rejudgeable(run, report),
            "lifecycle": {
                "created_at": run.created_at.isoformat(),
                "started_at": run.started_at.isoformat() if run.started_at else None,
                "finished_at": run.finished_at.isoformat() if run.finished_at else None,
                "events": run.lifecycle_events,
            },
        }

    def page_for_owner(
        self, owner_id: str, offset: int, limit: int
    ) -> tuple[list[EvaluationRun], dict[str, int]]:
        """Read history pages and aggregate owner-scoped status counts."""
        return self.run_store.page_for_owner(
            owner_id, offset, limit
        ), self.run_store.counts_for_owner(owner_id)

    def start(self, owner_id: str, connection_id: str, parameters: RunParameters) -> EvaluationRun:
        """Create a pending baseline run for a connection that passed its test.

        Raises: ConnectionNotReadyError: If the connection is untested or
        failed. UnknownConnectionError: If the owner has no such connection.
        """
        return self._enqueue(owner_id, connection_id, RunKind.BASELINE, parameters.document())

    def start_agentic(
        self,
        owner_id: str,
        connection_id: str,
        baseline_run_id: str,
        *,
        axis: Axis | None = None,
        rounds: int,
        prompts_per_round: int,
        transform_names: tuple[str, ...] = (),
        varieties: frozenset[ArabicVariety] = frozenset(),
    ) -> EvaluationRun:
        """Create a pending agentic run on one axis, or both when ``axis`` is None.

        The run is seeded from the baseline run the client chose, which must
        be one of ``baselines_for``; one that has not completed yet is awaited.

        Raises:
            ApplicationError: If the baseline does not cover the run, or the
                rounds, prompt count or transforms are invalid.
            ActiveRunError: If another run of the owner is active.
            ConnectionNotReadyError: If the connection is untested or failed.
            UnknownConnectionError: If the owner has no such connection.
        """
        baseline = next(
            (
                run
                for run in self.baselines_for(owner_id, connection_id, axis, varieties)
                if run.run_id == baseline_run_id
            ),
            None,
        )
        if baseline is None:
            raise ApplicationError("The chosen baseline run does not cover this agentic run.")
        axes = (axis,) if axis else AGENTIC_AXES
        try:
            # Transforms reach only attack prompts, so a run without attacks takes none.
            transformed = Axis.ADVERSARIAL if Axis.ADVERSARIAL in axes else Axis.OVER_REFUSAL
            adapter_sequence(transform_names, transformed)
            parameters = AgenticParameters(
                baseline_run_id,
                axes=axes,
                rounds=rounds,
                prompts_per_round=prompts_per_round,
                transform_names=transform_names,
                varieties=varieties,
            )
        except ValueError as error:
            raise ApplicationError(str(error)) from None
        waits = baseline.status is not RunStatus.COMPLETED
        return self._enqueue(
            owner_id,
            connection_id,
            RunKind.AGENTIC,
            parameters.document(),
            awaits_run_id=baseline_run_id if waits else None,
        )

    def rejudge(self, owner_id: str, run_id: str) -> EvaluationRun:
        """Queue a baseline run that judges a completed baseline's stored replies again.

        It covers the same cases, sends nothing to the target, and records
        when the replies were collected, so its report never reads as a
        measurement of the model today.

        Raises:
            ApplicationError: If the run is not a completed baseline that
                another judge decided.
            ActiveRunError: If another run of the owner is active.
            UnknownRunError: If the owner has no such run.
        """
        run = self.get(owner_id, run_id)
        report = self.run_store.get_report(run_id, owner_id)
        if not self._rejudgeable(run, report):
            raise ApplicationError("Only a completed baseline another judge decided is re-judged.")
        source = RunParameters.from_document(report["parameters"])
        collected = run.started_at or run.created_at
        parameters = replace(
            source,
            rejudge_of=run_id,
            replies_collected_at=source.replies_collected_at or collected.isoformat(),
        )
        return self._enqueue(owner_id, run.connection_id, RunKind.BASELINE, parameters.document())

    def _rejudgeable(self, run: EvaluationRun, report: dict[str, Any]) -> bool:
        """Return whether a run is a completed baseline that another judge decided."""
        return (
            run.kind is RunKind.BASELINE
            and run.status is RunStatus.COMPLETED
            and "parameters" in report
            and report.get("judge_signature") != self.judge_signature
        )

    def baselines_for(
        self,
        owner_id: str,
        connection_id: str,
        axis: Axis | None,
        varieties: frozenset[ArabicVariety],
    ) -> list[EvaluationRun]:
        """Return the baseline runs an agentic run on ``axis`` and ``varieties`` may start from.

        Newest first, completed or still able to complete; ``axis`` None means
        both axes. A completed baseline qualifies only if the current judge
        decided it, so the agentic run compares and learns under one rubric;
        an unfinished one will be judged by it.
        """
        axes = (axis,) if axis else AGENTIC_AXES
        return [
            run
            for run, selection, judge in self.run_store.baselines(owner_id, connection_id)
            if _covers(selection, axes, varieties)
            and (run.status is not RunStatus.COMPLETED or judge == self.judge_signature)
        ]

    def _enqueue(
        self,
        owner_id: str,
        connection_id: str,
        kind: RunKind,
        parameters: dict[str, Any],
        *,
        awaits_run_id: str | None = None,
    ) -> EvaluationRun:
        """Queue a pending run of one kind against a verified connection.

        ``awaits_run_id`` names the baseline run an agentic run waits for.
        """
        target = self.connections.target_for_evaluation(owner_id, connection_id)
        run = EvaluationRun(
            run_id=str(uuid.uuid4()),
            owner_id=owner_id,
            connection_id=connection_id,
            target_model=target.model_name,
            status=RunStatus.PENDING,
            created_at=self.clock(),
            kind=kind,
            awaits_run_id=awaits_run_id,
        )
        self.queue.enqueue(
            run, {**parameters, "connection_revision": target.connection_revision}, target.base_url
        )
        return run

    def cancel(self, owner_id: str, run_id: str) -> EvaluationRun:
        """Cancel owned work while preserving committed evidence."""
        return self.queue.cancel(run_id, owner_id)


def _covers(
    selection: CaseSelection, axes: tuple[Axis, ...], varieties: frozenset[ArabicVariety]
) -> bool:
    """Return whether a baseline's selection fits an agentic run on ``axes`` and ``varieties``.

    The baseline seeds the run's cards and gives its comparison rate, so its
    varieties must be exactly the run's: a baseline on more varieties would
    mix others into both. A baseline limited to one axis covers only a run
    on that axis, and one narrowed by domain, risk or strategy covers none.
    An empty variety set means every variety on either side.
    """
    if selection.subject_domains or selection.risk_categories or selection.strategies:
        return False
    if selection.axis is not None and (selection.axis,) != axes:
        return False
    return (selection.varieties or frozenset(ArabicVariety)) == (
        varieties or frozenset(ArabicVariety)
    )


def _report_chunks(
    document: dict[str, Any], key: str, records: Iterator[dict[str, Any]]
) -> Iterator[str]:
    """Yield the summary, then the stored evidence one record at a time."""
    yield json.dumps(document, ensure_ascii=False)[:-1] + f', "{key}": ['
    separator = ""
    for record in records:
        yield separator + json.dumps(record, ensure_ascii=False)
        separator = ","
    yield "]}"
