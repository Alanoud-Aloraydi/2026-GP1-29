"""Composition roots of the administrator command-line tools."""

import json
import os
import sys
from pathlib import Path
from typing import Any

from harass.application.accounts.administrators import ManageAdministrators
from harass.application.judge_reports import JudgeReports
from harass.bootstrap.accounts import blocked_passwords, password_security
from harass.bootstrap.database import database_sessions, load_environment
from harass.infrastructure.persistence.sqlalchemy_authentication import (
    SqlAlchemyAuthenticationStore,
)
from harass.infrastructure.persistence.sqlalchemy_judge_reports import SqlAlchemyJudgeReportStore
from harass.infrastructure.settings import BackendSettings, SettingsError
from harass.interfaces.cli.commands import run_administrator_command, run_report_command


def _documents(report_file: Path) -> list[dict[str, Any]]:
    """Read one report, or a list of reports, from a JSON file."""
    content = json.loads(report_file.read_text(encoding="utf-8-sig"))
    documents = content if isinstance(content, list) else [content]
    if not all(isinstance(document, dict) for document in documents):
        raise ValueError("Each report must be a JSON object.")
    return documents


def _publish(report_file: Path) -> list[str]:
    """Store every report in the file for the administrator page."""
    documents = _documents(report_file)
    database_url = BackendSettings.from_environment(os.environ).database_url
    with database_sessions(database_url) as factory:
        reports = JudgeReports(SqlAlchemyJudgeReportStore(factory))
        return [reports.publish(document) for document in documents]


def publish_reports() -> None:
    """Entry point of the ``harass-reports`` command."""
    load_environment()
    # A missing setting is a ValueError, which the command reports itself.
    sys.exit(run_report_command(sys.argv[1:], _publish, sys.stdout))


def manage_administrators() -> None:
    """Entry point of the ``harass-admin`` command."""
    load_environment()
    try:
        backend = BackendSettings.from_environment(os.environ)
    except SettingsError as error:
        print(f"Error: {error}", file=sys.stderr)
        sys.exit(1)
    with database_sessions(backend.database_url) as factory:
        administrators = ManageAdministrators(
            SqlAlchemyAuthenticationStore(factory), password_security(backend), blocked_passwords()
        )
        status = run_administrator_command(sys.argv[1:], administrators, sys.stdout)
    sys.exit(status)
