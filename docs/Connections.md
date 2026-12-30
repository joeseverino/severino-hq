# Connections

What to create for each service HQ connects to, in the order to connect them,
and how to give HQ its credential. Written by `manage.py connections_reference`
from what HQ expects of each service; the Connections page shows the same, for
each one not yet connected. A test fails when this file falls behind.

A host keeps its connections itself, given to it by one command run there, or
reads them from a 1Password vault where its `host.json` names `connect`. How
each works is in [Secrets](Secrets.md#connections).

Some permissions serve only one of HQ's optional sections, named beside them.
HQ asks for each while that section is enabled.

## Cloudflare API

Your domains and their public DNS records, tunnels, Access apps and Workers, and your site's visits and contact-form messages.

A custom API token in the Cloudflare dashboard, under My Profile, API Tokens. [Setup page](https://dash.cloudflare.com/profile/api-tokens)

Give it these permissions, and no others.

Only to read:

- `API Tokens Read (user)`
- `Access: Service Tokens Read (account)`
- `Account Analytics Read (account)`
- `Account Settings Read (account)`
- `Cloudflare Tunnel Read (account)`
- `Notifications Read (account)`
- `Page Rules Read (zone)`
- `Registrar Domains Read (account)`
- `SSL and Certificates Read (zone)`
- `Single Redirect Read (zone; API: Dynamic URL Redirects Read)`
- `Zone Read (zone)`

To make changes, with manages on (without it, the read level of each that has one):

- `Access: Apps and Policies Write (account)`
- `D1 Edit (account; API: D1 Write)` for Web; without it, `D1 Read (account)`
- `DNS Write (zone)`
- `Workers Scripts Write (account)`
- `Zone Settings Write (zone)`

Kept by the host:

```sh
sudo hq-host connect cloudflare_api
```

| Setting | What it is |
| --- | --- |
| `api_token` | Asked for, and not shown. |
| `connection_ref` | Optional. Its name in HQ, cloudflare_api when not given. A second connection needs a name of its own. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `cloudflare-api` | Unique among connections. |
| `provider` | `cloudflare_api` |  |
| `credential` | the secret |  |
| `website` | `https://api.cloudflare.com/client/v4` |  |
| `manages` | `1` | Optional. Lets HQ make changes. |

`mise run mint:cloudflare` issues one to read into that item, and with `--manages` one that also makes changes.

## Portainer

Every container on your machines, with its image, stack, volumes and networks.

An access token in Portainer, under My account, Access tokens. [Setup page](https://docs.portainer.io/api/access)

Reaches the whole account.

Kept by the host:

```sh
sudo hq-host connect portainer url='URL'
```

| Setting | What it is |
| --- | --- |
| `api_token` | Asked for, and not shown. |
| `url` | The service's address. |
| `connection_ref` | Optional. Its name in HQ, portainer when not given. A second connection needs a name of its own. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `portainer` | Unique among connections. |
| `provider` | `portainer` |  |
| `credential` | the secret |  |
| `website` | yours | The service's address. |
| `manages` | `1` | Optional. Lets HQ make changes. |

## SSH

Proxy hosts and certificates on your machines, and which of their ports answer.

An SSH key made for HQ alone, its public half in the machine's authorized_keys. [Setup page](https://man.openbsd.org/ssh-keygen)

On a server HQ gives certificates or sites, only what publishing them takes. Full access anywhere else.

[Connecting a Caddy server](Deployment.md#connecting-a-caddy-server)

Kept by the host:

```sh
sudo hq-host connect ssh host='HOST' host_key='HOST_KEY' port='PORT' user='USER' < KEY_FILE
```

| Setting | What it is |
| --- | --- |
| `host` | The machine's address, or a name the controller's machine resolves. |
| `host_key` | The machine's own public key, its type and then the key, as its /etc/ssh/ssh_host_ed25519_key.pub says. |
| `KEY_FILE` | The file holding the private key, which has no passphrase. |
| `machine` | The machine a runner transport reaches, by its name in HQ. Optional. |
| `port` | The port its SSH answers on, such as 22. |
| `profile` | The privilege profile a runner transport's login is: read, or a procedure's privilege. Optional. |
| `role` | What HQ does there: caddy on a server whose Caddy HQ manages, or runner for a login playbooks run through. Optional. |
| `user` | The account to sign in as: hq-controller on a server HQ gives certificates and sites. |
| `connection_ref` | Optional. Its name in HQ, ssh when not given. A second connection needs a name of its own. |
| `manages=yes` | Needed with the role caddy, else optional. Lets HQ make changes. |

In the 1Password vault, as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `ssh` | Unique among connections. |
| `provider` | `ssh` |  |
| `host` | yours | The machine's address, or a name the controller's machine resolves. |
| `host_key` | yours | The machine's own public key, its type and then the key, as its /etc/ssh/ssh_host_ed25519_key.pub says. |
| `identity` | yours | The ID or title of the SSH key item to sign in with, never the key itself. |
| `machine` | yours | The machine a runner transport reaches, by its name in HQ. Optional. |
| `port` | yours | The port its SSH answers on, such as 22. |
| `profile` | yours | The privilege profile a runner transport's login is: read, or a procedure's privilege. Optional. |
| `role` | yours | What HQ does there: caddy on a server whose Caddy HQ manages, or runner for a login playbooks run through. Optional. |
| `user` | yours | The account to sign in as: hq-controller on a server HQ gives certificates and sites. |
| `manages` | `1` | Needed with the role caddy, else optional. Lets HQ make changes. |

## Tailscale

Your tailnet's devices, who may reach what, and its DNS.

An OAuth client in the Tailscale admin console, under Settings, Trust credentials. [Setup page](https://tailscale.com/kb/1215/oauth-clients)

Give it these permissions, and no others.

Only to read:

- `devices:posture_attributes:read`
- `dns:read`
- `feature_settings:read`
- `networking_settings:read`
- `services:read`
- `users:read`

To make changes, with manages on (without it, the read level of each that has one):

- `devices:core`
- `devices:routes`
- `policy_file`

Kept by the host:

```sh
sudo hq-host connect tailscale client_id='CLIENT_ID'
```

| Setting | What it is |
| --- | --- |
| `client_id` |  |
| `client_secret` | Asked for, and not shown. |
| `connection_ref` | Optional. Its name in HQ, tailscale when not given. A second connection needs a name of its own. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `tailscale` | Unique among connections. |
| `provider` | `tailscale` |  |
| `username` | yours |  |
| `credential` | the secret |  |
| `manages` | `1` | Optional. Lets HQ make changes. |

`mise run mint:tailscale` issues one to read into that item, and with `--manages` one that also makes changes.

## AdGuard Home

Your internal DNS records, and which devices look up what.

A login for AdGuard Home's web interface: the one made on first run, or another under users in AdGuardHome.yaml. [Setup page](https://github.com/AdguardTeam/AdGuardHome/wiki/Configuration)

Reaches the whole account.

Kept by the host:

```sh
sudo hq-host connect adguard url='URL' username='USERNAME'
```

| Setting | What it is |
| --- | --- |
| `password` | Asked for, and not shown. |
| `url` | The service's address. |
| `username` |  |
| `connection_ref` | Optional. Its name in HQ, adguard when not given. A second connection needs a name of its own. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as a Login item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `adguard` | Unique among connections. |
| `provider` | `adguard` |  |
| `password` | the secret |  |
| `website` | yours | The service's address. |
| `username` | yours |  |
| `manages` | `1` | Optional. Lets HQ make changes. |

## GitHub App

HQ's deploys that need your approval, and repo rules on your repositories.

A GitHub App installed on your account. Its settings page gives its App ID and a private key to download. [Setup page](https://github.com/settings/apps/new)

Give it these permissions, and no others.

Only to read:

- `Actions: Read-only`
- `Administration: Read-only`
- `Code scanning alerts: Read-only (API: security_events)`
- `Dependabot alerts: Read-only (API: vulnerability_alerts)`
- `Metadata: Read-only`
- `Secret scanning alerts: Read-only`
- `Variables: Read-only (API: actions_variables)`

To make changes, with manages on (without it, the read level of each that has one):

- `Checks: Read & write`
- `Commit statuses: Read & write (API: statuses)`
- `Contents: Read & write`
- `Deployments: Read & write`
- `Issues: Read & write`
- `Pull requests: Read & write`
- `Workflows: Read & write`

Kept by the host:

```sh
sudo hq-host connect github_app app_id='APP_ID' < KEY_FILE
```

| Setting | What it is |
| --- | --- |
| `app_id` | The App ID its settings page gives, a number. |
| `client_secret` | A client secret from its settings page, which lets each person connect their GitHub account. Optional. Asked for when the command is run again without < KEY_FILE. |
| `failure_log_identity` | The age identity that opens a failed run's sealed failure logs, and nothing else. Optional. Asked for when the command is run again without < KEY_FILE. |
| `KEY_FILE` | The file holding the private key, which has no passphrase. |
| `connection_ref` | Optional. Its name in HQ, github_app when not given. A second connection needs a name of its own. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `github-app` | Unique among connections. |
| `provider` | `github_app` |  |
| `app_id` | yours | The App ID its settings page gives, a number. |
| `client_secret` | the secret | A client secret from its settings page, which lets each person connect their GitHub account. Optional. |
| `failure_log_identity` | the secret | The age identity that opens a failed run's sealed failure logs, and nothing else. Optional. |
| `signing_key` | yours | The ID or title of the SSH key item holding the app's private key, never the key itself. |
| `manages` | `1` | Optional. Lets HQ make changes. |

## 1Password

Renewed certificates published to a vault, for machines that fetch their own.

A 1Password service account that can write only to the vault HQ publishes certificates to. [Setup page](https://developer.1password.com/docs/service-accounts/get-started/)

Kept by the host:

```sh
sudo hq-host connect onepassword
```

| Setting | What it is |
| --- | --- |
| `api_token` | Asked for, and not shown. |
| `connection_ref` | Optional. Its name in HQ, onepassword when not given. A second connection needs a name of its own. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `onepassword` | Unique among connections. |
| `provider` | `onepassword` |  |
| `credential` | the secret |  |
| `manages` | `1` | Optional. Lets HQ make changes. |

## ACME certificate authority

Certificates for the names you serve, issued and renewed.

An account at an ACME certificate authority: its directory address and a contact email. [Setup page](https://letsencrypt.org/docs/client-options/)

Reaches the whole account.

Kept by the host:

```sh
sudo hq-host connect acme directory_url='DIRECTORY_URL' email='EMAIL'
```

| Setting | What it is |
| --- | --- |
| `directory_url` | The authority's ACME directory, such as https://acme-v02.api.letsencrypt.org/directory. |
| `email` | The address the authority writes to about the account. |
| `connection_ref` | Optional. Its name in HQ, acme when not given. A second connection needs a name of its own. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `acme` | Unique among connections. |
| `provider` | `acme` |  |
| `website` | yours | The authority's ACME directory, such as https://acme-v02.api.letsencrypt.org/directory. |
| `email` | yours | The address the authority writes to about the account. |
| `manages` | `1` | Optional. Lets HQ make changes. |

## Cloudflare R2 backups

An off-site copy of each nightly backup, which nothing can change or delete.

An R2 API token in the Cloudflare dashboard, under R2, Manage API tokens, on the backup bucket alone: its Access Key ID, Secret Access Key and the account's S3 endpoint. [Setup page](https://developers.cloudflare.com/r2/api/tokens/)

Give it these permissions, and no others.

To make changes, with manages on (without it, the read level of each that has one):

- `Object Read & Write (bucket; API: Workers R2 Storage Bucket Item Write)`

Kept by the host:

```sh
sudo hq-host connect r2 access_key_id='ACCESS_KEY_ID' bucket='BUCKET' url='URL'
```

| Setting | What it is |
| --- | --- |
| `access_key_id` |  |
| `bucket` | The bucket's name. |
| `secret_access_key` | Asked for, and not shown. |
| `url` | The account's S3 endpoint, https://ACCOUNT_ID.r2.cloudflarestorage.com, with no bucket. |
| `connection_ref` | Optional. Its name in HQ, r2 when not given. A second connection needs a name of its own. |
| `manages=yes` | Needed to copy backups. Lets HQ make changes. |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `r2` | Unique among connections. |
| `provider` | `r2` |  |
| `username` | yours |  |
| `bucket` | yours | The bucket's name. |
| `credential` | the secret |  |
| `website` | yours | The account's S3 endpoint, https://ACCOUNT_ID.r2.cloudflarestorage.com, with no bucket. |
| `manages` | `1` | Needed to copy backups. Lets HQ make changes. |

## Cloudflare inbound events

Your providers' events as they happen.

A random token, set as the inbound-events Worker's SOCKET_TOKEN secret by its deploy. [Setup page](https://developers.cloudflare.com/workers/configuration/secrets/)

Kept by the host:

```sh
sudo hq-host connect cloudflare_events url='URL'
```

| Setting | What it is |
| --- | --- |
| `api_token` | Asked for, and not shown. |
| `url` | The Worker's socket, wss://NAME/socket, by the name on your zone it answers on. |
| `connection_ref` | Optional. Its name in HQ, cloudflare_events when not given. A second connection needs a name of its own. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `cloudflare-events` | Unique among connections. |
| `provider` | `cloudflare_events` |  |
| `credential` | the secret |  |
| `website` | yours | The Worker's socket, wss://NAME/socket, by the name on your zone it answers on. |
| `manages` | `1` | Optional. Lets HQ make changes. |

## Forgejo

Your servers' sites, kept in a git repository on your own server.

A private repository and an account for HQ with two tokens. HQ's setup script makes them. [Setup page](https://forgejo.org/docs/v15.0/user/authentication/token-scope/)

Give it these permissions, and no others.

To make changes, with manages on (without it, the read level of each that has one):

- `write:repository`

Each token reaches the one repository alone.

[A git host of your own](Forgejo.md#3-connect-it-in-hq)

Kept by the host:

```sh
sudo hq-host connect forgejo repository='REPOSITORY' url='URL'
```

| Setting | What it is |
| --- | --- |
| `read_token` | HQ's token that only reads, which a server is handed to fetch its files with. Asked for, and not shown. |
| `repository` | The one repository, as OWNER/NAME. |
| `url` | Forgejo's own address, such as https://git.example.com. |
| `write_token` | HQ's token that also writes, which no server is given. Asked for, and not shown. |
| `connection_ref` | Optional. Its name in HQ, forgejo when not given. A second connection needs a name of its own. |
| `manages=yes` | Needed to publish sites. Lets HQ make changes. |

In the 1Password vault, as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `forgejo` | Unique among connections. |
| `provider` | `forgejo` |  |
| `read_token` | the secret | HQ's token that only reads, which a server is handed to fetch its files with. |
| `repository` | yours | The one repository, as OWNER/NAME. |
| `website` | yours | Forgejo's own address, such as https://git.example.com. |
| `write_token` | the secret | HQ's token that also writes, which no server is given. |
| `manages` | `1` | Needed to publish sites. Lets HQ make changes. |
