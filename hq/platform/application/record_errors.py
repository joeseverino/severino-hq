"""The ways a use case refuses: not there, a clash, forbidden by policy or
state, unusable material, or a value HQ cannot act on.

An adapter answers each one way, by its ``code``. A ``reason`` is a
``Sentence``, written by the host and never taken from a request or a
dependency, since it is the only text an adapter answers with.
"""

from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, ClassVar, cast

from .refusal_codes import Code
lazy from .ui import ended

# A sentence HQ wrote: a ``str``, which HQ's mypy reads as ``Written`` and
# holds every value passed for one to (tools/lint/mypy_sentence.py).
Sentence = str

if TYPE_CHECKING:
    from .refusal_status import RefusalDetails

    class Written(str):
        """What HQ's mypy reads ``Sentence`` as."""


def worded(text: Sentence) -> Sentence:
    """``text``, as the sentence HQ's mypy holds it to be, for a value built in a function's body."""

    return text


class HostRefusal(Exception):
    """A refusal whose ``reason`` every adapter may show as it stands."""

    code: ClassVar[Code]

    def __init__(self, reason: Sentence, *, details: RefusalDetails | None = None, settles: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        # What gets past the refusal, as the envelope's ``details`` carries it.
        self.details = details
        # Whether what refuses it ends by itself while HQ watches.
        self.settles = settles

    # Its words are ``reason`` as written: words worded afresh where they are
    # read (``moments.Fresh``) stay so, where ``Exception`` would copy them
    # into fixed text, and a copy into other text is refused as theirs is.
    def __str__(self) -> str:
        return self.reason

    def __format__(self, spec: str) -> str:
        return format(self.reason, spec)


class RecordNotFound(HostRefusal, LookupError):
    """The record the request names does not exist, or the caller cannot see it."""

    code = Code.NOT_FOUND


def missing(noun: Sentence, named_by: Sentence) -> RecordNotFound:
    """The refusal of a name no record of a kind has, read or acted on."""

    return RecordNotFound(cast("Sentence", ended(f"HQ holds no {noun} by that {named_by}")))


def one_of[T](items: Iterable[T], matches: Callable[[T], bool], refusal: Sentence) -> T:
    """The first of a read's ``items`` that ``matches``, or the refusal that none does."""

    for item in items:
        if matches(item):
            return item
    raise RecordNotFound(refusal)


class RecordConflict(HostRefusal):
    """The write would clash with a record that already exists or has moved on."""

    code = Code.CONFLICT


class StaleRecord(RecordConflict):
    """The record changed after the caller read it. The runner says which kind it is, by its command's ``Target``."""


class PolicyError(HostRefusal, ValueError):
    """The request is valid in shape, and HQ's settings or the record's state refuse it."""

    code = Code.PRECONDITION


class CertificateError(HostRefusal, ValueError):
    """The uploaded material is not a usable certificate and key pair."""

    code = Code.INVALID_MATERIAL


class InputError(HostRefusal, ValueError):
    """A value of the right type that HQ cannot act on, said in the host's words."""

    code = Code.INVALID_INPUT
