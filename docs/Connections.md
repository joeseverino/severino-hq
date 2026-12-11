# Connections

What to create for each service HQ connects to, in the order to connect them,
and the 1Password item HQ reads it from. Written by `manage.py
connections_reference` from what HQ expects of each service; the Connections
page shows the same, for each one not yet connected. A test fails when this
file falls behind.

How a connection item works in general is in [Secrets](Secrets.md#connections).

## Cloudflare DNS

Your domains and their public DNS records.

A custom API token in the Cloudflare dashboard, under My Profile, API Tokens, limited to your zones. [Setup page](https://dash.cloudflare.com/profile/api-tokens)

Permissions, and no others:

- `DNS Write (zone)`
- `Zone Read (zone)`

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `cloudflare-dns` | Any name; how HQ refers to this connection. |
| `projection` | `api_token` | The shape HQ reads the item as. |
| `env_prefix` | `CLOUDFLARE_DNS` | Says which service it is for. |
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
| `connection_ref` | `portainer` | Any name; how HQ refers to this connection. |
| `projection` | `api_token` | The shape HQ reads the item as. |
| `env_prefix` | `PORTAINER` | Says which service it is for. |
| `credential` | the secret | The item's own credential field. |
| `website` | yours | A field labeled website. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## Tailscale

Your tailnet's devices, who may reach what, and its DNS.

An OAuth client in the Tailscale admin console, under Settings, Trust credentials. [Setup page](https://tailscale.com/kb/1215/oauth-clients)

Permissions, and no others:

- `devices:core:read`
- `devices:posture_attributes:read`
- `devices:routes:read`
- `dns:read`
- `feature_settings:read`
- `networking_settings:read`
- `policy_file:read`
- `services:read`
- `users:read`

Or have `mise run mint:tailscale` issue one with exactly these.

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `tailscale` | Any name; how HQ refers to this connection. |
| `projection` | `oauth_client` | The shape HQ reads the item as. |
| `env_prefix` | `TAILSCALE` | Says which service it is for. |
| `username` | yours | The item's own username field. |
| `credential` | the secret | The item's own credential field. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## Nginx Proxy Manager

Your proxy hosts, their certificates, and whom each one lets in.

A user in Nginx Proxy Manager, under Users, allowed to manage proxy hosts and certificates. [Setup page](https://nginxproxymanager.com/guide/)

This credential reaches the whole account, since Nginx Proxy Manager offers nothing narrower. Make one for HQ alone.

Store it as a Login item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `npm` | Any name; how HQ refers to this connection. |
| `projection` | `login` | The shape HQ reads the item as. |
| `env_prefix` | `NPM` | Says which service it is for. |
| `password` | the secret | The item's own password field. |
| `website` | yours | The item's website: the service's address. |
| `username` | yours | The item's own username field. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## Cloudflare API

Your site's visits and contact-form messages, its tunnels, Access apps and Workers.

A custom API token in the Cloudflare dashboard, under My Profile, API Tokens. [Setup page](https://dash.cloudflare.com/profile/api-tokens)

Permissions, and no others:

- `Access: Apps Read (account)`
- `Access: Policies Read (account)`
- `Access: Service Tokens Read (account)`
- `Account Analytics Read (account)`
- `Account Settings Read (account)`
- `Cloudflare Tunnel Read (account)`
- `D1 Edit (account; API: D1 Write)`
- `D1 Read (account)`
- `Notifications Read (account)`
- `Page Rules Read (zone)`
- `Registrar: Domains Read (account)`
- `SSL and Certificates Read (zone)`
- `Single Redirect Read (zone; API: Dynamic URL Redirects Read)`
- `Workers Scripts Read (account)`
- `Zone Read (zone)`
- `Zone Settings Read (zone)`

Or have `mise run mint:cloudflare` issue one with exactly these.

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `cloudflare-api` | Any name; how HQ refers to this connection. |
| `projection` | `api_token` | The shape HQ reads the item as. |
| `env_prefix` | `CLOUDFLARE_API` | Says which service it is for. |
| `credential` | the secret | The item's own credential field. |
| `website` | yours | A field labeled website. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## AdGuard Home

Your internal DNS records, and which devices look up what.

A login for AdGuard Home's web interface: the one made on first run, or another under users in AdGuardHome.yaml. [Setup page](https://github.com/AdguardTeam/AdGuardHome/wiki/Configuration)

This credential reaches the whole account, since AdGuard Home offers nothing narrower. Make one for HQ alone.

Store it as a Login item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `adguard` | Any name; how HQ refers to this connection. |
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
- `Packages: Read-only`
- `Pull requests: Read & write`
- `Pull requests: Read-only`
- `Secret scanning alerts: Read-only`
- `Variables: Read-only (API: actions_variables)`
- `Workflows: Read & write`

Store it as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `github-app` | Any name; how HQ refers to this connection. |
| `projection` | `github_app` | The shape HQ reads the item as. |
| `env_prefix` | `GITHUB_APP` | Says which service it is for. |
| `app_id` | yours | A field labeled app_id. |
| `failure_log_identity` | the secret | The age identity that opens a failed run's sealed failure logs, and nothing else. Optional. |
| `signing_key` | yours | The ID or title of the SSH key item holding the app's private key, never the key itself. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## SSH

Caddy routes and certificates on your machines, and which of their ports answer.

An SSH key made in 1Password, its public half in the machine's authorized_keys. [Setup page](https://developer.1password.com/docs/ssh/manage-keys/)

This credential reaches the whole account, since SSH offers nothing narrower. Make one for HQ alone.

Store it as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `ssh` | Any name; how HQ refers to this connection. |
| `projection` | `ssh_transport` | The shape HQ reads the item as. |
| `env_prefix` | `SSH` | Says which service it is for. |
| `host` | yours | A field labeled host. |
| `host_key` | yours | A field labeled host_key. |
| `identity` | yours | The ID or title of the SSH key item to sign in with, never the key itself. |
| `machine` | yours | The machine a runner transport reaches, by its name in HQ. Optional. |
| `port` | yours | A field labeled port. |
| `profile` | yours | The privilege profile a runner transport's login is: read, or a procedure's privilege. Optional. |
| `role` | yours | A field labeled role. Optional. |
| `user` | yours | A field labeled user. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## 1Password

Renewed certificates published to a vault, for machines that fetch their own.

A 1Password service account that can write only to the vault certificates are published to. HQ reads its own secrets through Connect, not this. [Setup page](https://developer.1password.com/docs/service-accounts/get-started/)

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `onepassword` | Any name; how HQ refers to this connection. |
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
| `connection_ref` | `acme` | Any name; how HQ refers to this connection. |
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
| `connection_ref` | `r2` | Any name; how HQ refers to this connection. |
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
| `connection_ref` | `cloudflare-events` | Any name; how HQ refers to this connection. |
| `projection` | `api_token` | The shape HQ reads the item as. |
| `env_prefix` | `CLOUDFLARE_EVENTS` | Says which service it is for. |
| `credential` | the secret | The item's own credential field. |
| `website` | yours | A field labeled website. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |

## Pocket ID

HQ's permissions in Pocket ID, kept in step with each release, and the agents granted them.

A confidential client of its own in Pocket ID, given these permissions As itself under Administration, APIs, Pocket ID, Clients. [Setup page](https://pocket-id.org/docs/api#use-oauth-for-a-service)

Permissions, and no others:

- `apis:read`
- `apis:write`
- `claim-mapping-policies:read`
- `clients:read`
- `groups:read`

Store it as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `pocket-id` | Any name; how HQ refers to this connection. |
| `projection` | `oauth_client` | The shape HQ reads the item as. |
| `env_prefix` | `POCKET_ID` | Says which service it is for. |
| `username` | yours | The item's own username field. |
| `credential` | the secret | The item's own credential field. |
| `manages` | `1` | Optional. Lets HQ make changes through it, not only read. |
