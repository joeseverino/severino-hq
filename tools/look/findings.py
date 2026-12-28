"""dev:look's pages of a finding rule's examples: ``finding/<rule>/<n>/page`` is
where the first finding its nth firing example raises is read (its record's
page, else the findings of its rule), and ``finding/<rule>/<n>/notifications`` the
Notifications holding its row. A name that begins several is all of them. Each is drawn
over the example's own estate as the crowded estate's pages are
(``render_pages``), at the moment the example is read."""

from collections.abc import Iterable
from contextlib import ExitStack
from functools import cache
from typing import Any

from django.test import Client
from django.urls import reverse

from hq.platform.application.findings.derived import estate_findings
from hq.platform.application.security import web_principal
from hq.platform.application.url_query import with_query
from hq.platform.core.example_estate import example_owner
from hq.platform.core.example_estate.testing import as_production, sign_in
from hq.platform.core.tests.browser.estate_pages import record_address
from hq.platform.core.tests.test_browser_fixtures import render_pages
from tools import task
lazy from hq.platform.application.tests.finding_estates import as_examples_are, firing, standing

FINDING = "finding"


def is_finding(name: str) -> bool:
    return task.is_estate(name, FINDING)


@cache
def _pages() -> dict[str, tuple[str, int]]:
    """Every page there is, by name, with its rule and its example's place."""

    return {
        f"{FINDING}/{rule}/{at}/{where}": (rule, at)
        for rule, fires in firing().items()
        for at in range(1, len(fires) + 1)
        for where in ("page", "notifications")
    }


def findings_named(name: str) -> list[str]:
    """The pages ``name`` is or begins, or ``task.PageRefused`` with the names
    nearest it: its rule's, else each rule's."""

    begins = dict.fromkeys(page.rsplit("/", up)[0] for page in _pages() for up in (2, 1, 0))
    rules = [each for each in begins if each.count("/") == 1]
    rule = next((each for each in rules if name.startswith(f"{each}/")), "")
    task.pages((name,), (), [each for each in begins if each == rule or each.startswith(f"{rule}/")] if rule else rules)
    return [page for page in _pages() if page == name or page.startswith(f"{name}/")]


def draw_findings(asked: Iterable[str]) -> dict[str, str]:
    """Each finding page ``asked`` names, as its owner is answered it."""

    of: dict[tuple[str, int], list[str]] = {}
    for name in asked:
        of.setdefault(_pages()[name], []).append(name)
    if not of:
        return {}
    drawn: dict[str, str] = {}
    with as_production(), as_examples_are():
        for (rule, at), names in of.items():
            with standing(firing()[rule][at - 1]):
                owner = example_owner()
                client = Client()
                sign_in(client, owner)
                at_page = {
                    name: _read_at(rule, owner) if name.endswith("/page") else reverse("notifications")
                    for name in names
                }
                drawn |= render_pages(client, {name: (lambda url=url: url, ExitStack) for name, url in at_page.items()})
    return drawn


def _read_at(rule: str, owner: Any) -> str:
    """The page of the record the first finding of ``rule`` is about, else the rule's own list of them."""

    found = estate_findings(principal=web_principal(owner), rule=rule)
    linked = next((finding.subject_link.url for finding in found if finding.subject_link), "")
    return record_address(linked) or with_query(reverse("control_plane:findings"), {"rule": rule})
