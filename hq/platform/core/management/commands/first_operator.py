"""HQ's first operator, made by ``hq-host install`` (controller/host/newhost.go).

The account comes on stdin as ``{"name": ..., "password": ...}``, never as an
argument or a variable, which every process on the host can read. The answer
is one line of JSON: ``needed``, whether HQ still has no operator, and
``refused``, why it did not take the account it was given. With nothing on
stdin it only says whether one is needed. Once HQ has an operator it makes
none, so a shell in the container gains no account by it.
"""

import json
import sys
from typing import override

from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from pydantic import BaseModel, ConfigDict, ValidationError as InvalidAccount

from hq.platform.application import roles


class Account(BaseModel):
    """The account to make, closed and strict, its password never in an error."""

    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    name: str
    password: str


def make(account: Account) -> list[str]:
    """Why HQ does not take ``account``, or nothing once it is HQ's operator."""

    User = get_user_model()
    user = User(username=account.name)
    refused: list[str] = []
    for check in (lambda: user.full_clean(exclude=["password"]), lambda: validate_password(account.password, user)):
        try:
            check()
        except ValidationError as exc:
            refused += exc.messages
    if not refused:
        User.objects.create_superuser(username=account.name, password=account.password)
    return refused


class Command(BaseCommand):
    help = "Make HQ's first operator from the JSON account on stdin, or say whether HQ needs one."

    @override
    def handle(self, *args, **options):
        sent = sys.stdin.read()
        refused: list[str] = []
        with transaction.atomic():
            if sent.strip() and not roles.has_operator():
                try:
                    account = Account.model_validate_json(sent)
                except InvalidAccount:
                    raise CommandError("The account is not a name and a password.") from None
                refused = make(account)
            needed = not roles.has_operator()
        self.stdout.write(json.dumps({"needed": needed, "refused": refused}))
