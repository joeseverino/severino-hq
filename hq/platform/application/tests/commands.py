"""The commands a page offers, as its Copy button gives them."""

from hq.platform.application.markup_testing import with_class


def commands_on(response) -> str:
    """Every command block's text, one per line."""

    return "\n".join(block.text for block in with_class(response, "operator-command"))
