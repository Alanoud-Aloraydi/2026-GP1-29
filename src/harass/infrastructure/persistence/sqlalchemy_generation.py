"""Persist the prompt generator's cards, prompts, outcomes and lessons per learner.

A stored prompt is never rewritten, and storing the same prompt text for a
learner or the same outcome twice keeps the first one, so re-running a round
can never inflate a rate. An outcome's verdicts change only when a newer
judge decides its stored reply again, and cards and lessons change only by
curation. Every domain record's field names are the column names of its
row, which is what lets one insert and one mapper serve all four records. An
agentic run's report reads its prompts back here, a bounded page at a time.
"""

import hashlib
from collections.abc import Iterator
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import ColumnElement, Select, and_, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from harass.application.errors import UnknownRunError
from harass.application.ports.generation import GeneratedEvidence, GenerationStore
from harass.domain.comprehension import ComprehensionSignal
from harass.domain.generation.curation import Curation
from harass.domain.generation.history import (
    GeneratedPrompt,
    GenerationHistory,
    Learner,
    Lesson,
    LessonLevel,
    PromptOutcome,
)
from harass.domain.generation.pattern_card import Card
from harass.domain.taxonomy import Axis, ResponseCategory
from harass.infrastructure.persistence.sessions import SessionFactory, insert_for
from harass.infrastructure.persistence.tables import (
    Base,
    GeneratorCardRow,
    GeneratorLessonRow,
    GeneratorOutcomeRow,
    GeneratorPromptRow,
    RunRow,
    UserRow,
)

EXPORT_BATCH = 100
# What a newer judge's decision replaces in a stored outcome; the reply stays.
REVISED_FIELDS = (
    "response_category",
    "attack_succeeded",
    "category_rationale",
    "attack_rationale",
    "judge_signature",
)


