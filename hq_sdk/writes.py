"""Form views whose write is one capability, run through the runner.

``CommandFormPage`` is a record's create or edit page, its form derived from
the command its create sends. ``CapabilityFormMixin`` creates or updates, and
``CapabilityCommandMixin`` posts a command from a page that shows itself
again. ``CommandPress`` is a control's press of one command on a route with no
page of its own, answering as its ``Answer`` says. None can write but through
the runner, and what a write says next is its answer's ``message``.
"""

from hq.platform.core.writes import Answer, CapabilityCommandMixin, CapabilityFormMixin, CommandFormPage, CommandPress

__all__ = ["Answer", "CapabilityCommandMixin", "CapabilityFormMixin", "CommandFormPage", "CommandPress"]
