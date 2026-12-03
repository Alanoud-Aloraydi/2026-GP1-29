"""Administrator command-line tools, with their services and storage injected."""

import argparse
import getpass
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TextIO

from harass.application.accounts.administrators import ManageAdministrators
from harass.application.errors import ApplicationError

type PublishReports = Callable[[Path], list[str]]


def run_report_command(argv: Sequence[str], publish: PublishReports, output: TextIO) -> int:
    """Publish one report file and print the stored identifiers."""
    parser = argparse.ArgumentParser(
        prog="harass-reports", description="Publish judge benchmark reports for administrators."
    )
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("publish", help="store a report file").add_argument("report", type=Path)
    arguments = parser.parse_args(argv)
    try:
        identifiers = publish(arguments.report)
    except (OSError, ValueError, ApplicationError) as error:
        print(f"Report error: {error}", file=output)
        return 1
    for identifier in identifiers:
        print(f"Published judge report {identifier}.", file=output)
    return 0


def run_administrator_command(
    argv: Sequence[str],
    administrators: ManageAdministrators,
    output: TextIO,
    read_secret: Callable[[str], str] = getpass.getpass,
) -> int:
    """Grant or revoke administrator access, or reset a password.

    The new password is read from the terminal and never from the arguments,
    so it stays out of shell history and process listings.
    """
    parser = argparse.ArgumentParser(prog="harass-admin")
    commands = parser.add_subparsers(dest="action", required=True)
    for action in ("grant", "revoke", "reset-password"):
        commands.add_parser(action).add_argument("--email", required=True)
    arguments = parser.parse_args(argv)
    try:
        if arguments.action == "grant":
            user = administrators.grant(arguments.email)
            print(f"{user.email} is now an administrator.", file=output)
        elif arguments.action == "revoke":
            user = administrators.revoke(arguments.email)
            print(f"{user.email} is now a plain user.", file=output)
        else:
            password = read_secret("New password: ")
            if read_secret("Repeat the new password: ") != password:
                print("Administrator error: Passwords differ.", file=output)
                return 1
            user = administrators.reset_password(arguments.email, password)
            print(f"The password of {user.email} was reset and its sessions ended.", file=output)
    except ApplicationError as error:
        print(f"Administrator error: {error}", file=output)
        return 1
    return 0
