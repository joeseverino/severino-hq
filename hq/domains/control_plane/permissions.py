"""The permissions HQ asks an operator to grant, one table per provider.

Each member reads as the provider's own screen names it and carries the name
its API takes (``api``). Every field that names a permission is typed as one
of these tables, and the controller takes Tailscale's from the bridge contract
(``TailscaleScope``).
"""

from collections.abc import Collection
from enum import StrEnum
from typing import Any, Self


class Permission(StrEnum):
    """One permission, said as its provider's screen says it."""

    # How the provider's API names it: what a minting task asks for.
    api: str

    @classmethod
    def __get_pydantic_json_schema__(cls, schema: Any, handler: Any) -> dict[str, Any]:
        # A field of any provider's permission is its text: this base table
        # has no members of its own to list.
        said: dict[str, Any] = handler(schema) if cls.__members__ else {"type": "string"}
        return said

    @classmethod
    def _member(cls, shown: str, api: str) -> Self:
        member = str.__new__(cls, shown)
        member._value_ = shown
        member.api = api
        return member

    @staticmethod
    def reads(api: str) -> bool:
        """Whether what a credential is granted, by its API's name, only reads."""

        return True

    def held(self, granted: Collection[str]) -> bool:
        """Whether a credential granted ``granted``, by its API's names, holds it."""

        return self.api in granted

    @property
    def reading(self) -> Self | None:
        """What reads what this permission changes: itself where it only reads,
        else the read its provider includes in it, None where it has none."""

        if self.reads(self.api):
            return self
        return next((each for each in type(self) if each.reads(each.api) and each.held({self.api})), None)


class Cloudflare(Permission):
    """Cloudflare API token permissions, as the token editor at My Profile,
    API Tokens names them, each with the scope it is granted at.

    https://developers.cloudflare.com/fundamentals/api/reference/permissions/
    lists each group twice, under Dashboard and under API. ``api`` is the API
    tab's name, which the permission group listing answers and
    ``mint:cloudflare`` resolves.
    """

    # The group as Token Details and the token's page list it, and the level
    # (its policy's kind) it is granted at.
    group: str
    level: str

    def __new__(cls, name: str, level: str, api: str = "") -> Self:
        shown = f"{name} ({level}; API: {api})" if api else f"{name} ({level})"
        member = cls._member(shown, f"{api or name} ({level})")
        member.group, member.level = api or name, level
        return member

    def held(self, granted: Collection[str]) -> bool:
        """Whether a token granted ``granted`` (API names with their level)
        holds it: its own group, or for a Read the same group's Write at its
        level, which Cloudflare's Write groups include."""

        return self.api in granted or (
            self.group.endswith(" Read") and f"{self.group.removesuffix(' Read')} Write ({self.level})" in granted
        )

    @staticmethod
    def reads(api: str) -> bool:
        """Whether the group a token grants, as "<group> (<level>)", only reads."""

        return api.rpartition(" (")[0].endswith(" Read")

    ACCESS_APPS_AND_POLICIES_READ = "Access: Apps and Policies Read", "account"
    # Removing a name nothing answers at from an Access application: what
    # update an Access application accepts (x-api-token-group).
    ACCESS_APPS_AND_POLICIES_WRITE = "Access: Apps and Policies Write", "account"
    ACCESS_SERVICE_TOKENS_READ = "Access: Service Tokens Read", "account"
    ACCOUNT_ANALYTICS_READ = "Account Analytics Read", "account"
    ACCOUNT_SETTINGS_READ = "Account Settings Read", "account"
    TUNNEL_READ = "Cloudflare Tunnel Read", "account"
    D1_READ = "D1 Read", "account"
    D1_EDIT = "D1 Edit", "account", "D1 Write"
    # Reading the account's alert history: of the groups List History
    # accepts (x-api-token-group), the read-only one that opens neither
    # personal data nor the account's settings.
    NOTIFICATIONS_READ = "Notifications Read", "account"
    # What List Registrations needs
    # (https://developers.cloudflare.com/api/resources/registrar/subresources/registrations/methods/list/).
    # Neither the permissions reference nor that operation in Cloudflare's
    # OpenAPI spec (x-api-token-group) names a Registrar group, so this is the
    # name Token Details lists for a token granted it;
    # ``mint:cloudflare --list-groups`` prints the current one.
    REGISTRAR_DOMAINS_READ = "Registrar Domains Read", "account"
    # As R2's own token page (R2, Manage API tokens) names it, scoped to one
    # bucket there; the token editor's name for it is the API one.
    R2_OBJECT_READ = "Object Read only", "bucket", "Workers R2 Storage Bucket Item Read"
    R2_OBJECT_WRITE = "Object Read & Write", "bucket", "Workers R2 Storage Bucket Item Write"
    # Reading a Worker's deployments and its versions' tags: of the groups
    # both operations accept (x-api-token-group), the read-only one that
    # opens no live logs.
    WORKERS_SCRIPTS_READ = "Workers Scripts Read", "account"
    # Turning a Worker's workers.dev address and Preview URLs off: what Post
    # Worker subdomain accepts (x-api-token-group).
    WORKERS_SCRIPTS_WRITE = "Workers Scripts Write", "account"
    DNS_READ = "DNS Read", "zone"
    DNS_WRITE = "DNS Write", "zone"
    PAGE_RULES_READ = "Page Rules Read", "zone"
    SINGLE_REDIRECT_READ = "Single Redirect Read", "zone", "Dynamic URL Redirects Read"
    SSL_AND_CERTIFICATES_READ = "SSL and Certificates Read", "zone"
    ZONE_READ = "Zone Read", "zone"
    ZONE_SETTINGS_READ = "Zone Settings Read", "zone"
    # Setting a domain's encryption mode and minimum TLS version: what Edit
    # zone setting accepts (x-api-token-group of zone-settings-edit-single-setting).
    ZONE_SETTINGS_WRITE = "Zone Settings Write", "zone"
    # Reading the token's own policies: Token Details accepts it
    # (https://developers.cloudflare.com/api/resources/user/subresources/tokens/methods/get/),
    # a permission of the user that owns the token.
    API_TOKENS_READ = "API Tokens Read", "user"


