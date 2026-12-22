"""The form fields a page's own form draws: those that take files, each declaring
the largest it takes, which the page holds before sending and HQ holds the proxy
in front of it to, and a command's own fields, for a form beside another."""

from hq.platform.application.command_forms import command_fields
from hq.platform.application.forms import FileField, MultipleFileField, MultipleFileInput

__all__ = ["FileField", "MultipleFileField", "MultipleFileInput", "command_fields"]
