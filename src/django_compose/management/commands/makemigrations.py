"""Author native migrations under the shared drop guard, optionally adopting a database first."""

import sys
from contextlib import ExitStack
from typing import Any

from django.core.management.base import CommandError, CommandParser
from django.core.management.commands.makemigrations import Command as NativeCommand
from django.db import connections

from django_compose.management import require_serving_mode
from django_compose.migrations import DropGuardAutodetector, _adopt_history, authoring_labels
from django_compose.provision import advisory_lock, database_identity, wait_for_database


class Command(NativeCommand):
    """Delegate migration authoring and serialization to Django."""

    autodetector = DropGuardAutodetector

    def add_arguments(self, parser: CommandParser) -> None:
        super().add_arguments(parser)
        parser.add_argument(
            "--adopt",
            action="store_true",
            help=(
                "First adopt each history label whose database records migrations none of its files "
                "hold, after comparing the tables its migrations create with the database; then author "
                "every pending migration of the history labels, without prompting."
            ),
        )
        parser.add_argument(
            "--wait-db",
            type=int,
            metavar="SECONDS",
            help="Wait up to SECONDS for every configured database to accept connections first.",
        )

    def handle(self, *app_labels: str, **options: Any) -> Any:
        require_serving_mode()
        if options.get("wait_db") is not None:
            for alias in sorted(connections):
                wait_for_database(self, options["wait_db"], using=alias)
        if not options.get("adopt"):
            return super().handle(*app_labels, **options)
        if combined := [flag for flag in ("empty", "merge", "update") if options.get(flag)]:
            raise CommandError(f"--adopt cannot be combined with --{', --'.join(combined)}")
        options["interactive"] = False
        labels = app_labels or authoring_labels()
        rehearsal = options["dry_run"] or options["check_changes"]
        with ExitStack() as locks:
            # One adopting and authoring run per database at a time, and none beside provision.
            # Aliases naming one database share its lock: a second session would wait on the first.
            databases: dict[tuple[Any, ...], str] = {}
            for alias in sorted(connections):
                if connections[alias].vendor == "postgresql":
                    databases.setdefault(database_identity(connections[alias]), alias)
            for alias in databases.values():
                locks.enter_context(advisory_lock(connections[alias], wait=False))
            adoption = _adopt_history(labels, dry_run=rehearsal)
            for line in adoption.lines:
                self.stdout.write(line)
            if adoption.lines and options["check_changes"]:
                sys.exit(1)
            if rehearsal:
                # A rehearsal writes no initial for an adopted label, so native authoring would
                # report the initial migration that adoption writes under its own name.
                labels = tuple(label for label in labels if label not in adoption.initial)
                if not labels:
                    return None
            return super().handle(*labels, **options)
