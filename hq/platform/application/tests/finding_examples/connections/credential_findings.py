from datetime import timedelta

from hq.domains.control_plane.credential_reads import credential_permissions
from hq.domains.control_plane.observations import OBSERVATIONS
from hq.domains.control_plane.provider_adapters.contracts import CREDENTIAL_REFUSAL
from hq.domains.control_plane.provider_adapters.github import granting
from hq.platform.core.testing import connection

from ....findings.steps import ByHand, Do, Why
from ....inventory import record_inventory
from ....tone import Tone
from .. import AT, Example, Examples, Raised, Says, on, stored

ALERTS = "cloudflare.alert"
TOKEN = "cloudflare.api_token"
READ = {ALERTS: ({"id": "example-alert", "account_id": "0123abcd"},)}
REFUSED = stored(reachable=False, refusal=CREDENTIAL_REFUSAL, error="Authentication error")
# Alerts read, and every other account reading refused: a token that works,
# missing what the others need. An older controller marked each refusal as
# the credential's.
SOME_REFUSED = READ | {
    kind: REFUSED for kind, spec in OBSERVATIONS.items() if spec.provider == "cloudflare_api" and kind != ALERTS
}
STORE = {"vault": "Example Vault", "item": "exampleitem01", "bootstrap": "op://Operator Vault/Cloudflare bootstrap"}


def connected(
    readings=READ, raises: tuple[Says, ...] = (), expires_in: int | None = None, store: dict[str, str] = STORE
) -> Example:
    """A Cloudflare connection whose token is kept in ``store``, by default an item HQ can mint into."""

    expires = {} if expires_in is None else {"expires_at": AT + timedelta(days=expires_in)}
    return Example(
        readings=readings,
        given=lambda: connection("cloudflare_api", "example-api", manages=True, store=store, **expires),
        raises=raises,
    )


def installed(*grants: dict[str, str], raises: tuple[Says, ...] = ()) -> Example:
    """A GitHub App, registered to example, installed once for each of
    ``grants``, on accounts example, other and so on, each granting what HQ
    asks of the App, with its grant over that; a permission it grants "" it lacks."""

    asked = granting(credential_permissions("github_app", manages=True))

    def given() -> None:
        connection("github_app", "example-app", manages=True)
        records = [
            {
                "connection_ref": "example-app",
                "installation": index,
                "account": account,
                "url": f"{INSTALLATIONS}/{index}",
                "permissions": {key: level for key, level in {**asked, **grant}.items() if level},
            }
            for index, (account, grant) in enumerate(zip(("example", "other"), grants, strict=False))
        ]
        app = {"connection_ref": "example-app", "app": "example-app", "owner": "example"}
        record_inventory(
            {"github.installation": {"ok": True, "records": records}, "github.webhook": {"ok": True, "records": [app]}}
        )

    return Example(given=given, raises=raises)


def held(*lacking: str) -> dict:
    """The Cloudflare token's own reading: every permission HQ asks of it but ``lacking``."""

    granted = [name.api for name in credential_permissions("cloudflare_api", manages=True) if name.api not in lacking]
    return READ | {TOKEN: ({"connection_ref": "example-api", "id": TOKEN_ID, "granted": granted},)}


