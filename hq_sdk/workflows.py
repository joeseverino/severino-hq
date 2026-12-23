"""For what an extension offers on a page or a problem: a press of an HQ command, or a link to a page.

A ``Press`` names a command and what it is about, and HQ says who is offered it, in which words, and why
it is refused: a page draws one with ``hq_sdk.pages.PageAction.of``, a finding holds it in its ``steps``.
A link that only opens a page is ``read_link``'s, which gives it no effect or command of its own.
"""

from hq.platform.application.action_links import ActionLink, Press, read_link

__all__ = ["ActionLink", "Press", "read_link"]
