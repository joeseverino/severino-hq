# Connections

What to create for each service HQ connects to, in the order to connect them,
and the 1Password item HQ reads it from. Written by `manage.py
connections_reference` from what HQ expects of each service; the Connections
page shows the same, for each one not yet connected. A test fails when this
file falls behind.

How a connection item works in general is in [Secrets](Secrets.md#connections).

## Cloudflare API

Your domains and their public DNS records, your site's visits and contact-form messages, its tunnels, Access apps and Workers.

A custom API token in the Cloudflare dashboard, under My Profile, API Tokens. [Setup page](https://dash.cloudflare.com/profile/api-tokens)

Permissions, and no others:

- `API Tokens Read (user)`
- `Access: Apps and Policies Read (account)`
- `Access: Apps and Policies Write (account)`
- `Access: Service Tokens Read (account)`
- `Account Analytics Read (account)`
- `Account Settings Read (account)`
- `Cloudflare Tunnel Read (account)`
- `D1 Edit (account; API: D1 Write)`
- `D1 Read (account)`
- `DNS Write (zone)`
- `Notifications Read (account)`
- `Page Rules Read (zone)`
- `Registrar Domains Read (account)`
- `SSL and Certificates Read (zone)`
- `Single Redirect Read (zone; API: Dynamic URL Redirects Read)`
- `Workers Scripts Read (account)`
- `Workers Scripts Write (account)`
- `Zone Read (zone)`
- `Zone Settings Read (zone)`
- `Zone Settings Write (zone)`

Or have `mise run mint:cloudflare` issue one with exactly these.

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `cloudflare-api` | A name no other connection has; how HQ refers to this one. |
| `projection` | `api_token` | The shape HQ reads the item as. |
| `env_prefix` | `CLOUDFLARE_API` | Says which service it is for. |
| `credential` | the secret | The item's own credential field. |
| `website` | yours | A field labeled website. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## Portainer

Every container on your machines, with its image, stack, volumes and networks.

An access token in Portainer, under My account, Access tokens. [Setup page](https://docs.portainer.io/api/access)

This credential reaches the whole account, since Portainer offers nothing narrower. Make one for HQ alone.

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `portainer` | A name no other connection has; how HQ refers to this one. |
| `projection` | `api_token` | The shape HQ reads the item as. |
| `env_prefix` | `PORTAINER` | Says which service it is for. |
| `credential` | the secret | The item's own credential field. |
| `website` | yours | A field labeled website. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## Tailscale

Your tailnet's devices, who may reach what, and its DNS.

An OAuth client in the Tailscale admin console, under Settings, Trust credentials. [Setup page](https://tailscale.com/kb/1215/oauth-clients)

Permissions, and no others:

- `devices:core`
- `devices:core:read`
- `devices:posture_attributes:read`
- `devices:routes`
- `devices:routes:read`
- `dns:read`
- `feature_settings:read`
- `networking_settings:read`
- `policy_file`
- `policy_file:read`
- `services:read`
- `users:read`

Or have `mise run mint:tailscale` issue one with exactly these.

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `tailscale` | A name no other connection has; how HQ refers to this one. |
| `projection` | `oauth_client` | The shape HQ reads the item as. |
| `env_prefix` | `TAILSCALE` | Says which service it is for. |
| `username` | yours | The item's own username field. |
| `credential` | the secret | The item's own credential field. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## SSH

Proxy hosts and certificates on your machines, and which of their ports answer.

An SSH key made in 1Password for HQ alone, its public half in the machine's authorized_keys. A server HQ gives certificates or sites takes it as its forced-command line, never as a plain key. [Setup page](https://developer.1password.com/docs/ssh/manage-keys/)

On a server HQ gives certificates or sites, the login is held to the receiver's operations. Anywhere else it reaches the whole account, since SSH offers nothing narrower.

[Connecting a Caddy server](Deployment.md#connecting-a-caddy-server)

Store it as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `ssh` | A name no other connection has; how HQ refers to this one. |
| `projection` | `ssh_transport` | The shape HQ reads the item as. |
| `env_prefix` | `SSH` | Says which service it is for. |
| `host` | yours | The machine's address, or a name the controller's machine resolves. |
| `host_key` | yours | The machine's own public key, its type and then the key, as its /etc/ssh/ssh_host_ed25519_key.pub says. |
| `identity` | yours | The ID or title of the SSH key item to sign in with, never the key itself. |
| `machine` | yours | The machine a runner transport reaches, by its name in HQ. Optional. |
| `port` | yours | The port its SSH answers on, such as 22. |
| `profile` | yours | The privilege profile a runner transport's login is: read, or a procedure's privilege. Optional. |
| `role` | yours | What HQ does there: caddy on a server whose Caddy HQ manages, or runner for a login playbooks run through. Optional. |
| `user` | yours | The account to sign in as: hq-controller on a server HQ gives certificates and sites. |
| `manages` | `1` | Needed with the role caddy, else optional. Lets HQ make changes through it, not only read. |

## AdGuard Home

Your internal DNS records, and which devices look up what.

A login for AdGuard Home's web interface: the one made on first run, or another under users in AdGuardHome.yaml. [Setup page](https://github.com/AdguardTeam/AdGuardHome/wiki/Configuration)

This credential reaches the whole account, since AdGuard Home offers nothing narrower. Make one for HQ alone.

Store it as a Login item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `adguard` | A name no other connection has; how HQ refers to this one. |
| `projection` | `login` | The shape HQ reads the item as. |
| `env_prefix` | `ADGUARD` | Says which service it is for. |
| `password` | the secret | The item's own password field. |
| `website` | yours | The item's website: the service's address. |
| `username` | yours | The item's own username field. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## GitHub App

Repo rules on your repositories, and HQ's deploys waiting for your approval.

A GitHub App on your account; mise run wire-github-app records its ID, stores its key and points its webhook at the inbound-events Worker. [Setup page](https://github.com/settings/apps/new)

Permissions, and no others:

- `Actions: Read-only`
- `Administration: Read-only`
- `Checks: Read & write`
- `Checks: Read-only`
- `Code scanning alerts: Read-only (API: security_events)`
- `Commit statuses: Read & write (API: statuses)`
- `Commit statuses: Read-only (API: statuses)`
- `Contents: Read & write`
- `Contents: Read-only`
- `Dependabot alerts: Read-only (API: vulnerability_alerts)`
- `Deployments: Read & write`
- `Deployments: Read-only`
- `Issues: Read & write`
- `Issues: Read-only`
- `Metadata: Read-only`
- `Pull requests: Read & write`
- `Pull requests: Read-only`
- `Secret scanning alerts: Read-only`
- `Variables: Read-only (API: actions_variables)`
- `Workflows: Read & write`

Store it as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `github-app` | A name no other connection has; how HQ refers to this one. |
| `projection` | `github_app` | The shape HQ reads the item as. |
| `env_prefix` | `GITHUB_APP` | Says which service it is for. |
| `app_id` | yours | A field labeled app_id. |
| `failure_log_identity` | the secret | The age identity that opens a failed run's sealed failure logs, and nothing else. Optional. |
| `signing_key` | yours | The ID or title of the SSH key item holding the app's private key, never the key itself. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## 1Password

Renewed certificates published to a vault, for machines that fetch their own.

A 1Password service account that can write only to the vault certificates are published to. HQ reads its own secrets through Connect, not this. [Setup page](https://developer.1password.com/docs/service-accounts/get-started/)

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `onepassword` | A name no other connection has; how HQ refers to this one. |
| `projection` | `service_account` | The shape HQ reads the item as. |
| `env_prefix` | `ONEPASSWORD` | Says which service it is for. |
| `credential` | the secret | The item's own credential field. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## ACME certificate authority

Certificates for the names you serve, issued and renewed.

An account at an ACME certificate authority: its directory address and a contact email. [Setup page](https://letsencrypt.org/docs/client-options/)

This credential reaches the whole account, since ACME certificate authority offers nothing narrower. Make one for HQ alone.

Store it as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `acme` | A name no other connection has; how HQ refers to this one. |
| `projection` | `acme` | The shape HQ reads the item as. |
| `env_prefix` | `ACME` | Says which service it is for. |
| `website` | yours | A field labeled website. |
| `email` | yours | A field labeled email. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## Cloudflare R2 backups

An off-site copy of each nightly backup, in a bucket whose lock refuses overwrite and delete.

An R2 API token in the Cloudflare dashboard, under R2, Manage API tokens, with Object Read & Write on the backup bucket alone: its Access Key ID, Secret Access Key and the account's S3 endpoint. [Setup page](https://developers.cloudflare.com/r2/api/tokens/)

Permissions, and no others:

- `Object Read & Write (bucket; API: Workers R2 Storage Bucket Item Write)`

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `r2` | A name no other connection has; how HQ refers to this one. |
| `projection` | `s3_bucket` | The shape HQ reads the item as. |
| `env_prefix` | `R2` | Says which service it is for. |
| `username` | yours | The item's own username field. |
| `bucket` | yours | A field labeled bucket. |
| `credential` | the secret | The item's own credential field. |
| `website` | yours | A field labeled website. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## Cloudflare inbound events

Your providers' events as they happen, so what changed is read in seconds.

A random token, set as the inbound-events Worker's SOCKET_TOKEN secret by its deploy. [Setup page](https://developers.cloudflare.com/workers/configuration/secrets/)

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `cloudflare-events` | A name no other connection has; how HQ refers to this one. |
| `projection` | `api_token` | The shape HQ reads the item as. |
| `env_prefix` | `CLOUDFLARE_EVENTS` | Says which service it is for. |
| `credential` | the secret | The item's own credential field. |
| `website` | yours | A field labeled website. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |
