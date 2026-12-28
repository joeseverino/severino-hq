"""What an adapter says HQ does with its provider, for someone deciding whether HQ suits them."""

from collections.abc import Mapping
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class WorksWith:
    """One provider's row in README's table, declared as ``WORKS_WITH`` beside
    what it sums up.

    Each phrase names the kinds it stands for, so a kind no phrase holds fails
    the table's gate (``connections_reference``). A phrase with none is
    something no adapter declares a kind for.
    """

    # What the provider is called, where it has no connection to name it.
    name: str = ""
    reads: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    changes: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
