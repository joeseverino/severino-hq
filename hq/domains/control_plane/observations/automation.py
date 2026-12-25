"""Whether each login HQ's playbook worker plays as lets it in, as the worker found when it tried them.

The worker tries them itself because it alone holds their keys: no controller
pass is lent a runner transport's identity (``Pass.lends`` in
controller/host/controller.go), so this reading never moves into the
controller's probe. Which logins are tried is derived from the adopted
playbooks (``automation_logins``), and each is tried by its key alone, with
no command, shell or escalation, then closed.
"""

from datetime import timedelta
from typing import Literal, get_args

from pydantic import Field

from .contract import ObservationRecord, ObservationSpec, Stamp
from .join_keys import MachineName

LOGIN_KIND = "automation.login"

# What a machine did with the login: let it in, refused its key, or never
# answered, so the key was not judged.
LoginOutcome = Literal["reached", "refused", "unanswered"]
REACHED, REFUSED, UNANSWERED = get_args(LoginOutcome)
# OpenSSH's own words, cut to the bound a run's message has.
SAID_LIMIT = 500


class AutomationLoginRecord(ObservationRecord):
    """One login HQ's playbook worker plays as, tried from the worker's own
    machine by its key alone: the machine by its name in HQ, the privilege
    profile, the account and public key the login is, and what the machine
    did with it, in OpenSSH's words where it was not let in; the worker's
    connection it tried, where it holds one."""

    connection_ref: str
    machine: MachineName = Field(max_length=253)
    profile: str = Field(max_length=160)
    outcome: LoginOutcome
    user: str = Field(default="", max_length=32)
    key: str = Field(default="", max_length=2200)
    said: str = Field(default="", max_length=SAID_LIMIT)
    read_at: Stamp = None


_WORDS = {REACHED: "Lets it in", REFUSED: "Refuses its key", UNANSWERED: "Did not answer"}


def _title(record: AutomationLoginRecord) -> str:
    user, profile = record.user, record.profile
    return f"{user} ({profile})" if user else profile


OBSERVATIONS = (
    ObservationSpec(
        LOGIN_KIND,
        # Read through the worker's own SSH connection to the machine.
        "ssh",
        "Playbook logins",
        AutomationLoginRecord,
        title=_title,
        describe=lambda record: _WORDS.get(record.outcome, ""),
        relation="Logged in to by",
        read_by="runner",
        # While every machine lets its login in: until then, and once what
        # they rest on changes, they are tried sooner (``automation_logins.next_try``).
        every=timedelta(days=1),
    ),
)
