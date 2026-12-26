"""Every file a command takes is held to its own declared limit, on every door."""

import base64
import json
from dataclasses import dataclass
from typing import Annotated
from unittest import mock

from django.test import TestCase, override_settings
from pydantic import Field

from hq.domains.receipts.services import ReceiptFile
from hq.platform.api.tests.tokens import ISSUER, RESOURCE, _serving, _token

from ..capabilities import execute_capability
from ..command_fields import NonEmpty, RequiredText, Upload
from ..integration_specs import CapabilitySpec
from ..integration_testing import override_integration_graph
from ..integrations import compile_integration_graph
from ..security import Principal

MIB = 1024 * 1024
DOCUMENT = Upload(max_bytes=MIB)
# A host grant a token holds, since a grant no command in HQ names is dropped.
GRANT = "write_projects"


@dataclass(frozen=True, slots=True)
class ExampleDocument:
    name: RequiredText
    content: str


@dataclass(frozen=True, slots=True)
class ExampleImport:
    """Shaped as an extension's import is: a list of documents, each a file."""

    documents: Annotated[list[Annotated[ExampleDocument, DOCUMENT]], NonEmpty(), Field(max_length=2)]


@dataclass(frozen=True, slots=True)
class ExampleKeep:
    file: Annotated[ReceiptFile, Upload(max_bytes=10)]


def _ran(command) -> dict:
    return {"ok": True}


def _documents(*lengths: int) -> list[dict[str, str]]:
    return [{"name": f"export-{at}.csv", "content": "A" * length} for at, length in enumerate(lengths)]


@override_settings(
    OIDC_ISSUER=ISSUER,
    SEVERINO_API_RESOURCE=RESOURCE,
    SEVERINO_API_LEEWAY_SECONDS=30,
    OIDC_RP_SIGN_ALGO="RS256",
    SEVERINO_SITE_HOST="hq.example.com",
)
class DeclaredFileTests(TestCase):
    def setUp(self):
        self.ran = mock.Mock(wraps=_ran)
        specs = (
            CapabilitySpec(
                "example.document.import", "Import documents.", "remote_write", GRANT, ExampleImport, self.ran
            ),
            CapabilitySpec("example.file.upload", "Keep a file.", "remote_write", GRANT, ExampleKeep, self.ran),
        )
        graph = compile_integration_graph(capabilities=specs, resources=(), connections=())
        self.enterContext(override_integration_graph(graph))
        self.enterContext(_serving())

    def _post(self, documents: list[dict[str, str]], key: str):
        return self.client.post(
            "/api/v2/capabilities/example.document.import/",
            data=json.dumps({"payload": {"documents": documents}}),
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {_token(scope=GRANT)}",
            HTTP_IDEMPOTENCY_KEY=key,
        )

    def test_each_file_of_a_list_is_held_to_the_limit_of_its_own(self):
        full = DOCUMENT.max_encoded
        within, over = self._post(_documents(full, full), "within"), self._post(_documents(full, full + 1), "over")

        self.assertEqual((within.status_code, over.status_code), (200, 400), over.content[:300])
        self.assertEqual(over.json()["error"]["details"][0]["loc"], ["documents", 1])
        self.ran.assert_called_once()

    def test_a_file_longer_than_its_limit_encodes_to_is_never_decoded(self):
        principal = Principal("example-automation", "api", frozenset({GRANT}))
        file = {"name": "scan.pdf", "content_type": "application/pdf", "content": "A" * 20}
        with mock.patch.object(base64, "b64decode", wraps=base64.b64decode) as decode:
            said = execute_capability(
                "example.file.upload", {"file": file, "idempotency_key": "long"}, principal=principal
            )

        self.assertEqual(said["error"]["details"][0]["loc"], ["file"])
        decode.assert_not_called()
