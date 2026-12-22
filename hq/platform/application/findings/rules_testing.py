"""A stand-in for the composed finding rules: one of them raising."""

from contextlib import AbstractContextManager
from dataclasses import replace
from unittest import mock

from ..plugins import composition
from . import rules
from .model import Finding, FindingRule


def raising(rule: FindingRule, error: Exception) -> AbstractContextManager[object]:
    """Every rule as HQ runs them, ``rule``'s detector raising ``error``,
    each time from its own raise, as a detector raises a new error each run."""

    def detect(_estate: object) -> tuple[Finding, ...]:
        raise error.with_traceback(None)

    composed = rules._composed(composition())
    held = tuple(replace(each, detect=detect) if each.name == rule.name else each for each in composed.rules)
    raised = replace(composed, rules=held, by_name={each.name: each for each in held}, origins={})
    return mock.patch.object(rules, "_composed", lambda _composition: raised)