TOKEN_ID = "0123456789abcdef0123456789abcdef"
# Its verification alone: Token Details refused it, so its grants were not read.
VERIFIED = READ | {TOKEN: ({"connection_ref": "example-api", "id": TOKEN_ID, "status": "active", "granted": None},)}
# A token holding all HQ asks, its grants as Token Details named them: one
# Access group for apps and policies, the registrar group without a colon, and
# reads HQ does not ask for; and the same token with Page Rules Write
# standing for its Read, a write HQ does not use.
GRANTS_ALL = READ | {
    TOKEN: (
        {
            "connection_ref": "example-api",
            "id": TOKEN_ID,
            "status": "active",
            "granted": [
                "API Tokens Read (user)",
                "Access: Apps and Policies Write (account)",
                "Access: Service Tokens Read (account)",
                "Account Analytics Read (account)",
                "Account Settings Read (account)",
                "Analytics Read (zone)",
                "Billing Read (account)",
                "Cloudflare Tunnel Read (account)",
                "D1 Read (account)",
                "D1 Write (account)",
                "DNS Read (zone)",
                "DNS Write (zone)",
                "Dynamic URL Redirects Read (zone)",
                "Notifications Read (account)",
                "Page Rules Read (zone)",
                "Pages Read (account)",
                "Registrar Domains Read (account)",
                "SSL and Certificates Read (zone)",
                "URL Scanner Read (account)",
                "Workers Scripts Write (account)",
                "Zone Read (zone)",
                "Zone Settings Write (zone)",
            ],
        },
    )
}
GRANTS_A_WRITE = READ | {
    TOKEN: (
        {
            **GRANTS_ALL[TOKEN][0],
            "granted": [
                *(name for name in GRANTS_ALL[TOKEN][0]["granted"] if name != "Page Rules Read (zone)"),
                "Page Rules Write (zone)",
            ],
        },
    )
}
BOOTSTRAP = "CLOUDFLARE_BOOTSTRAP_TOKEN='op://Operator Vault/Cloudflare bootstrap/credential' op run --"


# The step that adds what the token lacks to it, on the operator's Mac.
ADDS = ByHand(
    "Add permissions on your Mac",
    f"{BOOTSTRAP} mise run mint:cloudflare --manages --token {TOKEN_ID} --apply",
    Why.TOUCH_ID,
)


TOKENS = ("Open API Tokens", "https://dash.cloudflare.com/profile/api-tokens")
APP = "GitHub App"
INSTALLATIONS = "https://github.com/settings/installations"
ACCEPT = "the App's new permissions in its installation's settings on example."
GRANT = "Grant permissions"
TAILNET_STORE = {
    "vault": "Example Vault",
    "item": "exampleitem02",
    "bootstrap": "op://Operator Vault/Tailscale bootstrap",
}


def client(
    *lacking: str,
    beyond: tuple[str, ...] = (),
    tags: tuple[str, ...] = (),
    readings: dict | None = None,
    raises: tuple[Says, ...] = (),
    store: dict[str, str] = TAILNET_STORE,
) -> Example:
    """A Tailscale connection whose OAuth client's own key grants every scope
    HQ asks of it but ``lacking``, and ``beyond`` it, tagged ``tags``, beside
    ``readings`` taken through it."""

    scopes = [
        *(name.api for name in credential_permissions("tailscale", manages=True) if name.api not in lacking),
        *beyond,
    ]
    key = {"connection_ref": "example-tailnet", "id": "kExample1CNTRL", "key_type": "client", "scopes": scopes}
    return Example(
        readings={"tailscale.oauth_client": ({**key, "tags": list(tags)},), **(readings or {})},
        given=lambda: connection("tailscale", "example-tailnet", manages=True, store=store),
        raises=raises,
    )


# Every read through the tailnet's connection answered.
TAILNET_READ = {
    "tailscale.dns": ({"record": "dns"},),
    "tailscale.settings": ({"record": "settings"},),
    "tailscale.user": ({"id": "example-user"},),
    "tailscale.device": ({"name": "example-device", "key_expires": ""},),
    "tailscale.policy": ({"document": "{}"},),
}
# Its key's scopes as a credential that may not read them is answered: unread.
UNREAD_KEY = {
    "tailscale.oauth_client": ({"connection_ref": "example-tailnet", "id": "kExample1CNTRL", "scopes": None},)
}


# The client's replacement, minted on the operator's Mac, or made by hand.
BY_HAND_CLIENT = "Or by hand: An OAuth client in the Tailscale admin console, under Settings, Trust credentials"
MINT_CLIENT = (
    "TAILSCALE_BOOTSTRAP_CLIENT_ID='op://Operator Vault/Tailscale bootstrap/username' "
    "TAILSCALE_BOOTSTRAP_CLIENT_SECRET='op://Operator Vault/Tailscale bootstrap/credential' op run -- "
    "mise run mint:tailscale --manages --store 'op://Example Vault/exampleitem02/credential' "
    "--store-id 'op://Example Vault/exampleitem02/username'"
)

