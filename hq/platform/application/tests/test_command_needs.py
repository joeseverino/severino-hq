"""What a command declares its record must meet is asked, in one sentence, wherever a call of it passes."""

from django.test import TestCase, override_settings, tag

from hq.platform.api.tests.tokens import ISSUER, RESOURCE

from ..capabilities import UndeclaredRefusal
from ..command_testing import walked
from ..machines import Machine
from ..plugin_testing import installed
from ..record_errors import PolicyError
from .command_examples import EXAMPLES
from .consent import another_command_writing, pressed
from .procedures import Supply, manifest
from .test_app_update_approval import APP as UPDATED, applies
from .test_certificates import SEAL_PUBLIC_KEY


@tag("walk")
@override_settings(
    SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS=True,
    SEVERINO_SEAL_PUBLIC_KEY=SEAL_PUBLIC_KEY,
    SEVERINO_SITE_HOST="hq.example.com",
    SEVERINO_API_RESOURCE=RESOURCE,
    OIDC_ISSUER=ISSUER,
)
class CommandNeedsTests(TestCase):
    """The host's own, with no extension installed: an extension walks its commands in its own tests."""

    def setUp(self):
        self.enterContext(installed(alone=True))
        supply = Supply(self, manifest(), applies())
        # The machine an app update applies on, beside those the playbook of its own runs on.
        supply.machines = (*supply.machines, Machine(UPDATED))

    def test_what_each_needs_is_declared_and_asked_alike_at_every_door(self):
        walked(self, EXAMPLES)

    def test_a_refusal_no_declaration_says_first_fails_the_call(self):
        def refuses(_consented):
            raise PolicyError("Example reason.")

        with another_command_writing(refuses) as name, self.assertRaisesRegex(UndeclaredRefusal, "Example reason"):
            pressed(name)
