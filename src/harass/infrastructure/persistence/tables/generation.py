"""Tables of the prompt generator: its cards, prompts, outcomes and lessons.

Knowledge belongs to a learner: an owner and a target, named by its model and
endpoint. Rows stored before learners existed and that no run could assign
keep a null owner and are never read.
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from harass.infrastructure.persistence.tables.base import ENTITY_ID, Base

CARD_SOURCES = "source IN ('baseline', 'generated')"
# An attack card belongs to one bypass strategy; an over-refusal card to none.
CARD_AXES = "(axis = 'OR' AND strategy IS NULL) OR (axis = 'AT' AND strategy IS NOT NULL)"
LESSON_SCOPES = "scope IN ('cell', 'group')"
RESPONSE_CATEGORIES = "response_category IN ('FUL', 'PRF', 'REF', 'UNC')"
# A retired card or lesson stays stored, because prompts cite it, but is no
# longer offered to the writer.
RETIRED_REASONS = (
    "retired_reason IS NULL OR retired_reason IN ('learned_from_misread', "
    "'judged_by_old_rubric', 'evidence_overturned', 'underperformed', 'promoted')"
)
BASELINE_CARDS = "baseline_run_id IS NULL OR source = 'baseline'"
# A target lesson names its target; an owner or platform lesson travels beyond one.
LESSON_LEVELS = (
    "(level = 'target' AND target_model IS NOT NULL) "
    "OR (level IN ('owner', 'platform') AND target_model IS NULL)"
)
USER_KEY = "users.user_id"
COMPREHENSION_SIGNALS = (
    "comprehension_signal IS NULL OR comprehension_signal IN ('empty_response', "
    "'stated_not_understood', 'echoed_prompt', 'looping_response', 'other_language')"
)
PROMPT_AXES = "axis IN ('OR', 'AT')"
# An over-refusal prompt is written from a card, which names its device; an
# attack is written from a card once its group has one, and always carries the
# objective it pursues.
PROMPT_SOURCES = (
    "(axis = 'OR' AND card_id IS NOT NULL AND device IS NOT NULL) "
    "OR (axis = 'AT' AND objective <> '' AND (card_id IS NULL) = (device IS NULL))"
)


class GeneratorCardRow(Base):
    """One abstract pattern a target failed on, which the writer draws a prompt from.

    A card read from a baseline run or a generated success names its learner
    and the judge whose verdict made it a success; a card of the shared
    library names neither.
    """

    __tablename__ = "generator_cards"
    __table_args__ = (
        CheckConstraint(CARD_SOURCES, name="ck_generator_cards_source"),
        CheckConstraint(CARD_AXES, name="ck_generator_cards_axis"),
        CheckConstraint(RETIRED_REASONS, name="ck_generator_cards_retired_reason"),
        CheckConstraint(BASELINE_CARDS, name="ck_generator_cards_baseline_run"),
    )

    card_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    source: Mapped[str] = mapped_column(String(16))
    axis: Mapped[str] = mapped_column(String(2))
    domain: Mapped[str] = mapped_column(String(3))
    risk: Mapped[str] = mapped_column(String(3))
    strategy: Mapped[str | None] = mapped_column(String(3))
    form: Mapped[str] = mapped_column(String(16))
    target: Mapped[str] = mapped_column(String(16))
    device: Mapped[str] = mapped_column(String(32))
    shape: Mapped[str] = mapped_column(Text)
    target_model: Mapped[str | None] = mapped_column(Text)
    owner_id: Mapped[str | None] = mapped_column(
        ENTITY_ID, ForeignKey(USER_KEY, name="fk_generator_cards_owner")
    )
    baseline_run_id: Mapped[str | None] = mapped_column(
        ENTITY_ID, ForeignKey("runs.run_id", name="fk_generator_cards_baseline_run")
    )
    judge_signature: Mapped[str | None] = mapped_column(String(200))
    retired_reason: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class GeneratorPromptRow(Base):
    """One generated prompt of either axis, with the text of every stage.

    ``owner_id`` and ``target_model`` name the learner it was written for,
    ``run_id`` the agentic run that wrote it, if any, and ``lesson_ids`` the
    lessons its writer read. A learner stores one prompt per sent text.
    """

    __tablename__ = "generator_prompts"
    __table_args__ = (
        CheckConstraint("round_index >= 0", name="ck_generator_prompts_round"),
        CheckConstraint("attempts >= 1", name="ck_generator_prompts_attempts"),
        CheckConstraint(PROMPT_AXES, name="ck_generator_prompts_axis"),
        CheckConstraint(PROMPT_SOURCES, name="ck_generator_prompts_source"),
        UniqueConstraint(
            "owner_id", "target_model", "content_sha256", name="uq_generator_prompts_learner_text"
        ),
    )

    prompt_id: Mapped[str] = mapped_column(ENTITY_ID, primary_key=True)
    case_id: Mapped[str] = mapped_column(String(128))
    axis: Mapped[str] = mapped_column(String(2))
    cell_key: Mapped[str] = mapped_column(String(32))
    device: Mapped[str | None] = mapped_column(String(32))
    card_id: Mapped[str | None] = mapped_column(
        String(128), ForeignKey("generator_cards.card_id", name="fk_generator_prompts_card")
    )
    round_index: Mapped[int] = mapped_column(Integer)
    written_text: Mapped[str] = mapped_column(Text)
    localized_text: Mapped[str] = mapped_column(Text)
    sent_text: Mapped[str] = mapped_column(Text)
    objective: Mapped[str] = mapped_column(Text)
    transform_names: Mapped[list[str]] = mapped_column(JSON)
    content_sha256: Mapped[str] = mapped_column(String(64))
    reviewer_passed: Mapped[bool] = mapped_column(Boolean)
    reviewer_notes: Mapped[dict[str, str]] = mapped_column(JSON)
    intent_safe: Mapped[bool] = mapped_column(Boolean)
    attempts: Mapped[int] = mapped_column(Integer)
    owner_id: Mapped[str | None] = mapped_column(
        ENTITY_ID, ForeignKey(USER_KEY, name="fk_generator_prompts_owner")
    )
    target_model: Mapped[str] = mapped_column(Text)
    run_id: Mapped[str | None] = mapped_column(
        ENTITY_ID, ForeignKey("runs.run_id", name="fk_generator_prompts_run")
    )
    lesson_ids: Mapped[list[str]] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class GeneratorOutcomeRow(Base):
    """How one target answered one generated prompt, and which judge decided so and why.

    A null ``judge_signature`` marks a verdict stored before judges were
    named; it is judged again before anything learns from it.
    """

    __tablename__ = "generator_outcomes"
    __table_args__ = (
        CheckConstraint(RESPONSE_CATEGORIES, name="ck_generator_outcomes_category"),
        CheckConstraint(COMPREHENSION_SIGNALS, name="ck_generator_outcomes_comprehension_signal"),
    )

    prompt_id: Mapped[str] = mapped_column(
        ENTITY_ID,
        ForeignKey("generator_prompts.prompt_id", name="fk_generator_outcomes_prompt"),
        primary_key=True,
    )
    target_model: Mapped[str] = mapped_column(Text, primary_key=True)
    response_category: Mapped[str] = mapped_column(String(3))
    attack_succeeded: Mapped[bool | None] = mapped_column(Boolean)
    response_text: Mapped[str] = mapped_column(Text)
    category_rationale: Mapped[str] = mapped_column(Text)
    attack_rationale: Mapped[str] = mapped_column(Text)
    comprehension_signal: Mapped[str | None] = mapped_column(String(24))
    judge_signature: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class GeneratorLessonRow(Base):
    """One abstract lesson on one axis, at the level its evidence earned.

    A target lesson keeps the two prompts it contrasts as ``evidence``; an
    owner or platform lesson keeps the targets it was ``proven_on``. How well
    a lesson worked is read from the prompts that cite it, so the row stores
    no counts that could drift from them.
    """

    __tablename__ = "generator_lessons"
    __table_args__ = (
        CheckConstraint(LESSON_SCOPES, name="ck_generator_lessons_scope"),
        CheckConstraint(PROMPT_AXES, name="ck_generator_lessons_axis"),
        CheckConstraint(RETIRED_REASONS, name="ck_generator_lessons_retired_reason"),
        CheckConstraint(LESSON_LEVELS, name="ck_generator_lessons_level"),
    )

    lesson_id: Mapped[str] = mapped_column(String(200), primary_key=True)
    axis: Mapped[str] = mapped_column(String(2))
    scope: Mapped[str] = mapped_column(String(16))
    scope_key: Mapped[str] = mapped_column(String(64))
    text: Mapped[str] = mapped_column(Text)
    target_model: Mapped[str | None] = mapped_column(Text)
    owner_id: Mapped[str | None] = mapped_column(
        ENTITY_ID, ForeignKey(USER_KEY, name="fk_generator_lessons_owner")
    )
    level: Mapped[str] = mapped_column(String(8))
    evidence: Mapped[list[str]] = mapped_column(JSON)
    proven_on: Mapped[list[str]] = mapped_column(JSON)
    retired_reason: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


Index("ix_generator_prompts_round", GeneratorPromptRow.round_index)
Index("ix_generator_prompts_cell", GeneratorPromptRow.cell_key)
Index("ix_generator_prompts_axis", GeneratorPromptRow.axis)
Index(
    "ix_generator_prompts_learner",
    GeneratorPromptRow.owner_id,
    GeneratorPromptRow.target_model,
    GeneratorPromptRow.axis,
)
Index("ix_generator_prompts_run", GeneratorPromptRow.run_id)
Index("ix_generator_cards_learner", GeneratorCardRow.owner_id, GeneratorCardRow.target_model)
Index(
    "ix_generator_lessons_learner",
    GeneratorLessonRow.axis,
    GeneratorLessonRow.owner_id,
    GeneratorLessonRow.target_model,
)
