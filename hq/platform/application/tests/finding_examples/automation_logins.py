from contextlib import ExitStack
from types import SimpleNamespace
from unittest import mock

from hq.domains.control_plane.observations.automation import LOGIN_KIND
from hq.platform.core.testing import connection, declare

from ...findings.steps import Do
from ...freshness import stale_after
from ...machines import Machine
from ..test_app_update_approval import APPLY, applies
from . import NOW, Ago, Example, Examples, Raised, on

BOX = "example-box"
KEY = "ssh-ed25519 AAAAExampleRefusedLoginKey"
TITLE = "Apply app updates"


def login(outcome: str, **said: str) -> dict[str, str]:
    """The read login to example-box as the worker reports it."""

    return {
        "connection_ref": BOX,
        "machine": BOX,
        "profile": "read",
        "outcome": outcome,
        "user": "hq-runner",
        "key": KEY,
        **said,
    }


def logins(*records: dict[str, str], adopted: bool = True, connected: bool = False, raises=()) -> Example:
    """example-box, logged in to as the read profile by the adopted playbook
    that applies app updates unless not ``adopted``, with ``records`` read,
    and by HQ's own connection to it where ``connected``."""

    def given() -> ExitStack:
        declare(BOX, "machine", {"name": BOX, "addresses": ["192.0.2.10"]})
        if connected:
            connection("ssh", "example-ssh", endpoint="192.0.2.10:22")
        stack = ExitStack()
        registry = {APPLY: applies(hosts=(BOX,))} if adopted else {}
        reaches = SimpleNamespace(reaches=[{"machine": BOX, "profile": "read"}])
        for target, value in (
            ("automation_logins.operation_registry", registry),
            ("automation_logins.playbook_titles", {APPLY: TITLE}),
            ("playbook_reach.machine_catalog", (Machine(BOX),)),
            ("playbook_reach.scan_result", reaches),
        ):
            stack.enter_context(mock.patch(f"hq.platform.application.{target}", return_value=value))
        return stack

    return Example(readings={LOGIN_KIND: list(records)}, given=given, raises=raises)


REFUSED = login("refused", said="hq-runner@192.0.2.10: Permission denied (publickey).")

EXAMPLES = (
    Examples(
        "login-refused",
        fires=(
            logins(
                REFUSED,
                raises=(
                    Raised(
                        on(BOX, "Refuses the hq-runner login"),
                        evidence=(
                            ("Login", "hq-runner (read)"),
                            ("Blocks", TITLE),
                            ("Said", REFUSED["said"]),
                        ),
                        steps=(
                            Do(
                                f"Add this line to hq-runner's ~/.ssh/authorized_keys on {BOX}.",
                                value=KEY,
                                label="Add login key",
                            ),
                        ),
                    ),
                ),
            ),
            # The connection that logs in there stands refused for it, said beneath it.
            logins(
                REFUSED,
                connected=True,
                raises=(Raised(on(BOX, "Refuses the hq-runner login"), beneath=("SSH: Credential refused",)),),
            ),
        ),
        quiet=(
            logins(login("reached")),
            # No adopted playbook plays as the login any longer.
            logins(REFUSED, adopted=False),
            # A machine's login last tried too long ago, whenever another's was.
            logins(
                {**REFUSED, "read_at": Ago(stale_after(LOGIN_KIND))},
                login("reached") | {"machine": "example-other", "read_at": NOW},
            ),
        ),
    ),
)
