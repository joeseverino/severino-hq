"""A controller's sealing key for tests, and what it opens."""

import base64
import secrets as random

from hq.platform.core.tests.test_seal import SUITE, ciphertext, private_key, public_bytes

# A controller's seed for these tests, and the public half HQ seals to.
SEAL_SEED = random.token_bytes(32)
SEAL_PUBLIC_KEY = base64.b64encode(public_bytes(SEAL_SEED)).decode()


def opened(sealed: str, resource_key: str, slot: str) -> str:
    """What the controller holding SEAL_SEED reads from a sealed value."""

    info = f"hq-seal/v1|{resource_key}|{slot}".encode()
    return SUITE.decrypt(ciphertext(sealed), private_key(SEAL_SEED), info).decode()
