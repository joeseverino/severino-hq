"""What runs after every migrate stays as cheap as the schema change it follows."""

from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.db.models.signals import post_migrate
from django.db.models.sql import compiler
from django.test import TestCase


class PostMigrateTests(TestCase):
    """No post_migrate receiver does work that grows with a table's rows.

    A migrate runs before HQ serves, so a receiver's cost is charged to the
    release. Every receiver HQ and its extensions connect is called as migrate
    calls it, with every app as its sender and a plan that applies every
    migration, and none may evaluate a query with no bound on its rows: a
    queryset iterated, listed or ``iterator()``-ed, or a bulk read through
    ``values()``. A receiver may still read a bounded answer
    (``get()``, ``first()``, ``exists()``, a ``count()``), and run schema and
    upkeep statements (a trigger, ``createcachetable``, ``PRAGMA optimize``).
    Work over the rows is a job the controller runs once HQ serves. Django's
    own receivers, which seed their small tables, are not HQ's to change.
    """

    def test_no_receiver_reads_a_table_without_a_bound(self):
        unbounded = []
        execute = compiler.SQLCompiler.execute_sql

        def watched(self, result_type=compiler.MULTI, *args, **kwargs):
            if type(self) is compiler.SQLCompiler and result_type == compiler.MULTI and self.query.high_mark is None:
                unbounded.append(self.query.model._meta.label if self.query.model else str(self.query))
            return execute(self, result_type, *args, **kwargs)

        executor = MigrationExecutor(connection)
        plan = executor.migration_plan(executor.loader.graph.leaf_nodes(), clean_start=True)
        called = set()
        with patch.object(compiler.SQLCompiler, "execute_sql", watched):
            for config in apps.get_app_configs():
                for receiver in post_migrate._live_receivers(config)[0]:
                    if receiver.__module__.startswith("django."):
                        continue
                    called.add(f"{receiver.__module__}.{receiver.__qualname__}")
                    receiver(
                        sender=config,
                        app_config=config,
                        verbosity=0,
                        interactive=False,
                        using=connection.alias,
                        apps=apps,
                        plan=plan,
                    )
                    with self.subTest(receiver=receiver.__qualname__, sender=config.label):
                        self.assertEqual(unbounded, [])
                    unbounded.clear()
        self.assertTrue(called)
