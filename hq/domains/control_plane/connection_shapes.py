"""The shapes a connection's credential arrives in, declared once.

A shape is the settings a vault item is projected into. The renderer's
registry (``hq/config/controller-connections.json``), the schema of the
connections document and the controller's typed settings are all emitted from
these (``bridge_registry``), so a setting's name, whether it is required and
whether it is secret are stated here and nowhere else.
"""

from typing import Annotated, Literal, get_args

from pydantic import Field

from hq.platform.application.command_fields import Names
from hq.platform.application.contracts import DOTTED_NAME

from .provider_spec import ConnectionShape, Setting, SharedValue

ACME: ConnectionShape = ConnectionShape(
    "acme",
    (
        Setting(
            "DIRECTORY_URL",
            label="website",
            holds="The authority's ACME directory, such as https://acme-v02.api.letsencrypt.org/directory.",
        ),
        Setting("EMAIL", label="email", holds="The address the authority writes to about the account."),
    ),
)
API_TOKEN: ConnectionShape = ConnectionShape(
    "api_token",
    (
        Setting("API_TOKEN", item_field="credential"),
        Setting("URL", label="website"),
    ),
)
# One repository on a git host of the owner's own, by a token to each use of it.
GIT_REPOSITORY: ConnectionShape = ConnectionShape(
    "git_repository",
    (
        Setting(
            "READ_TOKEN",
            label="read_token",
            concealed=True,
            holds="HQ's token that only reads, which a server is handed to fetch its files with.",
        ),
        Setting("REPOSITORY", label="repository", holds="The one repository, as OWNER/NAME."),
        Setting("URL", label="website"),
        Setting(
            "WRITE_TOKEN",
            label="write_token",
            concealed=True,
            holds="HQ's token that also writes, which no server is given.",
        ),
    ),
    reaches="Each token reaches the one repository alone.",
    manages="Needed to publish sites.",
    guide=("A git host of your own", "Forgejo.md", "3-connect-it-in-hq"),
)
GITHUB_APP: ConnectionShape = ConnectionShape(
    "github_app",
    (
        Setting("APP_ID", label="app_id", holds="The App ID its settings page gives, a number."),
        Setting(
            "CLIENT_SECRET",
            label="client_secret",
            optional=True,
            concealed=True,
            holds="A client secret from its settings page, which lets each person connect their GitHub account.",
        ),
        # The pipeline seals to it beside the operator's own identity
        # (tools/pipeline/seal-failure-logs.sh).
        Setting(
            "FAILURE_LOG_IDENTITY",
            label="failure_log_identity",
            optional=True,
            concealed=True,
            holds="The age identity that opens a failed run's sealed failure logs, and nothing else.",
        ),
        Setting(
            "SIGNING_KEY",
            label="signing_key",
            names_key=True,
            holds="The ID or title of the SSH key item holding the app's private key, never the key itself.",
        ),
    ),
    # HQ reads GitHub through one App, whatever its item's env_prefix.
    default_provider="github_app",
)
LOGIN: ConnectionShape = ConnectionShape(
    "login",
    (
        Setting("PASSWORD", item_field="password"),
        Setting("URL", url=0),
        Setting("USERNAME", item_field="username", holds="The user to sign in as."),
    ),
)
OAUTH_CLIENT: ConnectionShape = ConnectionShape(
    "oauth_client",
    (
        Setting("CLIENT_ID", item_field="username", holds="The OAuth client's ID."),
        Setting("CLIENT_SECRET", item_field="credential"),
    ),
)
# An S3-compatible bucket: the endpoint, the bucket, and an access key pair
# scoped to that bucket.
S3_BUCKET: ConnectionShape = ConnectionShape(
    "s3_bucket",
    (
        Setting("ACCESS_KEY_ID", item_field="username", holds="The access key's ID."),
        Setting("BUCKET", label="bucket", holds="The bucket's name."),
        Setting("SECRET_ACCESS_KEY", item_field="credential"),
        Setting("URL", label="website"),
    ),
    manages="Needed to copy backups.",
)
SERVICE_ACCOUNT: ConnectionShape = ConnectionShape(
    "service_account",
    (Setting("API_TOKEN", item_field="credential"),),
)
SSH_TRANSPORT: ConnectionShape = ConnectionShape(
    "ssh_transport",
    (
        Setting("HOST", label="host", holds="The machine's address, or a name the controller's machine resolves."),
        Setting(
            "HOST_KEY",
            label="host_key",
            holds="The machine's own public key, its type and then the key, as its /etc/ssh/ssh_host_ed25519_key.pub says.",
        ),
        Setting(
            "IDENTITY",
            label="identity",
            names_key=True,
            holds="The ID or title of the SSH key item to sign in with, never the key itself.",
        ),
        # A runner transport's ref is its identity's file name, so each of a
        # machine's logins is a transport of its own.
        Setting(
            "MACHINE",
            label="machine",
            optional=True,
            holds="For a playbook login: the machine it signs in to, by its name in HQ.",
        ),
        Setting("PORT", label="port", holds="The port its SSH answers on, such as 22."),
        Setting(
            "PROFILE",
            label="profile",
            optional=True,
            holds="For a playbook login: read, or the privilege its playbooks name.",
        ),
        Setting(
            "ROLE",
            label="role",
            optional=True,
            holds="What HQ does there: caddy on a server whose Caddy HQ manages, "
            "or runner for a login playbooks run through.",
        ),
        Setting(
            "USER",
            label="user",
            holds="The account to sign in as: hq-controller on a server HQ gives certificates and sites.",
        ),
    ),
    # A transport is a way in to a machine; what is read through it says so.
    default_provider="ssh",
    reaches="On a server HQ gives certificates or sites, only what publishing them takes. Full access anywhere else.",
    manages="Needed with the role caddy, else optional.",
    guide=("Connecting a Caddy server", "Deployment.md", "connecting-a-caddy-server"),
)