# The access levels a GitHub App's permission dropdown offers, by the level
# its API and manifest name.
GITHUB_ACCESS = {"read": "Read-only", "write": "Read & write"}


class GitHub(Permission):
    """GitHub App permissions, as the App's settings page names each and its
    access level.

    Names: https://docs.github.com/en/rest/authentication/permissions-required-for-github-apps
    Levels: https://docs.github.com/en/apps/creating-github-apps/registering-a-github-app/registering-a-github-app
    ``api`` is the key ``deploy/github-apps.json`` and an installation token
    name, beside the screen's name where it is not that name in snake case.
    """

    def __new__(cls, name: str, level: str, key: str = "") -> Self:
        key = key or name.lower().replace(" ", "_")
        shown = f"{name}: {GITHUB_ACCESS[level]}"
        if key != name.lower().replace(" ", "_"):
            shown += f" (API: {key})"
        return cls._member(shown, f"{key}: {level}")

    def held(self, granted: Collection[str]) -> bool:
        """Whether a credential granted ``granted`` holds it: its own level, or a write's read."""

        return self.api in granted or f"{self.api.partition(': ')[0]}: write" in granted

    @staticmethod
    def reads(api: str) -> bool:
        """Whether a level a credential is granted only reads."""

        return api.endswith(": read")

    ACTIONS_READ = "Actions", "read"
    ACTIONS_WRITE = "Actions", "write"
    ADMINISTRATION_READ = "Administration", "read"
    CHECKS_READ = "Checks", "read"
    CHECKS_WRITE = "Checks", "write"
    CODE_SCANNING_ALERTS_READ = "Code scanning alerts", "read", "security_events"
    COMMIT_STATUSES_READ = "Commit statuses", "read", "statuses"
    COMMIT_STATUSES_WRITE = "Commit statuses", "write", "statuses"
    CONTENTS_READ = "Contents", "read"
    CONTENTS_WRITE = "Contents", "write"
    DEPENDABOT_ALERTS_READ = "Dependabot alerts", "read", "vulnerability_alerts"
    DEPLOYMENTS_READ = "Deployments", "read"
    DEPLOYMENTS_WRITE = "Deployments", "write"
    ISSUES_READ = "Issues", "read"
    ISSUES_WRITE = "Issues", "write"
    MERGE_QUEUES_READ = "Merge queues", "read"
    METADATA_READ = "Metadata", "read"
    PULL_REQUESTS_READ = "Pull requests", "read"
    PULL_REQUESTS_WRITE = "Pull requests", "write"
    SECRET_SCANNING_ALERTS_READ = "Secret scanning alerts", "read"
    VARIABLES_READ = "Variables", "read", "actions_variables"
    WORKFLOWS_WRITE = "Workflows", "write"