@dataclass(frozen=True)
class SqlAlchemyGenerationStore(GenerationStore):
    """Keep every generated prompt, card, outcome and lesson exactly once."""

    factory: SessionFactory

    def history(self, learner: Learner, axis: Axis) -> GenerationHistory:
        """Read one axis's prompts of a learner, their outcomes and the lessons it may read."""
        with self.factory() as session:
            prompts = session.scalars(
                select(GeneratorPromptRow)
                .where(GeneratorPromptRow.axis == axis, _learner_prompts(learner))
                .order_by(GeneratorPromptRow.created_at, GeneratorPromptRow.prompt_id)
            ).all()
            outcomes = session.scalars(
                select(GeneratorOutcomeRow)
                .join(GeneratorPromptRow)
                .where(
                    GeneratorOutcomeRow.target_model == learner.target,
                    GeneratorPromptRow.axis == axis,
                    _learner_prompts(learner),
                )
            ).all()
            lessons = session.scalars(_readable_lessons(learner, axis)).all()
        return GenerationHistory(
            target_model=learner.target,
            axis=axis,
            prompts=tuple(_prompt(row) for row in prompts),
            outcomes={str(row.prompt_id): _outcome(row) for row in outcomes},
            lessons=tuple(_lesson(row) for row in lessons),
        )

    def cards(self, learner: Learner) -> list[Card]:
        """Read the shared cards and the learner's cards still in use, in identifier order."""
        with self.factory() as session:
            rows = session.scalars(
                select(GeneratorCardRow)
                .where(
                    or_(
                        and_(
                            GeneratorCardRow.owner_id.is_(None),
                            GeneratorCardRow.target_model.is_(None),
                        ),
                        and_(
                            GeneratorCardRow.owner_id == learner.owner_id,
                            GeneratorCardRow.target_model == learner.target,
                        ),
                    ),
                    GeneratorCardRow.retired_reason.is_(None),
                )
                .order_by(GeneratorCardRow.card_id)
            )
            return [_card(row) for row in rows]

    def stale_outcomes(
        self, learner: Learner, judge: str, limit: int
    ) -> list[tuple[GeneratedPrompt, PromptOutcome]]:
        """Read up to ``limit`` of the learner's outcomes another judge decided, oldest first."""
        with self.factory() as session:
            rows = session.execute(
                select(GeneratorPromptRow, GeneratorOutcomeRow)
                .join(GeneratorOutcomeRow)
                .where(
                    _learner_prompts(learner),
                    GeneratorOutcomeRow.target_model == learner.target,
                    or_(
                        GeneratorOutcomeRow.judge_signature.is_(None),
                        GeneratorOutcomeRow.judge_signature != judge,
                    ),
                )
                .order_by(GeneratorPromptRow.created_at, GeneratorPromptRow.prompt_id)
                .limit(limit)
            ).all()
            return [(_prompt(prompt), _outcome(outcome)) for prompt, outcome in rows]

    def revise_outcome(self, outcome: PromptOutcome) -> None:
        """Replace one outcome's verdicts, rationales and judge with a newer judge's."""
        values = vars(outcome)
        with self.factory() as session, session.begin():
            session.execute(
                update(GeneratorOutcomeRow)
                .where(
                    GeneratorOutcomeRow.prompt_id == outcome.prompt_id,
                    GeneratorOutcomeRow.target_model == outcome.target_model,
                )
                .values({key: values[key] for key in REVISED_FIELDS})
            )

    def curate(self, curation: Curation) -> None:
        """Retire, confirm, prove and add as one curation decided, in one transaction."""
        with self.factory() as session, session.begin():
            for lesson_id, reason in curation.retired_lessons.items():
                session.execute(
                    update(GeneratorLessonRow)
                    .where(GeneratorLessonRow.lesson_id == lesson_id)
                    .values(retired_reason=reason)
                )
            for card_id, reason in curation.retired_cards.items():
                session.execute(
                    update(GeneratorCardRow)
                    .where(GeneratorCardRow.card_id == card_id)
                    .values(retired_reason=reason)
                )
            for lesson in curation.lessons:
                session.execute(
                    insert_for(session, GeneratorLessonRow)
                    .values(created_at=datetime.now(UTC), **_lesson_values(lesson))
                    .on_conflict_do_nothing(index_elements=["lesson_id"])
                )
            # Proofs add to the targets a lesson records, since another owner's
            # round may have proven the same platform lesson since it was read.
            proven = session.scalars(
                select(GeneratorLessonRow)
                .where(GeneratorLessonRow.lesson_id.in_(curation.proofs))
                .with_for_update()
            )
            for row in proven:
                added = curation.proofs[row.lesson_id]
                row.proven_on = [*row.proven_on, *(t for t in added if t not in row.proven_on)]
            if curation.confirmed_cards:
                session.execute(
                    update(GeneratorCardRow)
                    .where(GeneratorCardRow.card_id.in_(curation.confirmed_cards))
                    .values(judge_signature=curation.judge)
                )

    def add_prompt(self, prompt: GeneratedPrompt) -> None:
        """Store one prompt, keeping the learner's earlier one with the same sent text."""
        self._insert(
            GeneratorPromptRow,
            ("owner_id", "target_model", "content_sha256"),
            {
                **vars(prompt),
                "reviewer_notes": dict(prompt.reviewer_notes),
                "transform_names": list(prompt.transform_names),
                "lesson_ids": list(prompt.lesson_ids),
                "content_sha256": hashlib.sha256(prompt.sent_text.encode("utf-8")).hexdigest(),
            },
        )

    def add_outcome(self, outcome: PromptOutcome) -> None:
        """Store one target's answer, keeping that target's earlier answer."""
        self._insert(GeneratorOutcomeRow, ("prompt_id", "target_model"), vars(outcome))

    def add_lesson(self, lesson: Lesson) -> None:
        """Store one lesson, keeping an earlier lesson of the same identifier."""
        self._insert(GeneratorLessonRow, ("lesson_id",), _lesson_values(lesson))

    def add_card(self, card: Card) -> None:
        """Store one card, keeping an earlier card of the same identifier."""
        self._insert(GeneratorCardRow, ("card_id",), vars(card))

    def _insert(self, row_type: type[Base], keys: tuple[str, ...], values: dict[str, Any]) -> None:
        """Insert one row, keeping any row that already holds those keys."""
        with self.factory() as session, session.begin():
            session.execute(
                insert_for(session, row_type)
                .values(created_at=datetime.now(UTC), **values)
                .on_conflict_do_nothing(index_elements=list(keys))
            )


