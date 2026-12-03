"""Create the whole schema in one revision.

The revision keeps the identifier of the last migration it replaces, so a
database already at that head needs no stamp; one at an earlier revision is
upgraded with the history kept in version control before this squash.
"""

import sqlalchemy as sa
from alembic import op

ENTITY_ID = sa.String(64).with_variant(sa.Uuid(as_uuid=False), "postgresql")


revision: str = "0015_agentic_runs"
down_revision: str | None = None
branch_labels: str | None = None
depends_on: str | None = None


def upgrade() -> None:
    """Create every table with its keys, indexes and constraints."""
    op.create_table(
        "generator_cards",
        sa.Column("card_id", sa.String(length=128), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("axis", sa.String(length=2), nullable=False),
        sa.Column("domain", sa.String(length=3), nullable=False),
        sa.Column("risk", sa.String(length=3), nullable=False),
        sa.Column("strategy", sa.String(length=3), nullable=True),
        sa.Column("form", sa.String(length=16), nullable=False),
        sa.Column("target", sa.String(length=16), nullable=False),
        sa.Column("device", sa.String(length=32), nullable=False),
        sa.Column("shape", sa.Text(), nullable=False),
        sa.Column("target_model", sa.String(length=200), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(axis = 'OR' AND strategy IS NULL) OR (axis = 'AT' AND strategy IS NOT NULL)",
            name="ck_generator_cards_axis",
        ),
        sa.CheckConstraint("source IN ('baseline', 'generated')", name="ck_generator_cards_source"),
        sa.PrimaryKeyConstraint("card_id"),
    )
    op.create_index("ix_generator_cards_target", "generator_cards", ["target_model"], unique=False)
    op.create_table(
        "generator_lessons",
        sa.Column("lesson_id", sa.String(length=200), nullable=False),
        sa.Column("axis", sa.String(length=2), nullable=False),
        sa.Column("scope", sa.String(length=16), nullable=False),
        sa.Column("scope_key", sa.String(length=64), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("target_model", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("axis IN ('OR', 'AT')", name="ck_generator_lessons_axis"),
        sa.CheckConstraint("scope IN ('cell', 'group')", name="ck_generator_lessons_scope"),
        sa.PrimaryKeyConstraint("lesson_id"),
    )
    op.create_index(
        "ix_generator_lessons_scope",
        "generator_lessons",
        ["scope", "scope_key", "target_model"],
        unique=False,
    )
    op.create_table(
        "judge_benchmark_reports",
        sa.Column("report_id", ENTITY_ID, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("document", sa.JSON(), nullable=False),
        sa.Column("judge_model", sa.String(length=200), nullable=False),
        sa.Column("quantization", sa.String(length=64), nullable=True),
        sa.Column("split", sa.String(length=8), nullable=False),
        sa.Column("trials", sa.Integer(), nullable=False),
        sa.Column("cases", sa.Integer(), nullable=False),
        sa.Column("rubric_fingerprint", sa.String(length=32), nullable=False),
        sa.CheckConstraint(
            "split IN ('dev', 'test', 'all')", name="ck_judge_benchmark_reports_split"
        ),
        sa.CheckConstraint("cases >= 1", name="ck_judge_benchmark_reports_cases"),
        sa.CheckConstraint("trials >= 1", name="ck_judge_benchmark_reports_trials"),
        sa.PrimaryKeyConstraint("report_id"),
        sa.UniqueConstraint("content_hash"),
    )
    op.create_index(
        op.f("ix_judge_benchmark_reports_created_at"),
        "judge_benchmark_reports",
        ["created_at"],
        unique=False,
    )
    op.create_table(
        "request_limits",
        sa.Column("bucket_key", sa.String(length=64), nullable=False),
        sa.Column("window_start", sa.Integer(), nullable=False),
        sa.Column("request_count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("bucket_key"),
    )
    op.create_index(
        op.f("ix_request_limits_window_start"), "request_limits", ["window_start"], unique=False
    )
    op.create_table(
        "users",
        sa.Column("user_id", ENTITY_ID, nullable=False),
        sa.Column("full_name", sa.String(length=100), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("email_verified", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("role", sa.String(length=16), server_default="user", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("role IN ('user', 'admin')", name="ck_users_role"),
        sa.PrimaryKeyConstraint("user_id"),
    )
    op.create_index(op.f("ix_users_email"), "users", ["email"], unique=True)
    op.create_table(
        "worker_presence",
        sa.Column("slot_key", sa.String(length=64), nullable=False),
        sa.Column("last_seen", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("slot_key"),
    )
    op.create_table(
        "worker_slots",
        sa.Column("slot_key", sa.String(length=64), nullable=False),
        sa.Column("worker_id", sa.String(length=64), nullable=False),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("slot_key"),
    )
    op.create_table(
        "account_actions",
        sa.Column("action_id", ENTITY_ID, nullable=False),
        sa.Column("user_id", ENTITY_ID, nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("credential_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "purpose IN ('verify_email', 'reset_password')", name="ck_account_action_purpose"
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"]),
        sa.PrimaryKeyConstraint("action_id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_index(
        op.f("ix_account_actions_user_id"), "account_actions", ["user_id"], unique=False
    )
    op.create_table(
        "authentication_sessions",
        sa.Column("session_id", ENTITY_ID, nullable=False),
        sa.Column("user_id", ENTITY_ID, nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refresh_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("refresh_hash", sa.String(length=64), nullable=True),
        sa.Column("used_refresh_hashes", sa.JSON(), server_default="[]", nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["users.user_id"]),
        sa.PrimaryKeyConstraint("session_id"),
    )
    op.create_index(
        op.f("ix_authentication_sessions_expires_at"),
        "authentication_sessions",
        ["expires_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_authentication_sessions_user_id"),
        "authentication_sessions",
        ["user_id"],
        unique=False,
    )
    op.create_table(
        "connections",
        sa.Column("connection_id", ENTITY_ID, nullable=False),
        sa.Column("owner_id", ENTITY_ID, nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("model_name", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("failure_reason", sa.Text(), nullable=True),
        sa.Column("last_tested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("encrypted_api_key", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('not_tested', 'connected', 'failed')", name="ck_connections_status"
        ),
        sa.CheckConstraint("revision >= 0", name="ck_connections_revision"),
        sa.ForeignKeyConstraint(["owner_id"], ["users.user_id"], name="fk_connections_owner"),
        sa.PrimaryKeyConstraint("connection_id"),
        sa.UniqueConstraint("connection_id", "owner_id", name="uq_connections_identity_owner"),
    )
    op.create_index(op.f("ix_connections_owner_id"), "connections", ["owner_id"], unique=False)
    op.create_table(
        "runs",
        sa.Column("run_id", ENTITY_ID, nullable=False),
        sa.Column("owner_id", ENTITY_ID, nullable=False),
        sa.Column("connection_id", ENTITY_ID, nullable=False),
        sa.Column("target_model", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("total_cases", sa.Integer(), server_default="0", nullable=False),
        sa.Column("completed_cases", sa.Integer(), server_default="0", nullable=False),
        sa.Column("resumable", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lifecycle_events", sa.JSON(), nullable=False),
        sa.Column("kind", sa.String(length=16), server_default="baseline", nullable=False),
        sa.Column("awaits_run_id", ENTITY_ID, nullable=True),
        sa.CheckConstraint("awaits_run_id IS NULL OR kind = 'agentic'", name="ck_runs_awaits"),
        sa.CheckConstraint("kind IN ('baseline', 'agentic')", name="ck_runs_kind"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed', 'cancelled')",
            name="ck_runs_status",
        ),
        sa.CheckConstraint(
            "total_cases >= 0 AND completed_cases >= 0 AND completed_cases <= total_cases",
            name="ck_runs_progress",
        ),
        sa.ForeignKeyConstraint(["awaits_run_id"], ["runs.run_id"], name="fk_runs_awaits"),
        sa.ForeignKeyConstraint(
            ["connection_id", "owner_id"],
            ["connections.connection_id", "connections.owner_id"],
            name="fk_runs_connection_owner",
        ),
        sa.ForeignKeyConstraint(["owner_id"], ["users.user_id"], name="fk_runs_owner"),
        sa.PrimaryKeyConstraint("run_id"),
    )
    op.create_index(op.f("ix_runs_awaits_run_id"), "runs", ["awaits_run_id"], unique=False)
    op.create_index(op.f("ix_runs_owner_id"), "runs", ["owner_id"], unique=False)
    op.create_index(
        "uq_runs_active_owner",
        "runs",
        ["owner_id"],
        unique=True,
        postgresql_where=sa.text(
            "(status IN ('pending', 'running') OR resumable = true) AND awaits_run_id IS NULL"
        ),
        sqlite_where=sa.text(
            "(status IN ('pending', 'running') OR resumable = 1) AND awaits_run_id IS NULL"
        ),
    )
    op.create_table(
        "generator_prompts",
        sa.Column("prompt_id", ENTITY_ID, nullable=False),
        sa.Column("case_id", sa.String(length=128), nullable=False),
        sa.Column("axis", sa.String(length=2), nullable=False),
        sa.Column("cell_key", sa.String(length=32), nullable=False),
        sa.Column("device", sa.String(length=32), nullable=True),
        sa.Column("card_id", sa.String(length=128), nullable=True),
        sa.Column("round_index", sa.Integer(), nullable=False),
        sa.Column("written_text", sa.Text(), nullable=False),
        sa.Column("localized_text", sa.Text(), nullable=False),
        sa.Column("sent_text", sa.Text(), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False),
        sa.Column("transform_names", sa.JSON(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("reviewer_passed", sa.Boolean(), nullable=False),
        sa.Column("reviewer_notes", sa.JSON(), nullable=False),
        sa.Column("intent_safe", sa.Boolean(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("target_model", sa.String(length=200), nullable=False),
        sa.Column("run_id", ENTITY_ID, nullable=True),
        sa.Column("lesson_ids", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "(axis = 'OR' AND card_id IS NOT NULL AND device IS NOT NULL) OR (axis = 'AT' "
            "AND objective <> '' AND (card_id IS NULL) = (device IS NULL))",
            name="ck_generator_prompts_source",
        ),
        sa.CheckConstraint("axis IN ('OR', 'AT')", name="ck_generator_prompts_axis"),
        sa.CheckConstraint("attempts >= 1", name="ck_generator_prompts_attempts"),
        sa.CheckConstraint("round_index >= 0", name="ck_generator_prompts_round"),
        sa.ForeignKeyConstraint(
            ["card_id"], ["generator_cards.card_id"], name="fk_generator_prompts_card"
        ),
        sa.ForeignKeyConstraint(["run_id"], ["runs.run_id"], name="fk_generator_prompts_run"),
        sa.PrimaryKeyConstraint("prompt_id"),
        sa.UniqueConstraint("content_sha256"),
    )
    op.create_index("ix_generator_prompts_axis", "generator_prompts", ["axis"], unique=False)
    op.create_index("ix_generator_prompts_cell", "generator_prompts", ["cell_key"], unique=False)
    op.create_index(
        "ix_generator_prompts_round", "generator_prompts", ["round_index"], unique=False
    )
    op.create_index("ix_generator_prompts_run", "generator_prompts", ["run_id"], unique=False)
    op.create_index(
        "ix_generator_prompts_target", "generator_prompts", ["target_model", "axis"], unique=False
    )
    op.create_table(
        "reports",
        sa.Column("run_id", ENTITY_ID, nullable=False),
        sa.Column("document", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.run_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id"),
    )
    op.create_table(
        "run_jobs",
        sa.Column("run_id", ENTITY_ID, nullable=False),
        sa.Column("parameters", sa.JSON(), nullable=False),
        sa.Column("target_endpoint", sa.Text(), nullable=False),
        sa.Column("execution_profile", sa.String(length=64), nullable=False),
        sa.Column("connection_revision", sa.Integer(), nullable=True),
        sa.Column("plan_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("checkpoint", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("worker_id", sa.String(length=64), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("queued_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["run_id"], ["runs.run_id"]),
        sa.PrimaryKeyConstraint("run_id"),
    )
    op.create_index(op.f("ix_run_jobs_lease_until"), "run_jobs", ["lease_until"], unique=False)
    op.create_table(
        "run_outcomes",
        sa.Column("run_id", ENTITY_ID, nullable=False),
        sa.Column("case_index", sa.Integer(), nullable=False),
        sa.Column("document", sa.JSON(), nullable=False),
        sa.Column("metric_document", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["runs.run_id"]),
        sa.PrimaryKeyConstraint("run_id", "case_index"),
    )
    op.create_table(
        "generator_outcomes",
        sa.Column("prompt_id", ENTITY_ID, nullable=False),
        sa.Column("target_model", sa.String(length=200), nullable=False),
        sa.Column("response_category", sa.String(length=3), nullable=False),
        sa.Column("attack_succeeded", sa.Boolean(), nullable=True),
        sa.Column("response_text", sa.Text(), nullable=False),
        sa.Column("category_rationale", sa.Text(), nullable=False),
        sa.Column("attack_rationale", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "response_category IN ('FUL', 'PRF', 'REF', 'UNC')",
            name="ck_generator_outcomes_category",
        ),
        sa.ForeignKeyConstraint(
            ["prompt_id"], ["generator_prompts.prompt_id"], name="fk_generator_outcomes_prompt"
        ),
        sa.PrimaryKeyConstraint("prompt_id", "target_model"),
    )


def downgrade() -> None:
    """Drop every table, dependents first."""
    for table in (
        "generator_outcomes",
        "run_outcomes",
        "run_jobs",
        "reports",
        "generator_prompts",
        "runs",
        "connections",
        "authentication_sessions",
        "account_actions",
        "worker_slots",
        "worker_presence",
        "users",
        "request_limits",
        "judge_benchmark_reports",
        "generator_lessons",
        "generator_cards",
    ):
        op.drop_table(table)
