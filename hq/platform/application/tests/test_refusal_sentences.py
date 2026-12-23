"""A refusal says what HQ wrote, in the shapes its schema names, and nothing the caller sent or a dependency said."""

from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from jsonschema import Draft202012Validator

from hq.domains.control_plane.models import ManagedResource
from hq.domains.docs_index.importer import validate_manifest_data
from hq.platform.core.testing import READER, declare, managing_everything
from hq.platform.mcp.shapes import REFUSED

from ..capabilities import execute_capability
from ..certificates import material_for
from ..input_errors import django_refusal, pydantic_refusal
from ..record_errors import CertificateError, RecordNotFound
from ..refusal_codes import Code
from ..refusal_status import Refusal, next_call
from ..topology import derive_topology, topology
from .host_only import host_only
from .test_approvals import POLICY_KEY, an_operator, declare_policy
from .writers import keyed


class OwnWordsTests(TestCase):
    def test_a_policy_that_is_not_json_is_refused_without_its_text_or_the_parsers(self):
        managing_everything()
        declare_policy()
        ManagedResource.objects.filter(key=POLICY_KEY).update(spec={"document": '{"groups": example-unparsed'})

        # Asked as a signed-in person, who is not held.
        answer = execute_capability(
            "tailnet.policy.remove_empty_groups",
            keyed({"reason": "Stated reason for the change."}),
            principal=an_operator(),
            target=POLICY_KEY,
        )

        self.assertEqual(answer["error"]["code"], "precondition")
        self.assertNotIn("example-unparsed", answer["error"]["message"])
        self.assertNotIn("line 1", answer["error"]["message"])

    def test_a_key_with_no_stored_certificate_is_not_named(self):
        """The controller asks for material by key over the bridge, not as a capability."""

        with self.assertRaises(CertificateError) as refused:
            material_for("example-sent-key")

        self.assertNotIn("example-sent-key", refused.exception.reason)

    def test_a_topology_focus_outside_its_lens_is_refused(self):
        declare("lonely-record", "adguard.rewrite", {"domain": "lonely.example.test", "answer": "192.0.2.10"})
        with host_only():
            every = {node.id for node in derive_topology(principal=READER).nodes}
            kept = {node["id"] for node in topology(principal=READER, lens="unobserved-resources")["nodes"]}
            outside = sorted(every - kept)
            self.assertTrue(outside)

            with self.assertRaises(RecordNotFound):
                topology(principal=READER, lens="unobserved-resources", focus=outside[0])


class DetailsTests(SimpleTestCase):
    def test_each_shape_a_refusal_gives_its_details_meets_the_schema(self):
        missing = [{"type": "missing", "loc": ("title",), "msg": "Required"}]
        for shape, details in {
            "pointers": {"next": next_call("describe_resources", name="example"), "field": "target"},
            "pydantic": pydantic_refusal("example", missing).details,
            "django": django_refusal(
                "example", ValidationError({"title": ValidationError("x", code="required")})
            ).details,
            "records": validate_manifest_data([{}]),
        }.items():
            with self.subTest(shape):
                answer = Refusal(Code.INVALID_INPUT, "Example refused.", details).answer()
                self.assertTrue(Draft202012Validator(REFUSED).is_valid(answer))
