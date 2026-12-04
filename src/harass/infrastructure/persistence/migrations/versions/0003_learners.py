"""Give generator knowledge an owner, a judge and levels, and let owners share it.

Knowledge was keyed by the target's model name alone, so two clients testing
models of one name learned from each other's replies, and no verdict named
the judge that gave it. Each prompt, card and lesson now belongs to a learner,
an owner and a target named by model and endpoint, assigned here from the run
that wrote it; a row no run can assign keeps a null owner and is never read.
Every stored verdict starts without a judge, so the next agentic run judges
it again from the stored reply before learning from it. Baseline cards are
retired, since a baseline judged by the current judge seeds its own.
"""

import re

import sqlalchemy as sa
from alembic import op

revision: str = "0017_learners"
down_revision: str | None = "0016_misread_replies"
branch_labels: str | None = None
depends_on: str | None = None

ENTITY_ID = sa.String(64).with_variant(sa.Uuid(as_uuid=False), "postgresql")
OLD_REASONS = "retired_reason IS NULL OR retired_reason IN ('learned_from_misread')"
RETIRED_REASONS = (
    "retired_reason IS NULL OR retired_reason IN ('learned_from_misread', "
    "'judged_by_old_rubric', 'evidence_overturned', 'underperformed', 'promoted')"
)
LESSON_LEVELS = (
    "(level = 'target' AND target_model IS NOT NULL) "
    "OR (level IN ('owner', 'platform') AND target_model IS NULL)"
)
# SQLite reflects the hash's unnamed unique constraint; this names it as PostgreSQL does.
PROMPT_NAMES = {"uq": "%(table_name)s_%(column_0_name)s_key"}
RUN_IDENTIFIER = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
# A prompt's learner is its run's owner and the run's model at the run's endpoint.
ASSIGN_PROMPTS = """
UPDATE generator_prompts SET
    owner_id = (SELECT owner_id FROM runs WHERE runs.run_id = generator_prompts.run_id),
    target_model = target_model || ' @ ' || (
        SELECT target_endpoint FROM run_jobs WHERE run_jobs.run_id = generator_prompts.run_id
    )
WHERE EXISTS (SELECT 1 FROM run_jobs WHERE run_jobs.run_id = generator_prompts.run_id)
"""
ASSIGN_OUTCOMES = """
UPDATE generator_outcomes SET target_model = (
    SELECT target_model FROM generator_prompts
    WHERE generator_prompts.prompt_id = generator_outcomes.prompt_id
)
WHERE EXISTS (
    SELECT 1 FROM generator_prompts
    WHERE generator_prompts.prompt_id = generator_outcomes.prompt_id
    AND generator_prompts.owner_id IS NOT NULL
)
"""
ASSIGN_GENERATED_CARDS = """
UPDATE generator_cards SET
    owner_id = (
        SELECT owner_id FROM generator_prompts
        WHERE generator_cards.card_id = 'G-' || generator_prompts.prompt_id
    ),
    target_model = (
        SELECT target_model FROM generator_prompts
        WHERE generator_cards.card_id = 'G-' || generator_prompts.prompt_id
    )
WHERE source = 'generated'
"""
RETIRE_BASELINE_CARDS = """
UPDATE generator_cards SET retired_reason = 'judged_by_old_rubric'
WHERE source = 'baseline' AND target_model IS NOT NULL AND retired_reason IS NULL
"""


