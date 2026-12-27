from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, API_RECORD, BUILT_IN_POLICY, ROLE_CLAIMS
from hq.platform.core.testing import declare

from ....findings.steps import Do
from .. import Example, Examples, Raised, Says
from .controller import HQ_API

POCKET_ID_KEY = "k3yHQs1gnsW1thN0wExampleThumbprint0123456789"
POCKET_ID_OTHER = "0ldK3yLeftRegisteredExampleThumbprint012345"


def pocket_id_read(
    *,
    held: bool,
    keys: tuple[str, ...] = (POCKET_ID_KEY,),
    replay: bool = True,
    missing=(),
    sign_in_secrets=(),
    raises=(),
) -> Example:
    """HQ's API declared, its last apply having read the manager client
    pinning ``keys`` with Replay protection as ``replay`` says, the sign-in
    client holding ``sign_in_secrets``, and the default policy leaving
    ``missing`` out of access tokens; ``held`` says whether an apply read each
    of them right before."""

    def given() -> None:
        declare(
            API_RECORD,
            API_KIND,
            HQ_API,
            status={
                "registered": True,
                "key_id": POCKET_ID_KEY,
                "read": True,
                "manager_client": {
                    "client": "severino-hq-manager",
                    "found": True,
                    "keys": list(keys),
                    "replay": replay,
                    "held_keys": [POCKET_ID_KEY] if held else [],
                    "held_replay": held,
                    "held_alone": True,
                },
                "sign_in_client": {
                    "client": "example-sign-in",
                    "found": True,
                    "secrets": list(sign_in_secrets),
                    "held_alone": held,
                },
                "policy": {"name": BUILT_IN_POLICY, "missing": list(missing), "held": held},
            },
        )

    return Example(given=given, raises=raises)


def pocket_id_says(*lines: Says) -> tuple[Says, ...]:
    return lines


EXAMPLES = (
    Examples(
        "pocket-id-drifted",
        fires=(
            pocket_id_read(
                held=True,
                keys=(POCKET_ID_KEY, POCKET_ID_OTHER),
                replay=False,
                missing=ROLE_CLAIMS,
                raises=pocket_id_says(
                    "HQ's manager client: Pocket ID takes a key HQ does not sign with, where it took HQ's key alone "
                    "before",
                    "HQ's manager client: Replay protection is off, where it was on before",
                    "Pocket ID's default claim-mapping policy: Agents' access tokens lack the claims their role is "
                    "read from, which they carried before",
                ),
            ),
            # Pocket ID lists a secret it carried over from before it kept
            # each one's first characters by the day it was made alone.
            pocket_id_read(
                held=True,
                sign_in_secrets=({"prefix": "", "created": "2025-03-04T15:30:00Z"}, {"prefix": "7Fq2"}),
                raises=pocket_id_says(
                    Raised(
                        "HQ's sign-in client: Holds secrets HQ does not use, where it held none before",
                        steps=(
                            Do(
                                "On the client's Credentials tab, under Client secrets, delete the secret created on "
                                "this day.",
                                value="Mar\xa04,\xa02025",
                                label="Delete secret",
                            ),
                            Do(
                                "On the client's Credentials tab, under Client secrets, delete the secret that starts "
                                "with this.",
                                value="7Fq2",
                                label="Delete secret",
                            ),
                        ),
                    ),
                ),
            ),
        ),
        quiet=(
            # Never read right: a setup step, never a finding.
            pocket_id_read(held=False, keys=(POCKET_ID_KEY, POCKET_ID_OTHER), replay=False, missing=ROLE_CLAIMS),
            # Right now.
            pocket_id_read(held=True),
        ),
    ),
)
