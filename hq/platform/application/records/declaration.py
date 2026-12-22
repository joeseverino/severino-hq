"""The declaration of a plain record domain, which a host section names as its ``records``."""

from dataclasses import dataclass

from ..labels import capfirst
from ..record_errors import Sentence, worded


@dataclass(frozen=True, slots=True)
class Records:
    """A plain record domain: one model created, changed and deleted by command.

    Declared once, it yields the capabilities, permissions, deletion, health
    count and form (``writes.RecordFormMixin``). References are
    ``module:attribute`` strings so it stays importable from settings.
    """

    # Names the commands: "expense" gives expense.create, expense.delete.
    noun: Sentence
    # The readable resource the commands act on. Also names the permissions:
    # "expenses" gives write_expenses and delete_expenses.
    resource: str
    model: str
    # A key of ``integration_specs.TARGET_KINDS``, and the model field it names.
    target: str
    lookup: str
    command: str
    # Creates when given no target, updates when given one.
    save: str
    create: bool = True
    # What a person calls one record, where the noun reads wrong.
    title: Sentence = worded("")
    # Given the record about to go, returns what to run once the delete commits.
    on_delete: str = ""
    # The records any reader may count; every row when empty.
    visible: str = ""
    # (verb, summary, label) where the derived label says less than the
    # command does: a summary it has none of, or a label in place of the
    # derived one; an empty one keeps the derived.
    wording: tuple[tuple[str, str, str], ...] = ()
    # (verb, variant, words): a mode a page offers its command in (``CapabilitySpec.variants``).
    variants: tuple[tuple[str, str, str], ...] = ()
    # The field naming the GitHub repository a record is, which joins it to
    # what HQ reads of that repository (``domains.by_repository``).
    repository: str = ""

    @property
    def called(self) -> str:
        """What a sentence calls one record as it opens: "Content item", "Expense"."""

        return capfirst(self.title or self.noun)

    @property
    def write(self) -> str:
        return f"write_{self.resource}"

    @property
    def delete(self) -> str:
        return f"delete_{self.resource}"
