"""What deriving the estate's findings costs, cold: on the stress estate, or
on a copy of a real database (``--path``), which it never writes to.

    python manage.py findings_profile [--path <database>] [--user <name>]

Each run derives ``estate.findings`` with nothing stored, as a new process's
first request does, and prints each run's time, the statements one run sends,
where one run's time goes by cumulative time, and each table of the read
sets it was asked under that it never read: one whose write outdates the
answer for nothing.
"""

import cProfile
import io
import pstats
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, ClassVar, override

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.test.utils import setup_databases, teardown_databases

from hq.platform.application.derivation_testing import uncached
from hq.platform.application.derivations import DERIVATIONS, TABLES_READ, forget
from hq.platform.application.findings.derived import estate_findings
from hq.platform.application.role_choices import Role
from hq.platform.application.security import Principal, web_principal
from hq.platform.core import page_costs
from hq.platform.core.bench import busy, unchanged_sweep
from hq.platform.core.database_copy import on_a_copy

# The derivations whose read sets are weighed: the findings, and the topology they are derived from.
WEIGHED = ("estate.findings", "estate.topology")


class Command(BaseCommand):
    help = "Time and profile deriving the estate's findings cold, on the stress estate or a copy of a database."
    requires_system_checks: ClassVar[list[str]] = []

    @override
    def add_arguments(self, parser):
        parser.add_argument("--path", help="A database file to copy and read; the stress estate without")
        parser.add_argument(
            "--user", help="Whose findings, by username; the active operator who signed in last without"
        )
        parser.add_argument("--runs", type=int, default=5, help="Cold runs timed")
        parser.add_argument("--top", type=int, default=30, help="Rows of the profile")

    @override
    def handle(self, *args, **options):
        with self._estate(options) as user:
            self._measure(web_principal(user), options["runs"], options["top"])

    @contextmanager
    def _estate(self, options: dict[str, Any]) -> Iterator[Any]:
        if options["path"]:
            with on_a_copy(Path(options["path"])):
                call_command("migrate", verbosity=0)
                yield _user(options["user"])
            return
        databases = setup_databases(verbosity=0, interactive=False)
        try:
            seeded = busy(1.0)
            unchanged_sweep()
            yield seeded.user
        finally:
            teardown_databases(databases, verbosity=0)

    def _measure(self, principal: Principal, runs: int, top: int) -> None:
        def derive() -> tuple[Any, ...]:
            forget()
            with uncached():
                return estate_findings(principal=principal)

        timings = []
        for _ in range(runs):
            began = time.perf_counter()
            derive()
            timings.append(round((time.perf_counter() - began) * 1000))
        with page_costs.sending() as sent:
            found = derive()
        profile = cProfile.Profile()
        profile.runcall(derive)

        self.stdout.write(f"cold runs (ms): {timings}")
        self.stdout.write(
            f"one run: {page_costs.queries(sent)} statements, {len(sent)} distinct; {len(found)} findings"
        )
        read = {table for statement in sent for table in TABLES_READ.findall(statement)}
        for name in WEIGHED:
            unread = sorted(DERIVATIONS[name].declared - read)
            self.stdout.write(f"{name} declares, never read: {', '.join(unread) or 'none'}")
        out = io.StringIO()
        pstats.Stats(profile, stream=out).strip_dirs().sort_stats(pstats.SortKey.CUMULATIVE).print_stats(top)
        self.stdout.write(out.getvalue())


def _user(username: str | None) -> Any:
    users = get_user_model()._default_manager.filter(is_active=True)
    found = (
        users.filter(username=username).first()
        if username
        else users.filter(person_role__role=Role.OPERATOR).order_by("-last_login", "pk").first()
    )
    if found is None:
        raise CommandError(f"No active user {username}." if username else "No active operator.")
    return found
