"""The ways a use case refuses: not there, a clash, forbidden by policy or
state, or a value HQ cannot act on.

An adapter answers each one way, by its ``code``. A ``reason`` is a
``Sentence``, written by the host and never taken from a request or a
dependency but for a bare name (``naming``), since it is the only text an adapter answers with.
"""

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import KW_ONLY, dataclass
from typing import TYPE_CHECKING, Any, ClassVar, cast

from django.utils.text import get_text_list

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


# A bare name: one short word, so it can say nothing of its own to an agent that reads it.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")


def naming(found: Iterable[str], otherwise: Sentence) -> Sentence:
    """The machines or records a refusal means, as its sentence says them:
    ``otherwise`` where there is none, or one is no bare name."""

    said = list(found)
    return cast("Sentence", get_text_list(said, "and")) if said and all(map(_NAME.fullmatch, said)) else otherwise


@dataclass(frozen=True, slots=True)
class Refused:
    """Why a call is refused, one value from the command that refuses it to
    the door that answers: HQ's code and the words a person reads.
    ``settles`` says it ends by itself while HQ watches (checks running, a
    certificate being issued), so nothing about it is the reader's to do,
    rather than waiting on someone (a grant, a step by hand): Notifications lists
    a press it refuses under what its reader does (``decisions.doing``).
    ``details`` is what gets past it, ``fix_url`` where what it needs is set
    up, and ``retry_after`` the whole seconds until asking again can succeed,
    for a code that says "later"."""

    said: str
    _: KW_ONLY
    settles: bool = False
    details: RefusalDetails | None = None
    fix_url: str = ""
    code: Code = Code.PRECONDITION
    retry_after: int | None = None

    @property
    def status(self) -> int:
        return self.code.status

    @property
    def scope(self) -> str:
        """The permission an ``insufficient_scope`` refusal names, which a door's challenge repeats; "" for any other."""

        if self.code != Code.INSUFFICIENT_SCOPE or not isinstance(self.details, Mapping):
            return ""
        return str(self.details.get("scope", ""))

    def envelope(self) -> dict[str, Any]:
        """The envelope a door answers it in (``RefusalEnvelope``)."""

        error: dict[str, Any] = {"code": self.code, "message": self.said}
        if self.details is not None:
            error["details"] = self.details
        if self.retry_after is not None:
            error["retry_after"] = self.retry_after
        return {"ok": False, "error": error}


class HostRefusal(Exception):
    """The one way HQ refuses: raised with the ``Refused`` it carries, which
    every adapter answers as it stands, or as one of the families below with
    its sentence, under the family's ``code``."""

    code: ClassVar[Code]

    def __init__(
        self, reason: Sentence | Refused, *, details: RefusalDetails | None = None, settles: bool = False
    ) -> None:
        self.refused = (
            reason if isinstance(reason, Refused) else Refused(reason, settles=settles, details=details, code=self.code)
        )
        super().__init__(self.refused.said)

    @property
    def reason(self) -> Sentence:
        return cast("Sentence", self.refused.said)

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


class InputError(HostRefusal, ValueError):
    """A value of the right type that HQ cannot act on, said in the host's words."""

    code = Code.INVALID_INPUT