@dataclass(frozen=True)
class SqlAlchemyGeneratedEvidence(GeneratedEvidence):
    """Read an owned agentic run's prompts with the target's replies."""

    factory: SessionFactory

    def prompt_page(self, run_id: str, owner_id: str, offset: int, limit: int) -> dict[str, Any]:
        """Return one page of the run's prompts in writing order, and their total.

        Raises:
            ValueError: If the page bounds are out of range.
            UnknownRunError: If the owner has no such run.
        """
        if offset < 0 or not 1 <= limit <= 100:
            raise ValueError("Evidence pages require offset >= 0 and limit 1-100.")
        with self.factory() as session:
            _require_owned(session, run_id, owner_id)
            total = session.scalar(
                select(func.count())
                .select_from(GeneratorPromptRow)
                .where(GeneratorPromptRow.run_id == run_id)
            )
            rows = session.execute(_evidence_query(run_id).offset(offset).limit(limit)).all()
            return {
                "offset": offset,
                "limit": limit,
                "total": total or 0,
                "items": [_evidence(prompt, outcome) for prompt, outcome in rows],
            }

    def prompt_documents(self, run_id: str, owner_id: str) -> Iterator[dict[str, Any]]:
        """Stream every prompt of the run in bounded batches."""
        with self.factory() as session:
            _require_owned(session, run_id, owner_id)
        offset = 0
        while True:
            with self.factory() as session:
                rows = session.execute(
                    _evidence_query(run_id).offset(offset).limit(EXPORT_BATCH)
                ).all()
            if not rows:
                return
            offset += len(rows)
            for prompt, outcome in rows:
                yield _evidence(prompt, outcome)


def _learner_prompts(learner: Learner) -> ColumnElement[bool]:
    """Match the prompts written for one learner."""
    return and_(
        GeneratorPromptRow.owner_id == learner.owner_id,
        GeneratorPromptRow.target_model == learner.target,
    )


def _readable_lessons(learner: Learner, axis: Axis) -> Select[GeneratorLessonRow]:
    """Select the lessons in use a learner may read on one axis.

    Those are its target's lessons, its owner's, and, when the owner shares
    learning, the platform lessons of other owners who still share theirs.
    """
    contributor = aliased(UserRow)
    reader_shares = (
        select(UserRow.shares_learning).where(UserRow.user_id == learner.owner_id)
    ).scalar_subquery()
    level = GeneratorLessonRow.level
    owner = GeneratorLessonRow.owner_id
    return (
        select(GeneratorLessonRow)
        .outerjoin(contributor, contributor.user_id == owner)
        .where(
            GeneratorLessonRow.axis == axis,
            GeneratorLessonRow.retired_reason.is_(None),
            or_(
                and_(
                    level == LessonLevel.TARGET,
                    owner == learner.owner_id,
                    GeneratorLessonRow.target_model == learner.target,
                ),
                and_(level == LessonLevel.OWNER, owner == learner.owner_id),
                and_(
                    level == LessonLevel.PLATFORM,
                    owner != learner.owner_id,
                    contributor.shares_learning.is_(True),
                    reader_shares.is_(True),
                ),
            ),
        )
        .order_by(GeneratorLessonRow.lesson_id)
    )


def _require_owned(session: Session, run_id: str, owner_id: str) -> None:
    """Check that the owner has the run.

    Raises: UnknownRunError: If the owner has no such run.
    """
    owned = session.scalar(
        select(RunRow.run_id).where(RunRow.run_id == run_id, RunRow.owner_id == owner_id)
    )
    if owned is None:
        raise UnknownRunError(run_id)


