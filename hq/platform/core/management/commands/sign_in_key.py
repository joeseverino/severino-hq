"""What an operator registers as HQ's sign-in client's federated credential
at the identity provider before anyone signs in: its Issuer, Subject and
Audience, and the public key, as a JWK.

    python manage.py sign_in_key

Makes the key first when HQ has none. Prints the public half alone.
"""

from typing import override

from django.core.management.base import BaseCommand

from hq.platform.core import sign_in_key


class Command(BaseCommand):
    help = (
        "Print the Issuer, Subject, Audience and public key to register as HQ's sign-in client credential, making "
        "the key first if there is none."
    )

    @override
    def handle(self, *args, **options):
        for label, value in sign_in_key.registration().items():
            self.stdout.write(f"{label}: {value}")
