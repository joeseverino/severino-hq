"""A finding rule's examples (``finding_examples``) as estates HQ holds: every
rule's by name, and one stored for a block to read. What walks them (the test
of every rule, the press census, ``dev:look``) reads the same estates here."""

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from functools import partial
from importlib import import_module
from typing import Any
from unittest import mock

from django.test import override_settings
from django.urls import get_resolver

from hq.platform.core.testing import connection, thrown_away

from .. import hq_self
from ..derivation_testing import frozen, uncached
from ..findings.rules import RULE_MODULES
from ..host_sections import HOST_DOMAINS
from ..inventory_testing import store
from .finding_examples import AT, Ago, Example, Examples, Stored
from .host_only import host_only

LOOPBACK = ("127.0.0.1", "::1")


def rule_modules() -> tuple[Any, ...]:
    """Every module that declares rules: the platform's, then each host section's its descriptor names."""

    declared = (descriptor.integration.findings for descriptor in HOST_DOMAINS)
    references = (findings.args[0] for findings in declared if isinstance(findings, partial))
    return (*RULE_MODULES, *(import_module(reference.partition(":")[0]) for reference in references))


def examples_of(module: Any) -> tuple[Examples, ...]:
    """A platform rule module's examples beside the rest under ``finding_examples``, a section's in its own tests."""

    if not module.__name__.startswith("hq.platform.application."):
        return import_module(f"{module.__package__}.tests.finding_examples").EXAMPLES
    path = module.__name__.removeprefix("hq.platform.application.")
    return import_module(f"hq.platform.application.tests.finding_examples.{path}").EXAMPLES


def _written(value: Any) -> Any:
    if isinstance(value, Ago):
        return value.written()
    if isinstance(value, dict):
        return {key: _written(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_written(item) for item in value]
    return value


def _store(readings) -> None:
    for kind, reading in readings.items():
        records, fields = (reading.records, reading.fields) if isinstance(reading, Stored) else (reading, {})
        store(kind, *(_written(record) for record in records), **fields)


def a_controller() -> None:
    """The controller every example's estate is read by, on its own machine."""

    connection("tailscale", "example-tailnet")


def firing() -> dict[str, tuple[Example, ...]]:
    """Each rule's examples that raise it, by its name, in the order it declares them."""

    return {examples.rule: examples.fires for module in rule_modules() for examples in examples_of(module)}


@contextmanager
def as_examples_are() -> Iterator[None]:
    """The block read as every example states it: at ``AT``, with public DNS
    changes on and no extension adding to its whole estate. Where HQ answers is ``standing``'s to say of
    each: one patch for them all, since ending one reads every module for a
    copy of it."""

    # The process reads its URLconf once, for whatever is installed then, so
    # it is read before this block's host alone would settle it.
    _ = get_resolver().url_patterns
    with (
        frozen(AT),
        host_only(),
        override_settings(SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True),
        mock.patch.object(hq_self, "host_addresses"),
    ):
        yield


@contextmanager
def standing(example: Example) -> Iterator[None]:
    """``example``'s estate stored for the block to read, nothing derived of
    it kept, and taken back after it, inside ``as_examples_are``."""

    hq_self.host_addresses.return_value = frozenset({*LOOPBACK, *example.hq_at})
    with thrown_away():
        a_controller()
        _store(example.readings)
        with (
            _entered(example.given() if example.given else None),
            override_settings(**example.settings),
            uncached(),
        ):
            yield


def _entered(held: object) -> AbstractContextManager[object]:
    """What ``given`` returned, where it is what the estate is read inside."""

    return held if isinstance(held, AbstractContextManager) else nullcontext()
