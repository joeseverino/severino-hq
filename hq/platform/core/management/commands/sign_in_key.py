"""The public key HQ's sign-in client proves itself with, as the JWK an
operator registers at the identity provider before anyone signs in.

    python manage.py sign_in_key

Makes the key first when HQ has none. Prints the public half alone.
"""

import json
from typing import override

from django.core.management.base import BaseCommand

from hq.platform.core import sign_in_key


class Command(BaseCommand):
    help = "Print the public key to register as HQ's sign-in client credential, making the key first if there is none."

    @override
    def handle(self, *args, **options):
        self.stdout.write(json.dumps(sign_in_key.public_jwk()))
