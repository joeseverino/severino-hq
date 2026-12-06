"""The roles a person holds, apart from what each grants (``roles``), so the
model that stores one imports nothing that reaches back to it."""

from django.db import models


class Role(models.TextChoices):
    # Declared lowest first: a person several groups name holds the last.
    VIEWER = "viewer", "Viewer"
    OPERATOR = "operator", "Operator"
