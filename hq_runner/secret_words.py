# Written by `mise run lint:drift-secret-words --fix` from hq/domains/control_plane/secret_words.py; edit that file.
"""The words that say a name holds a secret, and the one shape every secret
reader strikes, declared once for HQ and its automation worker.

The worker's image carries none of HQ, so ``hq_runner/secret_words.py`` is
this file's copy, which ``lint:drift-secret-words`` holds to it. This file
imports nothing but the standard library, so the copy runs as it is.
"""

import re

# Matched anywhere in a name, in any case: a name written as one word
# (``apikey``, ``authtoken``, ``dbpassword``) or in the plural says it as
# surely as one split by separators, and a name split into words would miss
# it. A bare "key" is no word here: a name ending in it is a lookup (a map's
# key, a sort key, a public key) as often as a credential.
NAMES = r"password|passwd|passphrase|secret|token|credential|api[_-]?key|private[_-]?key"
NAMED = re.compile(NAMES, re.IGNORECASE)

# A private key from its header to its footer, or to the end of a text cut short.
PRIVATE_KEY = (
    r"(?:-----BEGIN [A-Z0-9 ]*)?PRIVATE KEY(?: BLOCK)?-----"
    r"(?s:.*?-----END [A-Z0-9 ]*PRIVATE KEY(?: BLOCK)?-----|.*)"
)
