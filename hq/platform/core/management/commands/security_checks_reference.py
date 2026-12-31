from pathlib import Path
from typing import override

from django.conf import settings

from hq.platform.core.management.derived import DerivedFileCommand
lazy from hq.platform.application.request.standard import REQUEST_STANDARD
lazy from hq.platform.application.security_checks import STANDARD

HEAD = """# Security checks

What HQ checks of its own install: what [every HQ](#every-hq) enforces, and
[the checks you choose](#the-checks-you-choose) to meet, each with what it
stops. Written by `mise run fix` from each check's declaration.

## Advanced security checks

Set `"SEVERINO_POSTURE": "advanced"` under `settings` in `host.json`
([Deployment](Deployment.md#configuration)), and each unmet check is listed in
Notifications with the step that meets it. HQ will not start on any other value.

## Which checks apply

A check names the tool it is about, and HQ judges an install by the tools it
has. A tool is here when HQ holds a connection of it, or when something on the
host answers for it, stopped or not.

| The install | What HQ says |
| --- | --- |
| does not have the tool | Nothing: it is not a check of this install, and no count includes it. |
| has the tool, and the reading is missing or failed | Not confirmed, whatever the setting. |
| has the tool and does not meet the check, `SEVERINO_POSTURE` unset | A plain fact, in no fault color and in no count of failures, for a check you choose or one only a tailnet makes possible. |
| sets `SEVERINO_POSTURE=advanced` | Every check, whatever the install runs, each unmet check a fault. |

A connection a report leaves out still counts until a person stops tracking it.
This decides what HQ says and never who it lets in.

## Every HQ

Every request is measured against these, at HQ's own step of its path:

"""

GUARANTEES = """
The deploy and the host enforce the rest, which no request can show:

| Guarantee | Stops | Enforced by |
| --- | --- | --- |
| Sign-in is required | an anonymous visitor | HQ's access rules |
| HQ trusts only the proxies it lists | a forged client address | the trusted-proxy list |
| HQ never holds a credential | a compromised web process leaking keys | the renderer and controller split |
| Where HQ reads a 1Password vault, its Connect server answers on loopback alone | a stolen Connect token used from anywhere | `hq-host` refuses any other address in `host.json` |
| Images are signed and pinned by digest | running a tampered build | the deploy's signature check |
| No extension is dropped by a release | a release silently removing a domain | the deploy refuses an undeclared drop |

## The checks you choose

The connection panel shows each one, met or not.

"""

TAIL = """
A check with no reading yet is shown as not read, never as met. A login, such
as AdGuard Home's, has no narrower form, so it meets the credentials check
with its full account access named.

Two more checks are shown on the connection panel alone, because they describe
one visit: whether the device's owner is the person signed in, and whether HQ's
own machine measured the link.
"""


def security_checks_doc() -> Path:
    return Path(settings.BASE_DIR) / "docs" / "Security-Checks.md"


def _table(checks) -> str:
    rows = "".join(f"| {check.label} | {check.why} | {check.mechanism} |\n" for check in checks)
    return f"| Check | Stops | Enforced by |\n| --- | --- | --- |\n{rows}"


def reference_markdown() -> str:
    """docs/Security-Checks.md, each table from the checks' declarations: those every
    request is measured against at HQ's own hop, and those an install chooses."""

    every = tuple(check for check in REQUEST_STANDARD if check.hop == "hq" and check not in STANDARD)
    return f"{HEAD}{_table(every)}{GUARANTEES}{_table(STANDARD)}{TAIL}"


class Command(DerivedFileCommand):
    help = "Write docs/Security-Checks.md from the checks' declarations, or --check it for drift."
    source = "the checks' declarations"

    @override
    def emitted(self) -> dict[Path, str]:
        return {security_checks_doc(): reference_markdown()}
