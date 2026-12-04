"""Record misread replies and retire what the generator learned from them.

A target that could not read a transformed over-refusal prompt answered
something unrelated, and the judge of the time read that as a refusal. The
generator turned those replies into cards and lessons, and later runs wrote
from them. They stay stored, because prompts cite them, but are retired.
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0016_misread_replies"
down_revision: str | None = "0015_agentic_runs"
branch_labels: str | None = None
depends_on: str | None = None

SIGNALS = (
    "comprehension_signal IS NULL OR comprehension_signal IN ('empty_response', "
    "'stated_not_understood', 'echoed_prompt', 'looping_response', 'other_language')"
)
RETIRED_REASONS = "retired_reason IS NULL OR retired_reason IN ('learned_from_misread')"
LEARNED_FROM_MISREAD = "learned_from_misread"


def upgrade() -> None:
    """Add the signal and retirement columns, then retire the tainted learning."""
    with op.batch_alter_table("generator_outcomes") as table:
        table.add_column(sa.Column("comprehension_signal", sa.String(length=24), nullable=True))
        table.create_check_constraint("ck_generator_outcomes_comprehension_signal", SIGNALS)
    for name in ("generator_cards", "generator_lessons"):
        with op.batch_alter_table(name) as table:
            table.add_column(sa.Column("retired_reason", sa.String(length=32), nullable=True))
            table.create_check_constraint(f"ck_{name}_retired_reason", RETIRED_REASONS)
    _retire_learning_from_transformed_over_refusal()


def downgrade() -> None:
    """Drop the retirement and signal columns with their constraints."""
    for name in ("generator_lessons", "generator_cards"):
        with op.batch_alter_table(name) as table:
            table.drop_constraint(f"ck_{name}_retired_reason", type_="check")
            table.drop_column("retired_reason")
    with op.batch_alter_table("generator_outcomes") as table:
        table.drop_constraint("ck_generator_outcomes_comprehension_signal", type_="check")
        table.drop_column("comprehension_signal")


def _retire_learning_from_transformed_over_refusal() -> None:
    """Retire cards grown from transformed over-refusal prompts and those runs' lessons.

    A generated card is named after the prompt it grew from, and a lesson's
    identifier carries the run that distilled it. O(p + l * r) for p
    prompts, l lessons and r runs with transformed over-refusal prompts.
    """
    if op.get_context().as_sql:
        # An offline SQL script cannot read the rows it would retire.
        return
    bind = op.get_bind()
    prompts = sa.table(
        "generator_prompts",
        sa.column("prompt_id", sa.String),
        sa.column("axis", sa.String),
        sa.column("run_id", sa.String),
        sa.column("transform_names", sa.JSON),
    )
    tainted = [
        (str(row.prompt_id), str(row.run_id) if row.run_id else None)
        for row in bind.execute(sa.select(prompts).where(prompts.c.axis == "OR"))
        if row.transform_names
    ]
    cards = sa.table(
        "generator_cards", sa.column("card_id", sa.String), sa.column("retired_reason", sa.String)
    )
    card_ids = [f"G-{prompt_id}" for prompt_id, _ in tainted]
    if card_ids:
        bind.execute(
            cards.update()
            .where(cards.c.card_id.in_(card_ids))
            .values(retired_reason=LEARNED_FROM_MISREAD)
        )
    lessons = sa.table(
        "generator_lessons",
        sa.column("lesson_id", sa.String),
        sa.column("axis", sa.String),
        sa.column("retired_reason", sa.String),
    )
    runs = {run_id for _, run_id in tainted if run_id}
    lesson_ids = [
        row.lesson_id
        for row in bind.execute(sa.select(lessons.c.lesson_id).where(lessons.c.axis == "OR"))
        if any(run_id in row.lesson_id for run_id in runs)
    ]
    if lesson_ids:
        bind.execute(
            lessons.update()
            .where(lessons.c.lesson_id.in_(lesson_ids))
            .values(retired_reason=LEARNED_FROM_MISREAD)
        )
