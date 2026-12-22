"""Synthetic command links for presentation tests."""

from hq.platform.application.action_links import revived
from hq.platform.application.effects import Effect


def example_command(name, label, effect, url, *, capability=None, **fields):
    """The link of an example command, as an answer carries it."""

    return revived(
        {
            "name": name,
            "label": label,
            "effect": Effect.REMOTE_WRITE if effect == "write" else effect,
            "url": url,
            "capability": capability or f"example.{name}",
            **fields,
        }
    )