EXAMPLES = (
    Examples(
        "credential-missing-permissions",
        fires=(
            # Its own key lacks a write HQ makes, so a client is minted with the tag the one it replaces has.
            client(
                "devices:core",
                tags=("tag:example",),
                raises=(
                    Raised(
                        on("Tailscale", "Its token is missing 1 permission"),
                        evidence=(("Missing", "devices:core"),),
                        steps=(
                            ByHand(
                                "Make a new token on your Mac",
                                f"{MINT_CLIENT} --tag tag:example",
                                Why.TOUCH_ID,
                                notes=(f"{BY_HAND_CLIENT}, adding devices:core.",),
                            ),
                        ),
                    ),
                ),
            ),
            # Kept in an item naming no bootstrap, replacing a client HQ read no tag on: each is set
            # before the command, which then runs as shown.
            client(
                "devices:core",
                store={"vault": "Example Vault", "item": "exampleitem02"},
                raises=(
                    Raised(
                        on("Tailscale", "Its token is missing 1 permission"),
                        steps=(
                            Do(
                                "Set TAILSCALE_BOOTSTRAP_CLIENT_ID and TAILSCALE_BOOTSTRAP_CLIENT_SECRET to the "
                                "credential that makes this one, or add a bootstrap field to the connection's "
                                "1Password item with the 1Password reference of the item that holds them.",
                                label="Set bootstrap",
                            ),
                            Do(
                                "Set TAILSCALE_TAG to the tag the devices it adds take, such as tag:server.",
                                label="Set tag",
                            ),
                            ByHand(
                                "Make a new token on your Mac",
                                "mise run mint:tailscale --manages --store 'op://Example Vault/exampleitem02/credential' "
                                "--store-id 'op://Example Vault/exampleitem02/username' --tag \"$TAILSCALE_TAG\"",
                                Why.TOUCH_ID,
                                notes=(f"{BY_HAND_CLIENT}, adding devices:core.",),
                            ),
                        ),
                    ),
                ),
            ),
            # A write it holds that HQ does not use, taken back from the token it has by the command.
            connected(
                GRANTS_A_WRITE,
                raises=(
                    Raised(
                        on("Cloudflare API", "Its token holds 1 write HQ does not use"),
                        evidence=(("Not used", "Page Rules Write (zone)"),),
                        steps=(
                            ByHand(
                                "Remove unused writes on your Mac",
                                f"{BOOTSTRAP} mise run mint:cloudflare --manages --token {TOKEN_ID} --apply",
                                Why.TOUCH_ID,
                            ),
                        ),
                    ),
                ),
            ),
            # Kept in an item naming no bootstrap, so the token's page takes it back.
            connected(
                GRANTS_A_WRITE,
                store={"vault": "Example Vault", "item": "exampleitem01"},
                raises=(
                    Raised(
                        on("Cloudflare API", "Its token holds 1 write HQ does not use"),
                        steps=(
                            Do(
                                "On the token under My Profile, API Tokens, remove Page Rules Write from a Zone policy, then save.",
                                label="Remove unused writes",
                            ),
                        ),
                        primary=TOKENS,
                    ),
                ),
            ),
            # A write scope HQ does not use: a client is minted with only what HQ uses.
            client(
                beyond=("auth_keys",),
                tags=("tag:example",),
                raises=(
                    Raised(
                        on("Tailscale", "Its token holds 1 write HQ does not use"),
                        evidence=(("Not used", "auth_keys"),),
                        steps=(
                            ByHand(
                                "Make a new token on your Mac",
                                f"{MINT_CLIENT} --tag tag:example",
                                Why.TOUCH_ID,
                                notes=(f"{BY_HAND_CLIENT}.",),
                            ),
                        ),
                    ),
                ),
            ),
            connected(SOME_REFUSED, raises=(on("Cloudflare API", "Its token is missing 11 permissions"),)),
            # Its own policies lack a write HQ asks for, added to the token it has by the command.
            connected(
                held("D1 Write (account)"),
                raises=(
                    Raised(
                        on("Cloudflare API", "Its token is missing 1 permission"),
                        evidence=(("Missing", "D1 Edit (account; API: D1 Write)"),),
                        steps=(ADDS,),
                    ),
                ),
            ),
            # Kept in an item naming no bootstrap, so the task could not run: the token's page grants it.
            connected(
                held("DNS Write (zone)"),
                store={"vault": "Example Vault", "item": "exampleitem01"},
                raises=(
                    Raised(
                        on("Cloudflare API", "Its token is missing 1 permission"),
                        steps=(
                            Do(
                                "On the token under My Profile, API Tokens, add DNS Write in a Zone policy, then save.",
                                label=GRANT,
                            ),
                        ),
                        primary=TOKENS,
                    ),
                ),
            ),
            # Its verification alone was read, which proves only that it cannot read its own policies.
            connected(
                VERIFIED,
                raises=(
                    Raised(
                        on("Cloudflare API", "Its token is missing 1 permission"),
                        evidence=(("Missing", "API Tokens Read (user)"),),
                        steps=(ADDS,),
                    ),
                ),
            ),
            # Its reading was refused whole, so HQ has no id and points at the token's page.
            connected(
                READ | {TOKEN: REFUSED},
                raises=(
                    Raised(
                        on("Cloudflare API", "Its token is missing 1 permission"),
                        steps=(
                            Do(
                                "On the token under My Profile, API Tokens, add API Tokens Read in a User policy, then save.",
                                label=GRANT,
                            ),
                        ),
                        primary=TOKENS,
                    ),
                ),
            ),
            # The App's registration holds it, as the other installation shows,
            # and the example account's owner has not accepted it.
            installed(
                {"security_events": ""},
                {},
                raises=(
                    Raised(
                        on(APP, "Its token is missing 1 permission"),
                        steps=(Do(f"Accept {ACCEPT}", label=GRANT),),
                        primary=("Open the installation's settings", f"{INSTALLATIONS}/0"),
                    ),
                ),
            ),
            # No installation grants it, so the App's registration lacks it.
            installed(
                {"deployments": "read"},
                raises=(
                    Raised(
                        on(APP, "Its token is missing 1 permission"),
                        evidence=(("Missing", "Deployments: Read & write"),),
                        steps=(
                            Do(
                                f"Give the App Deployments: Read & write under Permissions and events in its settings, then accept {ACCEPT}",
                                label=GRANT,
                            ),
                        ),
                        primary=("Open the App's settings", "https://github.com/settings/apps/example-app"),
                    ),
                ),
            ),
        ),
        # Refused outright is a credential refused, said by connection-not-answering.
        quiet=(
            connected(),
            connected(held()),
            connected(GRANTS_ALL),
            connected({ALERTS: REFUSED}),
            installed({"administration": "write"}),
            # Its key grants every scope HQ reads and writes with, and reads beyond them.
            client(beyond=("logs:network:read", "all:read")),
            # Its key lists only the writes, and every read it lacks is proven held by answering.
            client(
                *(name.api for name in credential_permissions("tailscale", manages=True) if name.api.endswith(":read")),
                readings=TAILNET_READ,
            ),
            # Its key's scopes were not read, and every read answered.
            Example(
                readings=TAILNET_READ | UNREAD_KEY,
                given=lambda: connection("tailscale", "example-tailnet", manages=True, store=TAILNET_STORE),
            ),
        ),
        # The key's own list lacks the scope, which only a read that answered disproves.
        unread=frozenset({"tailscale.policy", "tailscale.settings", "tailscale.user"}),
    ),
    Examples(
        "credential-expiring",
        fires=(
            connected(expires_in=10, raises=(on("Cloudflare API", "Its token expires in 10\xa0days"),)),
            connected(
                expires_in=-1,
                raises=(Raised(on("Cloudflare API", "Its token expired yesterday"), severity=Tone.SERIOUS),),
            ),
            # Its machine keeps it, so no item is minted into: it is made by hand and connected again there.
            connected(
                expires_in=10,
                store={},
                raises=(
                    Raised(
                        on("Cloudflare API", "Its token expires in 10\xa0days"),
                        steps=(
                            Do(
                                "A custom API token in the Cloudflare dashboard, under My Profile, API Tokens.",
                                label="Make a new token",
                            ),
                            ByHand(
                                "Connect it again on HQ's machine",
                                "sudo hq-host connect cloudflare_api connection_ref=example-api",
                                Why.SUDO,
                            ),
                        ),
                    ),
                ),
            ),
        ),
        quiet=(connected(), connected(expires_in=60)),
    ),
)
