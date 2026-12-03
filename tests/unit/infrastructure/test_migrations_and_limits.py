"""Tests for migrations and limits."""

from concurrent.futures import ThreadPoolExecutor
from io import StringIO
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker

from harass.infrastructure.persistence.schema import migration_config, require_current_schema
from harass.infrastructure.persistence.sqlalchemy_request_limiter import SqlAlchemyRequestLimiter
from harass.infrastructure.persistence.tables import Base


def test_migrations_match_models_and_reverse(database_engine: Engine) -> None:
    """Verify the schema matches the models, reverses fully and upgrades again."""
    config = migration_config()
    with pytest.raises(RuntimeError, match="alembic upgrade head"):
        require_current_schema(database_engine)
    with database_engine.begin() as connection:
        config.attributes["connection"] = connection
        command.upgrade(config, "head")
        assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
        command.downgrade(config, "base")
        assert inspect(connection).get_table_names() == ["alembic_version"]
        command.upgrade(config, "head")
    require_current_schema(database_engine)


def test_shared_limiter_counts_across_instances_and_resets(tmp_path: Path) -> None:
    """Verify shared limiter counts across instances and resets."""
    engine = create_engine(f"sqlite:///{tmp_path / 'limits.sqlite'}")
    Base.metadata.create_all(engine)
    now = [120.0]
    first = SqlAlchemyRequestLimiter(sessionmaker(engine), "test-secret", lambda: now[0])
    second = SqlAlchemyRequestLimiter(sessionmaker(engine), "test-secret", lambda: now[0])
    assert first.consume("auth:client", 2) == 0
    assert second.consume("auth:client", 2) == 0
    assert first.consume("auth:client", 2) == 60
    assert second.consume("verify:client", 2) == 0
    now[0] = 181
    assert second.consume("auth:client", 2) == 0
    engine.dispose()


def test_shared_limiter_admits_only_the_budget_under_concurrent_requests(tmp_path: Path) -> None:
    """Verify shared limiter admits only budget under concurrent requests."""
    engine = create_engine(f"sqlite:///{tmp_path / 'concurrent.sqlite'}")
    Base.metadata.create_all(engine)
    limiter = SqlAlchemyRequestLimiter(sessionmaker(engine), "test-secret", lambda: 120)
    with ThreadPoolExecutor(max_workers=4) as pool:
        waits = list(pool.map(lambda _: limiter.consume("runs:user", 3), range(12)))
    assert waits.count(0) == 3
    assert waits.count(60) == 9
    engine.dispose()


def test_postgresql_migrations_render_without_credentials_or_a_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify postgresql migrations render without credentials or server."""
    monkeypatch.setenv("HARASS_DATABASE_URL", "postgresql+psycopg://localhost/harass")
    config = migration_config()
    buffer = StringIO()
    config.output_buffer = buffer
    command.upgrade(config, "head", sql=True)
    sql = buffer.getvalue()
    assert "CREATE TABLE generator_prompts" in sql
    assert "PRIMARY KEY (run_id, case_index)" in sql
