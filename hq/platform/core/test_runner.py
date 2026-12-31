"""HQ's test runner, the one entry every test passes through: what a run
selects, and what each test process sets up before its first test.

Its parts live beside it: the stall watch (``stalls``), what a run reports
(``run_report``) and the parallel workers' database files (``file_clones``).
"""

import contextlib
import gc
import multiprocessing
import os
import re
import shutil
import subprocess
import sys
import unittest
from contextvars import ContextVar
from pathlib import Path
from typing import override
lazy import inspect
lazy import pdb

from django.conf import settings
from django.db import connections
from django.db.models.signals import post_save
from django.test.runner import DiscoverRunner, ParallelTestSuite, _init_worker, filter_tests_by_tags
lazy from cryptography.hazmat.primitives.asymmetric import ec
lazy from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
lazy from django.apps import apps
lazy from django.contrib.auth import get_user_model
lazy from django.core.exceptions import ImproperlyConfigured
lazy from django.core.management.base import BaseCommand
lazy from django.db.backends.sqlite3.creation import DatabaseCreation
lazy from django.test import TransactionTestCase
lazy from django.test.utils import override_settings
lazy from django.views import generic
lazy from django.views.generic import View

from hq.config.imports import lazily
from hq.config.sandbox import shared_tempdir
from hq.platform.core.file_clones import clone_for_workers, use_the_file_clone
from hq.platform.core.isolation_testing import own_markers, patches_leave_no_copy
from hq.platform.core.run_report import (
    PROFILES,
    ClassTimedSuite,
    CompositionRemoteRunner,
    CompositionTextResult,
    cpu_ticks,
    report_class_times,
    report_costs,
    report_machine,
    report_profiles,
    write_failures,
)
from hq.platform.core.stalls import stall_watch
lazy from hq.platform.application import plugins, roles, switched_on
lazy from hq.platform.core import append_only, doorway, heavy
lazy from hq.platform.core.attribution import bound, command_operation, from_the_shell
lazy from hq.platform.core.seeds import every_section_on
lazy from hq.platform.core.tests import composed, shards