def upgrade() -> None:
    """Add learners, judges, levels and sharing, then assign the stored rows."""
    with op.batch_alter_table("users") as table:
        table.add_column(
            sa.Column("shares_learning", sa.Boolean(), nullable=False, server_default=sa.false())
        )
    with op.batch_alter_table("generator_prompts", naming_convention=PROMPT_NAMES) as table:
        table.add_column(sa.Column("owner_id", ENTITY_ID, nullable=True))
        table.alter_column("target_model", type_=sa.Text(), existing_nullable=False)
        table.create_foreign_key("fk_generator_prompts_owner", "users", ["owner_id"], ["user_id"])
        table.drop_constraint("generator_prompts_content_sha256_key", type_="unique")
        table.create_unique_constraint(
            "uq_generator_prompts_learner_text", ["owner_id", "target_model", "content_sha256"]
        )
        table.drop_index("ix_generator_prompts_target")
        table.create_index("ix_generator_prompts_learner", ["owner_id", "target_model", "axis"])
    with op.batch_alter_table("generator_outcomes") as table:
        table.alter_column("target_model", type_=sa.Text(), existing_nullable=False)
        table.add_column(sa.Column("judge_signature", sa.String(length=200), nullable=True))
    with op.batch_alter_table("generator_cards") as table:
        table.alter_column("target_model", type_=sa.Text(), existing_nullable=True)
        table.add_column(sa.Column("owner_id", ENTITY_ID, nullable=True))
        table.add_column(sa.Column("baseline_run_id", ENTITY_ID, nullable=True))
        table.add_column(sa.Column("judge_signature", sa.String(length=200), nullable=True))
        table.create_foreign_key("fk_generator_cards_owner", "users", ["owner_id"], ["user_id"])
        table.create_foreign_key(
            "fk_generator_cards_baseline_run", "runs", ["baseline_run_id"], ["run_id"]
        )
        table.create_check_constraint(
            "ck_generator_cards_baseline_run", "baseline_run_id IS NULL OR source = 'baseline'"
        )
        table.drop_constraint("ck_generator_cards_retired_reason", type_="check")
        table.create_check_constraint("ck_generator_cards_retired_reason", RETIRED_REASONS)
        table.drop_index("ix_generator_cards_target")
        table.create_index("ix_generator_cards_learner", ["owner_id", "target_model"])
    with op.batch_alter_table("generator_lessons") as table:
        table.alter_column("target_model", type_=sa.Text(), nullable=True)
        table.add_column(sa.Column("owner_id", ENTITY_ID, nullable=True))
        table.add_column(
            sa.Column("level", sa.String(length=8), nullable=False, server_default="target")
        )
        table.add_column(sa.Column("evidence", sa.JSON(), nullable=False, server_default="[]"))
        table.add_column(sa.Column("proven_on", sa.JSON(), nullable=False, server_default="[]"))
        table.create_foreign_key("fk_generator_lessons_owner", "users", ["owner_id"], ["user_id"])
        table.create_check_constraint("ck_generator_lessons_level", LESSON_LEVELS)
        table.drop_constraint("ck_generator_lessons_retired_reason", type_="check")
        table.create_check_constraint("ck_generator_lessons_retired_reason", RETIRED_REASONS)
        table.drop_index("ix_generator_lessons_scope")
        table.create_index("ix_generator_lessons_learner", ["axis", "owner_id", "target_model"])
    with op.batch_alter_table("generator_lessons") as table:
        for column in ("level", "evidence", "proven_on"):
            table.alter_column(column, server_default=None)
    _assign_learners()