# A connection's name, as its vault item gives it and the renderer files it: a
# file name, since an SSH transport's ref names its identity's file. It names
# a connection, so a page says the connection's name in its place.
_REF = r"[a-zA-Z0-9][a-zA-Z0-9_.-]*"
ConnectionRef = Annotated[str, Field(max_length=160, pattern=rf"^{_REF}$"), Names("connections")]
# A declaration's connection, or blank where it may name none.
BlankOrConnectionRef = Annotated[str, Field(max_length=160, pattern=rf"^(?:{_REF})?$"), Names("connections")]
# The role of an SSH transport HQ's automation worker reaches a machine
# through. Its account takes a shell, so the controller never dials it.
RunnerRole = Literal["runner"]
# The profile of a runner transport whose login escalates to nothing: a
# procedure that names no privilege runs through it.
ReadProfile = Literal["read"]
READ_PROFILE: str = get_args(ReadProfile)[0]
# The connections document's one version, and the most bytes it may be.
ConnectionsVersion = Literal[2]
CONNECTIONS_VERSION: int = get_args(ConnectionsVersion)[0]
RegistryVersion = Literal[3]

SHARED = (
    SharedValue("ConnectionRef", ConnectionRef, "A connection's name: a file name in the renderer's directories."),
    SharedValue("RunnerRole", RunnerRole, "The role of an SSH transport the automation worker runs playbooks through."),
    SharedValue("ReadProfile", ReadProfile, "The privilege profile of a runner login that escalates to nothing."),
    SharedValue(
        "RunnerMachine",
        Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9.-]{0,252}$")],
        "The machine a playbook login signs in to, by its name in HQ.",
    ),
    SharedValue(
        "PrivilegeProfile",
        Annotated[str, Field(pattern=DOTTED_NAME.pattern)],
        "What a playbook login may do: read, or the privilege its playbooks name.",
    ),
    SharedValue("ConnectionsVersion", ConnectionsVersion, "The only connections document version either side accepts."),
    SharedValue(
        "ConnectionsDocument",
        Annotated[str, Field(max_length=1 << 20)],
        "The connections document as written: maxLength is the most bytes it may be.",
    ),
    SharedValue("RendererRegistryVersion", RegistryVersion, "The only renderer registry version the renderer reads."),
)
