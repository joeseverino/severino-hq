"""A single-row record's form page opens on its one row, or as its set-up
while none is stored, and saves through the command that names it by taking
no target, which keeps what it is not sent."""

from dataclasses import dataclass, replace
from unittest import mock

from django.test import TestCase, override_settings
from django.urls import path
from django.views.generic import UpdateView

from hq.config.urls import urlpatterns as host_urlpatterns
from hq.domains.control_plane.models import DashboardConfiguration
from hq.platform.application.capabilities import capability_words, execute_capability
from hq.platform.application.command_fields import RequiredText
from hq.platform.application.effects import Effect
from hq.platform.application.integration_specs import CapabilitySpec, Kept, keeps
from hq.platform.application.integration_testing import override_integration_graph
from hq.platform.application.integrations import held_graph
from hq.platform.application.labels import SAVE_CHANGES
from hq.platform.application.pages import PageMixin
from hq.platform.application.plugin_testing import form_keyed
from hq.platform.application.security import Capability, cli_principal
from hq.platform.core.audit import say_on_save
from hq.platform.core.testing import operator
from hq.platform.core.writes import CommandFormPage


@dataclass(frozen=True, slots=True)
class ExampleSettingsCommand:
    infrastructure_label: RequiredText
    weather_label: str = ""


def _stored() -> dict[str, str]:
    row = DashboardConfiguration.objects.filter(pk=1).first()
    return {} if row is None else {"infrastructure_label": row.infrastructure_label, "weather_label": row.weather_label}


@keeps(Kept(_stored))
def save_example_settings(command: ExampleSettingsCommand) -> dict[str, object]:
    row = DashboardConfiguration.objects.filter(pk=1).first() or DashboardConfiguration()
    row.infrastructure_label = command.infrastructure_label
    row.weather_label = command.weather_label
    say_on_save(row, "Example settings saved")
    row.save()
    return {"ok": True, "message": "Example settings saved."}


SETTINGS = CapabilitySpec(
    "example.settings.set",
    "",
    Effect.REMOTE_WRITE,
    Capability.READ,
    ExampleSettingsCommand,
    save_example_settings,
    label="Set up the example settings",
)


class ExampleSettingsPage(PageMixin, CommandFormPage, UpdateView):
    model = DashboardConfiguration
    creates = updates = SETTINGS.name
    listed_route = "dashboard"
    page_title = "Example settings"


urlpatterns = [path("example/settings/", ExampleSettingsPage.as_view(), name="example-settings"), *host_urlpatterns]


@override_settings(ROOT_URLCONF=__name__)
class OneRowFormPageTests(TestCase):
    def setUp(self):
        operator(self.client, "example-operator")
        graph = held_graph()
        self.enterContext(
            override_integration_graph(replace(graph, capabilities={**graph.capabilities, SETTINGS.name: SETTINGS}))
        )
        self.enterContext(mock.patch.object(DashboardConfiguration, "get_absolute_url", lambda _row: "/", create=True))

    def test_it_opens_on_the_stored_row_and_saves_it(self):
        DashboardConfiguration.objects.create(pk=1, infrastructure_label="Example lab", weather_label="Outside")

        page = self.client.get("/example/settings/")
        self.assertEqual(page.context["form"].initial["infrastructure_label"], "Example lab")
        self.assertEqual(page.context["form_verb"], SAVE_CHANGES)

        self.client.post(
            "/example/settings/", form_keyed({"infrastructure_label": "Example rack", "weather_label": ""})
        )
        self.assertEqual(
            list(DashboardConfiguration.objects.values_list("infrastructure_label", "weather_label")),
            [("Example rack", "")],
        )

    def test_while_none_is_stored_it_opens_as_its_set_up(self):
        page = self.client.get("/example/settings/")
        self.assertEqual(page.context["form_verb"], capability_words(SETTINGS.name))

        self.client.post("/example/settings/", form_keyed({"infrastructure_label": "Example lab"}))
        self.assertEqual(DashboardConfiguration.objects.get().infrastructure_label, "Example lab")

    def test_a_write_keeps_what_it_is_not_sent_and_needs_it_while_none_is_stored(self):
        refused = execute_capability(SETTINGS.name, {"weather_label": "Rain"}, principal=cli_principal())
        self.assertFalse(refused["ok"])

        DashboardConfiguration.objects.create(pk=1, infrastructure_label="Example lab", weather_label="Outside")
        answer = execute_capability(SETTINGS.name, {"weather_label": "Rain"}, principal=cli_principal())
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(
            list(DashboardConfiguration.objects.values_list("infrastructure_label", "weather_label")),
            [("Example lab", "Rain")],
        )