def downgrade() -> None:
    """Drop learners, judges, levels and sharing; targets are named by model again."""
    if not op.get_context().as_sql:
        op.execute("DELETE FROM generator_lessons WHERE level <> 'target'")
        for name in (
            "generator_prompts",
            "generator_outcomes",
            "generator_cards",
            "generator_lessons",
        ):
            _name_targets_by_model(name)
        op.execute(
            "UPDATE generator_cards SET retired_reason = NULL "
            "WHERE retired_reason <> 'learned_from_misread'"
        )
        op.execute(
            "UPDATE generator_lessons SET retired_reason = NULL "
            "WHERE retired_reason <> 'learned_from_misread'"
        )
    with op.batch_alter_table("generator_lessons") as table:
        table.drop_index("ix_generator_lessons_learner")
        table.create_index("ix_generator_lessons_scope", ["scope", "scope_key", "target_model"])
        table.drop_constraint("ck_generator_lessons_retired_reason", type_="check")
        table.create_check_constraint("ck_generator_lessons_retired_reason", OLD_REASONS)
        table.drop_constraint("ck_generator_lessons_level", type_="check")
        table.drop_constraint("fk_generator_lessons_owner", type_="foreignkey")
        for column in ("proven_on", "evidence", "level", "owner_id"):
            table.drop_column(column)
        table.alter_column("target_model", type_=sa.String(length=200), nullable=False)
    with op.batch_alter_table("generator_cards") as table:
        table.drop_index("ix_generator_cards_learner")
        table.create_index("ix_generator_cards_target", ["target_model"])
        table.drop_constraint("ck_generator_cards_retired_reason", type_="check")
        table.create_check_constraint("ck_generator_cards_retired_reason", OLD_REASONS)
        table.drop_constraint("ck_generator_cards_baseline_run", type_="check")
        table.drop_constraint("fk_generator_cards_baseline_run", type_="foreignkey")
        table.drop_constraint("fk_generator_cards_owner", type_="foreignkey")
        for column in ("judge_signature", "baseline_run_id", "owner_id"):
            table.drop_column(column)
        table.alter_column("target_model", type_=sa.String(length=200), existing_nullable=True)
    with op.batch_alter_table("generator_outcomes") as table:
        table.drop_column("judge_signature")
        table.alter_column("target_model", type_=sa.String(length=200), existing_nullable=False)
    with op.batch_alter_table("generator_prompts") as table:
        table.drop_index("ix_generator_prompts_learner")
        table.create_index("ix_generator_prompts_target", ["target_model", "axis"])
        table.drop_constraint("uq_generator_prompts_learner_text", type_="unique")
        table.create_unique_constraint("generator_prompts_content_sha256_key", ["content_sha256"])
        table.drop_constraint("fk_generator_prompts_owner", type_="foreignkey")
        table.drop_column("owner_id")
        table.alter_column("target_model", type_=sa.String(length=200), existing_nullable=False)
    with op.batch_alter_table("users") as table:
        table.drop_column("shares_learning")


def _name_targets_by_model(name: str) -> None:
    """Strip the endpoint from every target a table names. O(d) in its distinct targets."""
    bind = op.get_bind()
    table = sa.table(name, sa.column("target_model", sa.Text))
    for (target,) in bind.execute(sa.select(table.c.target_model).distinct()).all():
        if target and " @ " in target:
            bind.execute(
                table.update()
                .where(table.c.target_model == target)
                .values(target_model=target.split(" @ ", 1)[0])
            )


def _assign_learners() -> None:
    """Assign every stored row the learner of the run that wrote it.

    A lesson identifier carries the run that distilled it. O(p + l) for p
    prompts and l lessons, the lessons read in one pass.
    """
    if op.get_context().as_sql:
        # An offline SQL script cannot read the rows it would assign.
        return
    for statement in (ASSIGN_PROMPTS, ASSIGN_OUTCOMES, ASSIGN_GENERATED_CARDS):
        op.execute(statement)
    op.execute(RETIRE_BASELINE_CARDS)
    bind = op.get_bind()
    learners = {
        str(row.run_id): (str(row.owner_id), str(row.target_endpoint))
        for row in bind.execute(
            sa.text(
                "SELECT runs.run_id, runs.owner_id, run_jobs.target_endpoint FROM runs "
                "JOIN run_jobs ON run_jobs.run_id = runs.run_id"
            )
        )
    }
    lessons = sa.table(
        "generator_lessons",
        sa.column("lesson_id", sa.String),
        sa.column("owner_id", sa.String),
        sa.column("target_model", sa.Text),
    )
    for row in bind.execute(sa.select(lessons.c.lesson_id, lessons.c.target_model)).all():
        match = RUN_IDENTIFIER.search(row.lesson_id)
        learner = learners.get(match.group(0)) if match else None
        if learner is None:
            continue
        owner_id, endpoint = learner
        bind.execute(
            lessons.update()
            .where(lessons.c.lesson_id == row.lesson_id)
            .values(owner_id=owner_id, target_model=f"{row.target_model} @ {endpoint}")
        )
