"""How a connection's credential is replaced: minted by a task, or granted at its provider."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .permissions import Permission


@dataclass(frozen=True, slots=True)
class Minter:
    """How an observer credential for one provider is minted and stored.

    ``task`` is the mise task that mints it. ``stores`` pairs each ``--store``
    flag with the projection variable whose field it fills, the secret first.
    ``bootstrap`` pairs each environment variable the task reads with the
    projection variable whose field on the bootstrap item holds it, so a
    bootstrap item is shaped like the connection.
    """

    task: str
    stores: tuple[tuple[str, str], ...]
    bootstrap: tuple[tuple[str, str], ...]
    # The flag naming the account, when the credential is minted for one.
    account_flag: str = ""

    @property
    def invocation(self) -> tuple[str, str, str]:
        """The words that run the task, from the checkout."""

        return ("mise", "run", self.task)


@dataclass(frozen=True, slots=True)
class Grants:
    """Where a credential granted at its provider, rather than minted, says
    what it is granted: the reading whose records are each one grant of it,
    and how the provider's own screens grant what one lacks."""

    kind: str
    # Of the permissions asked, those one record's grant gives less of.
    short: Callable[[Mapping[str, Any], tuple[Permission, ...]], tuple[Permission, ...]]
    # The step that grants ``missing`` by hand, read from every grant's record.
    grant: Callable[[tuple[Mapping[str, Any], ...], tuple[Permission, ...]], str]
