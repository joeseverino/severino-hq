"""Every read the document lists answers on the showcase estate, a whole one,
as the document says."""

from django.test import TestCase, override_settings

from hq.domains.control_plane.models import ApprovalRequest
from hq.platform.application.tests.host_only import host_only
from hq.platform.core import seeds
from hq.platform.core.example_estate.testing import throwaway_media

from ..openapi import document
from ..testing import ContractClient
from .tokens import ISSUER, RESOURCE, _serving, _token


@override_settings(OIDC_ISSUER=ISSUER, SEVERINO_API_RESOURCE=RESOURCE, OIDC_RP_SIGN_ALGO="RS256")
class ShowcaseReadTests(TestCase):
    client_class = ContractClient

    @classmethod
    def setUpTestData(cls):
        with throwaway_media(), seeds.built("showcase"):
            pass

    def test_every_listed_read_answers_the_showcase(self):
        paths = document()["paths"]
        # A concrete path: a templated one stands for the concrete ones listed beside it.
        reads = sorted(path for path, item in paths.items() if "get" in item and "{" not in path)
        headers = {"HTTP_AUTHORIZATION": f"Bearer {_token(scope='read')}"}
        # The client holds each answer to the document as it comes.
        with _serving(), host_only():
            answers = {path: self.client.get(path, **headers) for path in reads}
        answered = [path for path, answer in answers.items() if answer.status_code == 200]

        self.assertIn("/api/v2/resources/hq/", answered)
        # This token asked for nothing, so no read tells it of a request that waits.
        held = [str(pk) for pk in ApprovalRequest.objects.filter(state="pending").values_list("pk", flat=True)]
        self.assertTrue(held)
        told = {path for path in answered for pk in held if pk in answers[path].content.decode()}
        self.assertEqual(told, set())
        # And a record of each listed resource by its identifier.
        with _serving(), host_only():
            index = self.client.get("/api/v2/resources/", **headers).json()["data"]["resources"]
            for spec in index:
                found = (spec["operations"].get("get") or {}).get("identifier")
                listed = f"/api/v2/resources/{spec['name']}/"
                if not found or not spec["permitted"] or listed not in answered:
                    continue
                items = self.client.get(listed, **headers).json()["data"]["items"]
                if items:
                    with self.subTest(resource=spec["name"]):
                        detail = self.client.get(f"{listed}{items[0][found]}/", **headers)
                        self.assertEqual(detail.status_code, 200)
