"""A page answered under HQ's policy: the headers a page a test puts together
is sent with, each style it writes lifted into a sheet of its own origin, and
the refusals a report names."""

import json
import re
from functools import cache
from hashlib import sha256
from html import unescape
from unittest import mock
from urllib.parse import urlsplit

from django.conf import settings
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils.csp import CSP

from hq.platform.core.csp_views import _blocked, _csp_violations, _directive
from hq.platform.core.speculation import rules_document
from hq.platform.core.tests.browser.answers import answered
from hq.platform.core.tests.browser.serving import NONCE

# HQ's policy takes a style only from a sheet of its own origin, and a page a
# test puts together is answered under it, so the gate lifts each style
# attribute such a page writes into a sheet it serves. Each element is named
# by a data attribute and its declarations are written twice: unlayered, where
# they outrank every rule of HQ's layered stylesheet as an inline style does,
# and in a layer named before HQ's, where an !important one outranks HQ's own
# as an inline one does. A page HQ answered is never lifted: a style it writes
# is refused, which is the policy's point, and test_rendered holds HQ's markup
# to writing none but the custom properties a table's layout hands its sheet,
# which the gate leaves where HQ writes them.
_STYLE_ATTRIBUTE = re.compile(r'(<[a-zA-Z][^>]*?)\sstyle="([^"]*)"')


# A <style> such a page writes is lifted the same way, its rules unlayered, as
# a sheet laid over the page (`add_css`) has them.
_STYLE_ELEMENT = re.compile(r"<style>(.*?)</style>", re.DOTALL)


_HEAD = re.compile(r"<head\b[^>]*>", re.IGNORECASE)


_DOCTYPE = re.compile(r"<!doctype html>", re.IGNORECASE)


LIFTED = "/gate-lifted-styles/"


_LIFTED_SHEETS: dict[str, str] = {}


def served_sheet(css):
    """The address the gate serves ``css`` at, a sheet of the page's own
    origin, which its policy admits."""

    path = f"{LIFTED}{sha256(css.encode()).hexdigest()[:16]}.css"
    _LIFTED_SHEETS[path] = css
    return path


@cache
def lifted(body):
    """``body`` with its style attributes moved to a sheet ``LIFTED`` serves,
    linked ahead of every other so its layer is the first one named."""

    declared = []
    sheets = []

    def named(match):
        declared.append(unescape(match[2]))
        return f'{match[1]} data-gate-style="{len(declared)}"'

    def taken(match):
        sheets.append(match[1])
        return ""

    body = _STYLE_ATTRIBUTE.sub(named, _STYLE_ELEMENT.sub(taken, body))
    if not declared and not sheets:
        return body
    rules = "\n".join(f'[data-gate-style="{at}"] {{ {style} }}' for at, style in enumerate(declared, 1))
    path = served_sheet(f"@layer gate-lifted {{\n{rules}\n}}\n{rules}\n" + "\n".join(sheets))
    opening = _HEAD.search(body) or _DOCTYPE.search(body)
    at = opening.end() if opening else 0
    return f'{body[:at]}<link rel="stylesheet" href="{path}">{body[at:]}'


def policy_reports(body):
    """Each violation a report to HQ's endpoint names, as the page's path, the
    directive and what it refused, read as the endpoint reads it."""

    try:
        violations = _csp_violations(json.loads(body))
    except ValueError:
        return [("", "an unreadable report", body[:80] or "nothing")]
    return [
        (
            urlsplit(str(violation.get("document-uri") or violation.get("documentURL") or "")).path,
            _directive(violation) or "a directive",
            _blocked(violation) or "inline",
        )
        for violation in violations
    ]


# What carries the policy: Django's two headers, and the endpoint core.middleware
# names for its reports.
POLICY_HEADERS = (CSP.HEADER_ENFORCE, CSP.HEADER_REPORT_ONLY, "Reporting-Endpoints")


def policy():
    """The policy headers HQ sends with a page that took a nonce, read off a
    real one whose nonce is ``NONCE``: what a page put together by a test is
    answered with, so its script tags carry ``NONCE``."""

    with mock.patch("django.utils.csp.generate_nonce", return_value=NONCE):
        response = Client().get(settings.LOGIN_URL)
    headers = {name: value for name, value in response.items() if name in POLICY_HEADERS}
    if f"'nonce-{NONCE}'" not in headers.get(CSP.HEADER_ENFORCE, ""):
        raise AssertionError(f"{settings.LOGIN_URL} took no nonce, so its policy admits no script.")
    return headers


def named_by_every_page():
    """What a signed-in page's headers send the browser to fetch, by path, as
    HQ's view answers it: the speculation rules."""

    path = reverse("speculation_rules")
    return {path: answered(rules_document(RequestFactory().get(path)))}
