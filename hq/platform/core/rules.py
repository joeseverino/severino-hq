"""A model's rules, declared once on it, in the words a person reads.

The database refuses a row that breaks one, whatever wrote the row, and
``full_clean`` says its message before the write. A ``Rule`` compares one row's
columns with each other or with constants, and says which field its message
belongs beside. A ``UniqueRule`` holds a row apart from every other. A rule
about other rows in any other way is a query.
"""

from collections.abc import Collection
from typing import Any, override

from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, models
from django.db.models.functions import Cast, Length, Trim
from django.db.models.lookups import GreaterThan

# The code a rule's refusal carries, so a refusal may say the rule's own
# message: declared here, it holds nothing a caller sent.
RULE = "rule"


class _Worded(models.BaseConstraint):
    """A constraint that says what it requires, in a message declared here."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        if not kwargs.get("violation_error_message"):
            raise ValueError("A rule says what it requires in violation_error_message.")
        kwargs.setdefault("violation_error_code", RULE)
        super().__init__(*args, **kwargs)

    @override
    def deconstruct(self) -> tuple[str, tuple[Any, ...], dict[str, Any]]:
        _path, args, kwargs = super().deconstruct()
        # Every rule's code, so no migration states it.
        if kwargs.get("violation_error_code") == RULE:
            del kwargs["violation_error_code"]
        # Named by its public home, so an extension's migration imports only hq_sdk.
        return f"hq_sdk.rules.{type(self).__name__}", tuple(args), kwargs


class UniqueRule(_Worded, models.UniqueConstraint):
    """A unique constraint that says its own words, about the row as a whole.
    One with no words of its own is Django's ``UniqueConstraint``."""


class Rule(_Worded, models.CheckConstraint):  # noqa: PLW1641 - unhashable, as Django's CheckConstraint is, since both compare by value
    """A check constraint whose violation is reported beside ``field``.

    ``pattern``, for a rule about one text column, is what a value matches when
    the row keeps the rule, so the command that writes the column refuses the
    rest (``stored_columns.stored_rules``).
    """

    condition: models.Q

    def __init__(self, *, condition: models.Q, field: str = "", pattern: str = "", **kwargs: Any) -> None:
        super().__init__(condition=condition, **kwargs)
        # ``Q.referenced_base_fields``, which finds the columns a rule compares, reads no list.
        if any(
            isinstance(value, list | tuple)
            and any(isinstance(item, list | tuple) or hasattr(item, "resolve_expression") for item in value)
            for value in condition.flatten()
        ):
            raise TypeError("A list a rule compares with holds plain values.")
        self.field = field
        self.pattern = pattern

    @override
    def validate(
        self,
        model: type[models.Model],
        instance: models.Model,
        exclude: Collection[str] | None = None,
        using: str = DEFAULT_DB_ALIAS,
    ) -> None:
        try:
            super().validate(model, instance, exclude=None if exclude is None else set(exclude), using=using)
        except ValidationError as error:
            # A form that does not carry the field shows the message on its own.
            if not self.field or (exclude and self.field in exclude):
                raise
            raise ValidationError({self.field: error.error_list}) from None

    @override
    def deconstruct(self) -> tuple[str, tuple[Any, ...], dict[str, Any]]:
        path, args, kwargs = super().deconstruct()
        if self.field:
            kwargs["field"] = self.field
        if self.pattern:
            kwargs["pattern"] = self.pattern
        return path, args, kwargs

    @override
    def __eq__(self, other: object) -> bool:
        if isinstance(other, Rule):
            return self.field == other.field and self.pattern == other.pattern and super().__eq__(other)
        return super().__eq__(other)


def one_of(field: str, choices: type[models.Choices], name: str, *, blank: bool = False) -> Rule:
    """The rule that ``field`` holds one of the values ``choices`` declares, or nothing where it may be ``blank``."""

    said = f"Must be one of: {', '.join(map(str, choices.values))}{', or blank' if blank else ''}."
    return Rule(
        condition=models.Q(**{f"{field}__in": [*choices.values, *([""] if blank else [])]}),
        name=name,
        violation_error_message=said,
        field=field,
    )


def has_text(field: str, name: str, message: str) -> Rule:
    """The rule that the text ``field`` holds a character besides spaces."""

    # Counted in bytes, since SQLite counts a text's characters only up to its first NUL.
    return Rule(
        condition=models.Q(GreaterThan(Length(Cast(Trim(field), models.BinaryField())), 0)),
        name=name,
        violation_error_message=message,
        field=field,
        pattern="[^ ]",
    )


def singleton(name: str) -> Rule:
    """The rule that a model holds one row, at primary key 1."""

    return Rule(
        condition=models.Q(id=1),
        name=name,
        violation_error_message="There is one of these, with id 1.",
    )
