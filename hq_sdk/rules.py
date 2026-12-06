"""For a record's row rules: each a check constraint in the model's ``Meta.constraints``.

The database refuses a row that breaks one, whatever wrote it, and
``full_clean`` and the command that writes the column say its message beside
its field, so no service restates it. How: docs/Plugins.md, Row rules.
"""

from hq.platform.core.rules import Rule, has_text, one_of

__all__ = ["Rule", "has_text", "one_of"]
