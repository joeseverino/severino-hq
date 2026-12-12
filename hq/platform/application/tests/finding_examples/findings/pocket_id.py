from hq.domains.control_plane.provider_adapters.pocket_id import API_KIND, API_RECORD, BUILT_IN_POLICY
from hq.platform.core.testing import declare

from .. import Example, Examples, Says

KEY = "k3yHQs1gnsW1thN0wExampleThumbprint0123456789"
OTHER = "0ldK3yLeftRegisteredExampleThumbprint012345"
ROLE_CLAIMS = ["groups", "email", "email_verified"]


def read(*, held: bool, keys: tuple[str, ...] = (KEY,), replay: bool = True, missing=(), raises=()) -> Example:
    """HQ's API declared, its last apply having read the manager client
    pinning ``keys`` with Replay protection as ``replay`` says, and the default
    policy leaving ``missing`` out of access tokens; ``held`` says whether an
    apply read each of them right before."""

    def given() -> None:
        declare(
            API_RECORD,
            API_KIND,
            {"issuer": "https://id.example.com", "resource": "https://hq.example.com/api", "permissions": {}},
            status={
                "registered": True,
                "key_id": KEY,
                "read": True,
                "manager_client": {
                    "client": "severino-hq-manager",
                    "found": True,
                    "keys": list(keys),
                    "replay": replay,
                    "held_keys": [KEY] if held else [],
                    "held_replay": held,
                    "held_alone": True,
                },
                "policy": {"name": BUILT_IN_POLICY, "missing": list(missing), "held": held},
            },
        )

    return Example(given=given, raises=raises)


def says(*lines: Says) -> tuple[Says, ...]:
    return lines


EXAMPLES = (
    Examples(
        "pocket-id-drifted",
        fires=(
            read(
                held=True,
                keys=(KEY, OTHER),
                replay=False,
                missing=ROLE_CLAIMS,
                raises=says(
                    "HQ's manager client: Pocket ID takes a key HQ does not sign with, where it took HQ's key alone "
                    "before",
                    "HQ's manager client: Replay protection is off, where it was on before",
                    "Pocket ID's default claim-mapping policy: Agents' access tokens lack the claims their role is "
                    "read from, which they carried before",
                ),
            ),
        ),
        quiet=(
            # Never read right: a setup step, never a finding.
            read(held=False, keys=(KEY, OTHER), replay=False, missing=ROLE_CLAIMS),
            # Right now.
            read(held=True),
        ),
    ),
)
