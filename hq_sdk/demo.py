"""A demo: what a domain keeps that a stranger must not read.

A model wraps each such field in ``private`` where it declares it, with the
kind of stand-in it takes, and nothing else is written: every page, table,
finding and chart that reads the field shows the stand-in to a browser whose
demo switch is on, and the stored value to anyone else. Whether something is
connected, failing or waiting is a fact, and never private, and neither is a
date. A fact worked out from a private field is asked within ``stored_values``.
"""

from hq.platform.application.private_fields import AMOUNT, IDENTIFIER, NAME, SENTENCE, private, scaled
from hq.platform.core.demo_mode import stored_values

__all__ = [
    "AMOUNT",
    "IDENTIFIER",
    "NAME",
    "SENTENCE",
    "private",
    "scaled",
    "stored_values",
]
