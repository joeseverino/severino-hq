from typing import Any

from django.test import SimpleTestCase
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hq.platform.application.automation_manifest import (
    OperationManifest,
)
from hq.platform.application.contracts import Closed


class ServiceLogs(Closed):
    service: str
    lines: int = 200


def declared(**changes: Any) -> dict[str, Any]:
    return {
        "id": "example.service_logs",
        "revision": "0123456789abcdef0123456789abcdef01234567",
        "playbook": "playbooks/service_logs.yml",
        "input_type": ServiceLogs,
        "target_kinds": ("example.machine",),
        "hosts": ("app.example.com",),
        "privilege": None,
        "effect": "read",
        "timeout_seconds": 120,
        "preconditions": ("The service is installed on the host.",),
        "verification": ("The answer holds the service's state and its last lines.",),
        "recovery": ("Nothing to recover: the procedure changes nothing.",),
        "retry": "safe",
        **changes,
    }


def manifest(**changes: Any) -> OperationManifest:
    return OperationManifest(**declared(**changes))


class PlaybookPath(Closed):
    playbook_path: str


class Inventory(Closed):
    inventory: str


class ExtraVars(Closed):
    extra: str = Field(alias="extra-vars")


class Limit(Closed):
    limit: str


class Loose(BaseModel):
    model_config = ConfigDict(extra="allow")


class NestsLoose(Closed):
    options: Loose | None = None


class Bag(Closed):
    values: dict[str, str]


class Anything(Closed):
    value: Any


class Revision(Closed):
    revision: str


class RevisionAndMount(Revision):
    mount: str


class ManifestTests(SimpleTestCase):
    def test_an_input_that_could_change_what_runs_or_takes_anything_is_refused(self) -> None:
        for model in (PlaybookPath, Inventory, ExtraVars, Limit, NestsLoose, Bag, Anything):
            with self.subTest(model.__name__), self.assertRaises(ValidationError):
                manifest(input_type=model)

    def test_only_a_change_for_named_hosts_whose_one_required_input_is_its_revision_previews_each_head(self) -> None:
        change = {"effect": "infrastructure_change", "retry": "never", "input_type": Revision, "previews_head": True}
        self.assertTrue(manifest(**change).previews_head)
        for refused in ({"effect": "read"}, {"hosts": ()}, {"input_type": RevisionAndMount}):
            with self.subTest(refused=sorted(refused)), self.assertRaises(ValidationError):
                manifest(**{**change, **refused})