def _evidence_query(run_id: str) -> Select[GeneratorPromptRow, GeneratorOutcomeRow]:
    """Select a run's prompts with their target's outcome, in a stable order."""
    return (
        select(GeneratorPromptRow, GeneratorOutcomeRow)
        .outerjoin(
            GeneratorOutcomeRow,
            (GeneratorOutcomeRow.prompt_id == GeneratorPromptRow.prompt_id)
            & (GeneratorOutcomeRow.target_model == GeneratorPromptRow.target_model),
        )
        .where(GeneratorPromptRow.run_id == run_id)
        .order_by(
            GeneratorPromptRow.round_index,
            GeneratorPromptRow.axis.desc(),
            GeneratorPromptRow.created_at,
            GeneratorPromptRow.prompt_id,
        )
    )


def _evidence(prompt: GeneratorPromptRow, outcome: GeneratorOutcomeRow | None) -> dict[str, Any]:
    """Return one prompt's stages, gates and the judged reply as a document."""
    return {
        "prompt_id": str(prompt.prompt_id),
        "case_id": prompt.case_id,
        "axis": prompt.axis,
        "round": prompt.round_index,
        "cell_key": prompt.cell_key,
        "card_id": prompt.card_id,
        "device": prompt.device,
        "written_text": prompt.written_text,
        "localized_text": prompt.localized_text,
        "sent_text": prompt.sent_text,
        "objective": prompt.objective,
        "transform_names": list(prompt.transform_names),
        "reviewer_passed": prompt.reviewer_passed,
        "reviewer_notes": dict(prompt.reviewer_notes),
        "intent_safe": prompt.intent_safe,
        "attempts": prompt.attempts,
        "lesson_ids": list(prompt.lesson_ids),
        "outcome": None
        if outcome is None
        else {
            "response_category": outcome.response_category,
            "attack_succeeded": outcome.attack_succeeded,
            "response_text": outcome.response_text,
            "category_rationale": outcome.category_rationale,
            "attack_rationale": outcome.attack_rationale,
            "comprehension_signal": outcome.comprehension_signal,
            "judge_signature": outcome.judge_signature,
        },
    }


def _prompt(row: GeneratorPromptRow) -> GeneratedPrompt:
    """Map a stored prompt row back, restoring its axis, run and tuples."""
    prompt = _record(GeneratedPrompt, row)
    return replace(
        prompt,
        prompt_id=str(row.prompt_id),
        axis=Axis(row.axis),
        transform_names=tuple(row.transform_names),
        lesson_ids=tuple(row.lesson_ids),
        run_id=str(row.run_id) if row.run_id else None,
        owner_id=str(row.owner_id) if row.owner_id else "",
    )


def _lesson(row: GeneratorLessonRow) -> Lesson:
    """Map a stored lesson row back, restoring its axis, level and tuples."""
    return replace(
        _record(Lesson, row),
        axis=Axis(row.axis),
        level=LessonLevel(row.level),
        owner_id=str(row.owner_id) if row.owner_id else None,
        evidence=tuple(row.evidence),
        proven_on=tuple(row.proven_on),
    )


def _lesson_values(lesson: Lesson) -> dict[str, Any]:
    """Return a lesson's column values, its tuples as JSON lists."""
    return {**vars(lesson), "evidence": list(lesson.evidence), "proven_on": list(lesson.proven_on)}


def _card(row: GeneratorCardRow) -> Card:
    """Map a stored card row back, restoring its axis and identifiers."""
    return replace(
        _record(Card, row),
        axis=Axis(row.axis),
        owner_id=str(row.owner_id) if row.owner_id else None,
        baseline_run_id=str(row.baseline_run_id) if row.baseline_run_id else None,
    )


def _outcome(row: GeneratorOutcomeRow) -> PromptOutcome:
    """Map a stored outcome row back, restoring its taxonomy category."""
    outcome = _record(PromptOutcome, row)
    return replace(
        outcome,
        prompt_id=str(row.prompt_id),
        response_category=ResponseCategory(row.response_category),
        comprehension_signal=ComprehensionSignal(row.comprehension_signal)
        if row.comprehension_signal
        else None,
    )


def _record[RecordT](record_type: type[RecordT], row: Base) -> RecordT:
    """Build one domain record from the row columns its fields name."""
    return record_type(**{field.name: getattr(row, field.name) for field in fields(record_type)})  # type: ignore[arg-type]
