"""A command that would refuse now is offered as unusable, saying why.

The example plugin's outbound work declares its refusals; a connection family
offers that work on its rows. The link to it, wherever it is drawn, carries
the refusal from the one declaration, and a press is still refused by the
server.
"""

from dataclasses import replace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from django.urls import reverse

from hq.domains.jobs.models import Job
from hq.platform.application.connections.reachable import ConnectionAbility, ConnectionInstance, ConnectionSpec
from hq.platform.application.markup_testing import within
from hq.platform.application.plugin_testing import form_keyed, offering
from hq_sdk.testing import held_jobs
from tests.fixtures.example_hq_plugin import outbound as example, plugin as example_plugin

from ..entity_links import connection_anchor
from .test_outbound_work import SCRIPT, ComposedExample

CLOSED = "The registry is closed for the night."
ARCHIVED_SAID = "An archived note is not looked up."


def _notes_spec(*notes: str) -> ConnectionSpec:
    """A connection per note, each offering the example's two pieces of work."""

    abilities = (
        ConnectionAbility("notes.lookup", "Look up", "Ask about this note.", capability=example.LOOKUP),
        ConnectionAbility("notes.refresh", "Refresh", "Ask about every note.", capability=example.REFRESH),
    )
    return ConnectionSpec(
        "example.notes",
        "Notes",
        "The registry's notes.",
        "notes.read",
        lambda: tuple(
            ConnectionInstance(
                note, note, "registry", "good", "Read", ability_names=("notes.lookup",), credential_model="none"
            )
            for note in notes
        ),
        abilities,
    )


DECLARED = example.work


def _closed_registry() -> tuple:
    """The example's work, with Refresh refused by a read of the database."""

    def refuse(subject):
        Job.objects.exists()
        return CLOSED

    return tuple(replace(work, refuse=refuse) if work.name == example.REFRESH else work for work in DECLARED())


def on_rows(page, *notes: str) -> list:
    """The elements on the rows of ``notes``, so what another installed
    extension offers on the same page is not counted."""

    return [element for note in notes for element in within(page, "id", connection_anchor(note))]


def refused_on(page, *notes: str) -> list:
    return [element for element in on_rows(page, *notes) if element.attrs.get("aria-disabled") == "true"]


class ConnectionsPage(ComposedExample):
    def connections(self, *notes: str, abilities: tuple[str, ...] = ("notes.lookup",)):
        spec = _notes_spec(*notes)
        provider = spec.instance_provider
        spec = replace(
            spec, instance_provider=lambda: tuple(replace(item, ability_names=abilities) for item in provider())
        )
        with offering(spec):
            return self.client.get(reverse("control_plane:connections"))

    def close_the_registry(self):
        integration = example_plugin.integration
        patch = mock.patch.object(
            example_plugin, "integration", lambda: replace(integration(), outbound=_closed_registry)
        )
        patch.start()
        self.addCleanup(patch.stop)


class ARefusedCommandIsDrawnUnusableTests(ConnectionsPage):
    def test_a_row_offering_refused_work_says_why_and_cannot_be_pressed(self):
        page = self.connections(example.ARCHIVED, "first-note")

        (unusable,) = refused_on(page, example.ARCHIVED, "first-note")
        self.assertEqual(unusable.words, "Look up")
        # Its reason is words on its row, never a title alone.
        self.assertTrue(any(ARCHIVED_SAID in element.words for element in on_rows(page, example.ARCHIVED)))
        self.assertNotIn("href", unusable.attrs)
        self.assertNotIn("formaction", unusable.attrs)
        # The note that can be looked up is offered live, about its own row.
        (live,) = (
            element for element in on_rows(page, "first-note") if "href" in element.attrs and element.words == "Look up"
        )
        self.assertEqual(parse_qs(urlsplit(live.attrs["href"]).query)["target"], ["first-note"])

    def test_a_press_on_refused_work_is_still_refused_before_any_job(self):
        self.close_the_registry()

        with held_jobs() as held:
            response = self.client.post(reverse("jobs:ask", args=[example.REFRESH]), form_keyed(), headers=SCRIPT)

        self.assertEqual((response.status_code, response.text), (409, CLOSED))
        self.assertEqual((Job.objects.count(), held.waiting), (0, []))