class Tailscale(Permission):
    """Tailscale trust credential scopes. The admin console's Trust
    credentials page offers each scope's Read option as its scope ID with a
    ``:read`` suffix and its Write option as the scope ID alone, so the screen
    and the API share one name.

    https://tailscale.com/kb/1623/trust-credentials#scopes, and for
    ``services:read`` the API reference, https://tailscale.com/api.
    """

    def __new__(cls, scope: str) -> Self:
        return cls._member(scope, scope)

    def held(self, granted: Collection[str]) -> bool:
        """Whether a credential granted ``granted`` holds it: its own scope or
        ``all``, or for a Read its scope's Write or ``all:read``, since the
        scopes table says a Write includes its Read."""

        if self.api in granted or "all" in granted:
            return True
        written = self.api.removesuffix(":read")
        return written != self.api and (written in granted or "all:read" in granted)

    @staticmethod
    def reads(api: str) -> bool:
        """Whether a scope a credential is granted only reads."""

        return api.endswith(":read")

    # What HQ changes: a device's key expiry, a device's routes, and the policy file.
    DEVICES_CORE = "devices:core"
    DEVICES_ROUTES = "devices:routes"
    POLICY_FILE = "policy_file"

    DEVICES_CORE_READ = "devices:core:read"
    DEVICES_POSTURE_ATTRIBUTES_READ = "devices:posture_attributes:read"
    DEVICES_ROUTES_READ = "devices:routes:read"
    DNS_READ = "dns:read"
    FEATURE_SETTINGS_READ = "feature_settings:read"
    NETWORKING_SETTINGS_READ = "networking_settings:read"
    POLICY_FILE_READ = "policy_file:read"
    SERVICES_READ = "services:read"
    USERS_READ = "users:read"


class Portainer(Permission):
    """What a Portainer API key's user is granted. The key acts as its user,
    who has to be an administrator: Portainer hides from anyone else each
    container it did not start itself.

    https://docs.portainer.io/admin/environments/environments#manage-access
    """

    def __new__(cls, shown: str) -> Self:
        return cls._member(shown, shown)

    ENVIRONMENT_ACCESS = "environment access"


class PocketID(Permission):
    """Scopes on Pocket ID's own API, as its admin screen lists them when a
    client is granted that API, and as a token request names them.

    https://github.com/pocket-id/pocket-id/blob/v3.0.0/backend/internal/authz/scope.go
    """

    def __new__(cls, scope: str) -> Self:
        return cls._member(scope, scope)

    APIS_READ = "apis:read"
    APIS_WRITE = "apis:write"
    CLAIM_MAPPING_POLICIES_READ = "claim-mapping-policies:read"
    CLIENTS_READ = "clients:read"
    CLIENTS_WRITE = "clients:write"
    CONFIG_READ = "config:read"
    GROUPS_READ = "groups:read"


class Forgejo(Permission):
    """Forgejo access token scopes, each at its read or its write level.

    https://forgejo.org/docs/latest/user/token-scope/
    """

    def __new__(cls, scope: str) -> Self:
        return cls._member(scope, scope)

    @staticmethod
    def reads(api: str) -> bool:
        return api.startswith("read:")

    def held(self, granted: Collection[str]) -> bool:
        """Whether a token granted ``granted`` holds it: its own scope, or for a read its write, which includes it."""

        return self.api in granted or self.api.replace("read:", "write:") in granted

    REPOSITORY_READ = "read:repository"
    REPOSITORY_WRITE = "write:repository"
