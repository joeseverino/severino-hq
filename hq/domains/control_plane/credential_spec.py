"""How a connection's credential is replaced: minted by a task, or granted at its provider."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .permissions import Permission


@dataclass(frozen=True, slots=True)
class OperatorTask:
    """A mise task an operator runs on their own machine with a bootstrap credential.

    ``bootstrap`` pairs each environment variable the task reads with the
    projection variable whose field on the bootstrap item holds it, so a
    bootstrap item is shaped like the connection.
    """

    task: str
    bootstrap: tuple[tuple[str, str], ...]

    @property
    def invocation(self) -> tuple[str, str, str]:
        """The words that run the task, from the checkout."""

        return ("mise", "run", self.task)


@dataclass(frozen=True, slots=True)
class Minter(OperatorTask):
    """How an observer credential for one provider is minted and stored.

    ``stores`` pairs each ``--store`` flag with the projection variable whose
    field it fills, the secret first.
    """

    stores: tuple[tuple[str, str], ...] = ()
    # The flag naming the account, when the credential is minted for one.
    account_flag: str = ""


@dataclass(frozen=True, slots=True)
class Extender(OperatorTask):
    """How a credential granted at its provider gains what it lacks, in place:
    named by the ``id`` its grant's record holds."""

    id_flag: str = ""
    # The flag that makes the task change it rather than say what it would change.
    act_flag: str = ""


@dataclass(frozen=True, slots=True)
class Grants:
    """Where a credential says what it is granted: the reading whose records
    are each one grant of it, and how the provider's own screens grant what
    one lacks."""

    kind: str
    # Of the permissions asked, those one record's grant gives less of; None
    # for a record that states no grant, whose reading was refused its details.
    short: Callable[[Mapping[str, Any], tuple[Permission, ...]], tuple[Permission, ...] | None]
    # Of what one record's grant gives, each write permission none asked is,
    # as the provider names it: a read beyond what HQ asks is left out, since
    # a read-only source costs nothing to hold.
    surplus: Callable[[Mapping[str, Any], tuple[Permission, ...]], tuple[str, ...]]
    # The step that grants ``missing`` by hand and the pages it is taken on,
    # read from every grant's record and every record of ``registration``;
    # None where a replacement is minted instead (``ConnectionKind.minter``).
    grant: (
        Callable[[tuple[Mapping[str, Any], ...], tuple[Mapping[str, Any], ...], tuple[Permission, ...]], Granted] | None
    ) = None
    # The reading of the credential's own registration, where the provider keeps one apart from its grants.
    registration: str = ""
    # The task that grants what it lacks in place of the provider's step by hand.
    extender: Extender | None = None


@dataclass(frozen=True, slots=True)
class Granted:
    """The provider's step that grants what a credential lacks, and the
    pages it is taken on, each its words and its address."""

    step: str
    pages: tuple[tuple[str, str], ...] = ()