def performance_cores() -> int | None:
    """Performance cores on Apple silicon (``hw.perflevel0``); None elsewhere."""

    if sys.platform != "darwin":
        return None
    try:
        found = subprocess.run(
            ["/usr/sbin/sysctl", "-n", "hw.perflevel0.physicalcpu"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except OSError, subprocess.CalledProcessError:
        return None
    return int(found) if found.isdigit() else None


# One test worker per performance core: a worker on an efficiency core slows
# every test it takes, and extra workers push a small machine into swap. Set at
# import, before Django reads DJANGO_TEST_PROCESSES; a value already set, or an
# explicit --parallel, wins.
if (cores := performance_cores()) is not None:
    os.environ.setdefault("DJANGO_TEST_PROCESSES", str(cores))


# Every user a test makes operates HQ, as every account did before a sign-in
# resolved roles, so a test of something else need not give one. A test of how
# a person comes to hold a role, or holds none, makes its users inside
# ``no_default_role``.
_default_role = ContextVar("hq_test_default_role", default=True)


@contextlib.contextmanager
def no_default_role():
    """Users made in the block hold only the role HQ itself gives them."""

    with _default_role.set(False):
        yield


def _operator_by_default(instance, created, *, raw=False, **kwargs):
    if created and not raw and _default_role.get() and isinstance(instance, get_user_model()):
        roles.give_operator(instance)


def default_people_to_operator() -> None:
    """In this process, a user a test makes holds the operator role (``no_default_role``)."""

    post_save.connect(_operator_by_default, dispatch_uid="hq.tests.operator_by_default")


# The interface of what a test writes outside every door. Only tests import this
# module (lint:imports), so no product code can take a test's binding for a door's.
TEST_INTERFACE = "test"


def bind_test_arrangement() -> None:
    """In this process, what a test writes outside a door is the test's own.

    A fixture, a sign-in or a direct call to a service runs on the test's
    thread outside every door, so this one binding stands for all of them. A
    door still binds its own inside it, and a thread a door starts inherits
    none of it, so a door that does not bind is still refused there.
    """

    doorway.hold_thread(interface=TEST_INTERFACE, operation="test")


def flush_through_the_audit_guard() -> None:
    """In this process, a TransactionTestCase's flush empties the audit log
    with its guard lifted, and installs the guard again after it, then every
    section is on again, as each test finds them.

    The flush is a ``DELETE`` of every row, which the guard refuses everywhere
    else, a production flush included.
    """

    # Django offers no hook before a test's flush, so the flush itself is wrapped.
    flush = TransactionTestCase._fixture_teardown
    if getattr(flush, "through_the_audit_guard", False):
        return

    def _fixture_teardown(self):
        with contextlib.ExitStack() as lifted:
            for alias in self._databases_names(include_mirrors=False):
                lifted.enter_context(append_only.lifted(connections[alias]))
            flush(self)
        every_section_on()

    _fixture_teardown.through_the_audit_guard = True
    TransactionTestCase._fixture_teardown = _fixture_teardown


def commands_from_the_shell() -> None:
    """In this process, a management command a test starts runs as ``manage.py``
    runs it: inside the shell's door, as the local operator.

    So a command that binds someone else inside it is refused here, as it is in
    production. A command started inside a door that has bound its own (a job,
    another command) keeps that door's binding, as it does in production.
    """

    # Django offers no hook before a command runs; call_command and
    # run_from_argv both pass through BaseCommand.execute, so it is wrapped.
    execute = BaseCommand.execute
    if getattr(execute, "from_the_shell", False):
        return

    def _execute(self, *args, **options):
        here = bound()
        if here is None or here.interface != TEST_INTERFACE or here.actor:
            return execute(self, *args, **options)
        named = type(self).__module__.rpartition(".")[2]
        with from_the_shell(command_operation(["manage.py", named])):
            return execute(self, *args, **options)

    _execute.from_the_shell = True
    BaseCommand.execute = _execute


def overrides_of_declared_settings() -> None:
    """In this process, a test overrides only a setting HQ declares: one
    removed or misspelled would change nothing, and the test relying on it
    would pass for another reason."""

    # override_settings and TestCase.settings both enter through enable.
    enable = override_settings.enable
    if getattr(enable, "declared_only", False):
        return

    def _enable(self):
        undeclared = sorted(name for name in self.options if not hasattr(settings, name))
        if undeclared:
            raise AttributeError(f"No setting is declared to override: {', '.join(undeclared)}")
        enable(self)

    _enable.declared_only = True
    override_settings.enable = _enable


# Names Django's generic views read that it documents as a subclass's to set.
MEANT_TO_SET = frozenset({
    "context_object_name", "extra_context", "fields", "form_class", "http_method_names", "initial", "model",
    "prefix", "queryset", "success_url", "template_engine", "template_name", "template_name_field",
    "template_name_suffix",
    # Lists, object lookups and redirects.
    "allow_empty", "ordering", "page_kwarg", "paginate_by", "paginate_orphans", "paginator_class",
    "pk_url_kwarg", "query_pk_and_slug", "slug_field", "slug_url_kwarg",
    "pattern_name", "permanent", "preserve_request", "query_string", "url",
    # Date views.
    "allow_future", "date_field", "date_list_period", "day", "day_format", "make_object_list", "month",
    "month_format", "uses_datetime_field", "week", "week_format", "year", "year_format",
})  # fmt: skip
# State a view's own methods set on the instance.
INSTANCE_STATE = frozenset({"request", "args", "kwargs", "object", "object_list", "headers"})


def views_keep_djangos_names() -> None:
    """In this process, a view whose class or mixin defines a name Django's
    generic views read for themselves is refused as it is declared: it would
    silently replace Django's, as a ``content_type`` property on a form view
    became the response's ``Content-Type`` header."""

    if "__init_subclass__" in vars(View):
        return
    reserved = set(INSTANCE_STATE)
    for module in (generic.base, generic.dates, generic.detail, generic.edit, generic.list):
        for value in vars(module).values():
            if isinstance(value, type) and value.__module__ == module.__name__:
                reserved |= {
                    name
                    for name, member in vars(value).items()
                    if not name.startswith("__")
                    and not inspect.isfunction(member)
                    and not isinstance(member, classmethod | staticmethod)
                }
    reserved -= MEANT_TO_SET

    def __init_subclass__(cls, **kwargs):
        super(View, cls).__init_subclass__(**kwargs)
        for declared in cls.__mro__:
            if not declared.__module__.startswith("django.") and (taken := sorted(reserved & vars(declared).keys())):
                raise ImproperlyConfigured(
                    f"{declared.__qualname__} defines {', '.join(taken)}, which Django's views read: rename it to"
                    " what it means."
                )

    View.__init_subclass__ = classmethod(__init_subclass__)


# Outside the checkout. Hypothesis caches constants it finds in every module it
# can import, installed extensions included, and a cache in the tree is text
# the host must never carry. Outside the run's own temporary directory too, so
# a failure it found replays in the next run.
HYPOTHESIS_HOME = shared_tempdir() / "severino-hq-hypothesis"


def hypothesis_profiles() -> None:
    """In this process, every property runs under one profile: ``dev`` here,
    Hypothesis's own ``ci`` where it detects CI, ``HYPOTHESIS_PROFILE`` over both.

    ``ci`` keeps what Hypothesis's built-in one sets (derandomized, no database,
    the failing blob printed) and runs more of each. ``search`` is ``ci`` drawing
    new examples every run, for the weekly Fuzz workflow. ``dev`` stays light enough
    for ``fast`` and replays a failure it found from its database.
    """

    try:
        from hypothesis import settings as hypothesis
        from hypothesis.configuration import set_hypothesis_home_dir
        from hypothesis.database import DirectoryBasedExampleDatabase
    except ImportError:
        return
    set_hypothesis_home_dir(HYPOTHESIS_HOME)
    hypothesis.register_profile(
        "dev",
        max_examples=25,
        stateful_step_count=20,
        deadline=None,
        database=DirectoryBasedExampleDatabase(HYPOTHESIS_HOME / "examples"),
    )
    hypothesis.register_profile("ci", hypothesis.get_profile("ci"), max_examples=200, stateful_step_count=50)
    hypothesis.register_profile("search", hypothesis.get_profile("ci"), derandomize=False)
    ci = hypothesis.get_current_profile_name() == "ci"
    hypothesis.load_profile(os.environ.get("HYPOTHESIS_PROFILE") or ("ci" if ci else "dev"))


def breakpoint_on_the_terminal() -> None:
    """``breakpoint()`` in a test: pdb on the process's own stdout, since
    --buffer holds the test's ``sys.stdout``, where the prompt would wait
    unseen."""

    debugger = pdb.Pdb(stdout=sys.__stdout__)
    # Without pyrepl (no terminal), pdb reads through input(), which prompts on sys.stdout.
    debugger.use_rawinput = False
    debugger.set_trace(inspect.currentframe().f_back)


def prepare_this_process() -> None:
    """What every test process sets up before its first test: the run's
    parent, and each parallel worker as it starts."""

    own_markers()
    patches_leave_no_copy()
    switched_on.hold(switched_on.EVERY)
    default_people_to_operator()
    flush_through_the_audit_guard()
    commands_from_the_shell()
    overrides_of_declared_settings()
    views_keep_djangos_names()
    bind_test_arrangement()
    hypothesis_profiles()
    # What is loaded outlives every test, and a page drawn leaves thousands of
    # objects a collection finds in use, so neither is walked again and again.
    gc.freeze()
    gc.set_threshold(20_000)


def _init_worker_on_file_databases(counter, *args, **kwargs):
    """Django's worker startup, with SQLite kept on disk and imports lazy.

    Both take effect here rather than at import because a worker under
    ``spawn`` or ``forkserver`` starts from a fresh interpreter, which never
    ran ``manage.py``'s ``main()``. Lazy before ``django.setup()``, so a worker
    holds what its tests reach, as the process that started the run does.
    """

    lazily()
    DatabaseCreation.setup_worker_connection = use_the_file_clone
    stall_watch.workers = counter
    # Before the worker's system check, which would read the sections: in a run with no database every
    # worker opens the one file at once, and the one locked out leaks its connection.
    switched_on.hold(switched_on.EVERY)
    started = _init_worker(counter, *args, **kwargs)
    prepare_this_process()
    return started


class FileClonedParallelSuite(ParallelTestSuite):
    # A worker's traceback reaches the parent through tblib; without it the error
    # reads "cannot pickle 'traceback' object", so run --parallel=1 or install it.
    # A plain function, not a staticmethod: Django reads `self.init_worker
    # .__func__`, which only exists on a bound method.
    init_worker = _init_worker_on_file_databases
    runner_class = CompositionRemoteRunner


def plugin_test_modules() -> list[str]:
    """The module of each installed plugin's Django app, where its tests live."""

    configs = {config.name: config.name for config in apps.get_app_configs()}
    configs |= {f"{type(c).__module__}.{type(c).__qualname__}": c.name for c in apps.get_app_configs()}
    return [configs.get(entry, entry) for entry in plugins.installed_plugin_apps()]


def tests_in(suite: unittest.TestSuite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from tests_in(test)
        else:
            yield test


# The browser gates' package: a test whose class comes from it drives a browser.
BROWSER_TESTS = "tools.browser"


def drives_a_browser(test: unittest.TestCase) -> bool:
    return any(
        kind.__module__ == BROWSER_TESTS or kind.__module__.startswith(f"{BROWSER_TESTS}.")
        for kind in type(test).__mro__
    )


def browser_engine() -> str:
    """The engine a browser run draws in: HQ_BROWSER_ENGINE, WebKit unless it says otherwise."""

    engine = os.environ.get("HQ_BROWSER_ENGINE", "webkit")
    if engine not in {"chromium", "webkit"}:
        raise ValueError("HQ_BROWSER_ENGINE must be chromium or webkit.")
    return engine


def install_browser() -> None:
    """The engine this run draws in, installed by setup:browser at the release
    the locked Playwright pins: a run of browser tests by label is a task
    that names no browser to depend on, and costs nothing once it is installed."""

    command = ["mise", "run", "--quiet", "setup:browser", browser_engine()]
    subprocess.run(command, cwd=settings.BASE_DIR, check=True)  # noqa: S603 - the engine is one of three names


def in_this_share(test: unittest.TestCase) -> bool:
    """Whether a named test runs in this job's share of a split browser gate
    (``shards``): a sweep runs in every share, reading its own pages."""

    return not drives_a_browser(test) or shards.sweeps(test) or shards.runs_here(test.id())


def is_heavy(test: unittest.TestCase) -> bool:
    """Whether ``test`` carries the ``heavy`` tag; a sweep narrowed to one share of its pages is light."""

    method = getattr(test, test._testMethodName, None)
    if heavy.TAG not in {*getattr(test, "tags", ()), *getattr(method, "tags", ())}:
        return False
    return not (shards.sweeps(test) and shards.shard()[1] > 1)


def stop_a_heavy_run(suite: unittest.TestSuite) -> None:
    """Refuse a run whose loaded tests hold a heavy one (``heavy``), however each came to be loaded."""

    tests = [*tests_in(suite)]
    if found := sorted(test.id() for test in tests if is_heavy(test)):
        named = ", ".join(found[:3]) + (f" and {len(found) - 3} more" if len(found) > 3 else "")
        heavy.refuse(f"{len(found)} of these tests ({named}; --yes runs them here)")


def browser_failures() -> Path:
    """Where a browser run keeps the shots of what failed: in the checkout,
    since they outlive the run, in a folder of the task that ran it, so each
    leg of ``mise run browser`` keeps its own."""

    task = os.environ.get("MISE_TASK_NAME") or "test"
    return Path(settings.BASE_DIR, "var", "browser-failures", re.sub(r"[^\w.-]", "-", task))


def require_tests_from(suite: unittest.TestSuite, modules: list[str]) -> None:
    """Refuse a run in which an installed plugin contributed no test."""

    ids = [test.id() for test in tests_in(suite)]
    silent = [module for module in modules if not any(i.startswith(module + ".") for i in ids)]
    if silent:
        raise RuntimeError(f"{len(silent)} installed plugin(s) contributed no test to this run.")


# Tests that read the repository rather than run the product: the docs, the
# workflows, the Dockerfile, the source itself. They hold for a checkout, so
# they run once, on one (`mise run lint:source`), and never in an image,
# which ships none of what they read.
SOURCE = "source"

# The label of a whole-suite run's host tests: the checkout.
HOST_TESTS = "."


def excluded_tags(labels: list[str] | None, tags: set[str], exclude: set[str]) -> set[str]:
    """The tags a run leaves out: a whole-suite run leaves out the source
    tests unless it asks for them. A named label runs what it names."""

    if labels or SOURCE in tags:
        return exclude
    return exclude | {SOURCE}


class SeverinoTestRunner(DiscoverRunner):
    """Django's runner, with parallel workers on checkpointed database files."""

    parallel_test_suite = FileClonedParallelSuite
    test_suite = ClassTimedSuite

    def __init__(self, *args, installed_plugins=False, profile=False, yes=False, **kwargs):
        super().__init__(*args, **kwargs)
        if yes:
            os.environ[heavy.ASKED] = "1"
        self.installed_plugins = installed_plugins
        self.profile = profile

    @classmethod
    def add_arguments(cls, parser):
        super().add_arguments(parser)
        parser.add_argument(
            "--installed-plugins",
            action="store_true",
            help="Run every installed plugin's tests and none of the host's.",
        )
        # A run's output is its failures: Django's --buffer drops what a passing
        # test prints and prints a failing one's with it, and verbosity 0 its
        # progress (the dots, the test databases); -v 1 shows that again.
        parser.set_defaults(buffer=True, verbosity=0)
        parser.add_argument(
            "--no-buffer", dest="buffer", action="store_false", help="Print what passing tests print too."
        )
        parser.add_argument(
            "--profile",
            action="store_true",
            help="Profile each test class, written to var/profile/<class>.prof and summed up by its costliest frames.",
        )
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Run heavy tests here, even where HQ_HEAVY leaves them to GitHub.",
        )

    def setup_test_environment(self, **kwargs):
        # Environment first, so spawned workers load the same settings.
        # HQ's name is this machine's, whatever address the shell exports, since
        # what pages read follows from it.
        os.environ["SEVERINO_ADDRESS"] = "http://127.0.0.1"
        if self.profile:
            # This run's profiles alone, in the folder every worker it spawns
            # inherits, the last run's beside it to compare with.
            folder = Path(settings.BASE_DIR) / "var" / "profile"
            if folder.exists():
                shutil.rmtree(before := folder.with_name("profile.prev"), ignore_errors=True)
                folder.rename(before)
            folder.mkdir(parents=True)
            os.environ[PROFILES] = str(folder)
        settings.ALLOWED_HOSTS = ["127.0.0.1", "testserver"]
        settings.CSRF_TRUSTED_ORIGINS = []
        settings.SEVERINO_SITE_HOST = "127.0.0.1"
        # Every run signs in with one key, so a page that shows it draws the same in two runs.
        key = ec.derive_private_key(1, ec.SECP521R1())
        settings.OIDC_RP_CLIENT_KEY_PATH.write_bytes(
            key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        )
        super().setup_test_environment(**kwargs)
        sys.breakpointhook = breakpoint_on_the_terminal
        prepare_this_process()

    def load_tests_for_label(self, label, discover_kwargs):
        # Discovery loads a package's __init__ as well as its test files, so a
        # browser gate declared there is found; the browser gates run by name.
        # Left out here, as each label loads: Django then splits what is left
        # across the workers, and a suite rebuilt after that runs in one process.
        tests = super().load_tests_for_label(label, discover_kwargs)
        if self.named:
            here = filter(in_this_share, tests_in(tests))
            return self.test_suite([part for test in here for part in shards.parts(test, self.parallel)])
        found = [test for test in tests_in(tests) if not drives_a_browser(test)]
        if self.composed and label == HOST_TESTS:
            # Tagged as the run is first, so the line counts what would run.
            tagged = filter_tests_by_tags(self.test_suite(found), self.tags, self.exclude_tags)
            found = composed.beside_extensions(tests_in(tagged))
        return self.test_suite(found)

    def build_suite(self, test_labels=None, **kwargs):
        # A run with no labels is the whole suite: the host's and every
        # installed plugin's, so a composed run tests what it composes, less
        # the host tests no extension reaches (``composed``). Named labels
        # run what they name.
        self.named = bool(test_labels)
        self.exclude_tags = excluded_tags(test_labels, self.tags, self.exclude_tags)
        if test_labels:
            suite = super().build_suite(test_labels, **kwargs)
        else:
            modules = plugin_test_modules()
            self.composed = bool(modules)
            if self.installed_plugins and not modules:
                raise RuntimeError("--installed-plugins: no plugin is installed.")
            suite = super().build_suite([*modules] if self.installed_plugins else [HOST_TESTS, *modules], **kwargs)
            require_tests_from(suite, modules)
        stop_a_heavy_run(suite)
        if any(drives_a_browser(test) for test in tests_in(suite)):
            # Here, in the process that starts the run and before any worker
            # shoots: the last run's shots of this task give way to this one's.
            shutil.rmtree(browser_failures(), ignore_errors=True)
            install_browser()
            index, total = shards.shard()
            if total > 1:
                print(f"Browser share {index}/{total}: {sum(1 for _ in tests_in(suite))} tests", file=sys.stderr)
        if self.tags and next(tests_in(suite), None) is None:
            # A gate that selects by tag and finds nothing has checked nothing.
            untagged = f" Their tests run with `mise run test {' '.join(test_labels)}`." if test_labels else ""
            raise RuntimeError(f"No test carries the tag(s) {', '.join(sorted(self.tags))}.{untagged}")
        return suite

    def get_resultclass(self):
        # --debug-sql and --pdb name a result of Django's own, which keeps ours beside it.
        named = super().get_resultclass()
        return CompositionTextResult if named is None else type(named.__name__, (named, CompositionTextResult), {})

    @override
    def run_suite(self, suite, **kwargs):
        before = cpu_ticks()
        try:
            result = super().run_suite(suite, **kwargs)
        except multiprocessing.TimeoutError as stopped:
            # Django's parent stops on a negative worker count, which a worker
            # also sets when it exits on a stall (StallWatch.end).
            stopped.add_note("Or a worker exited on a test that did not stop when interrupted: see its stall report.")
            raise
        report_class_times(result, sys.stderr)
        report_machine(before, sys.stderr)
        report_costs(result, sys.stderr)
        report_profiles(sys.stderr)
        write_failures(result)
        return result

    def setup_databases(self, **kwargs):
        # Build the database first and clone it second, rather than letting one
        # call do both, because the checkpoint has to happen between the two.
        requested = self.parallel
        self.parallel = 0
        try:
            config = super().setup_databases(**kwargs)
            # A run whose tests ask for no database makes none.
            if config:
                every_section_on()
        finally:
            self.parallel = requested
        if requested > 1:
            clone_for_workers(config, requested, verbosity=self.verbosity, keepdb=self.keepdb)
        return config
