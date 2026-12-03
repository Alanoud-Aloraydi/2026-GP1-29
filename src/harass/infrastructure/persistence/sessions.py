"""Database sessions: their factory type, transactional job work and portable upserts."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import Insert as PostgreSQLInsert
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import Insert as SQLiteInsert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from harass.application.errors import ConflictError
from harass.application.ports.runs import LeaseLostError, RunJob, StorageUnavailableError
from harass.infrastructure.persistence.tables import Base, RunJobRow

type SessionFactory = Callable[[], Session]


def insert_for(session: Session, model: type[Base]) -> PostgreSQLInsert | SQLiteInsert:
    """Select supported dialect-specific conflict handling."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql_insert(model)
    if dialect == "sqlite":
        return sqlite_insert(model)
    raise ValueError(f"Atomic storage does not support dialect {dialect}.")


@contextmanager
def job_session(factory: SessionFactory) -> Iterator[Session]:
    """Roll back storage failures without exposing provider details."""
    try:
        with factory() as session, session.begin():
            yield session
    except IntegrityError as error:
        constraint = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
        if constraint == "uq_runs_active_owner" or "runs.owner_id" in str(error.orig):
            raise ConflictError(
                "Finish or cancel the current evaluation before starting another."
            ) from error
        raise
    except OperationalError as error:
        raise StorageUnavailableError("Run storage is temporarily unavailable.") from error


def owned_job(session: Session, job: RunJob, now: datetime | None = None) -> RunJobRow:
    """Lock a valid lease and reject expired or superseded workers."""
    row = session.scalar(
        select(RunJobRow)
        .where(
            RunJobRow.run_id == job.run.run_id,
            RunJobRow.worker_id == job.worker_id,
            RunJobRow.lease_until > (now or datetime.now(UTC)),
        )
        .with_for_update()
    )
    if row is None:
        raise LeaseLostError("Worker lease was lost.")
    return row
