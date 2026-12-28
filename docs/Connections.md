# Connections

What to create for each service HQ connects to, in the order to connect them,
and how to give HQ its credential. Written by `manage.py connections_reference`
from what HQ expects of each service; the Connections page shows the same, for
each one not yet connected. A test fails when this file falls behind.

A host keeps its connections itself, given to it by one command run there, or
reads them from a 1Password vault where its `host.json` names `connect`. How
each works is in [Secrets](Secrets.md#connections).

## Cloudflare API

Your domains and their public DNS records, your site's visits and contact-form messages, its tunnels, Access apps and Workers.

A custom API token in the Cloudflare dashboard, under My Profile, API Tokens. [Setup page](https://dash.cloudflare.com/profile/api-tokens)

Permissions, and no others:

- `API Tokens Read (user)`
- `Access: Apps and Policies Read (account)`
- `Access: Service Tokens Read (account)`
- `Account Analytics Read (account)`
- `Account Settings Read (account)`
- `Cloudflare Tunnel Read (account)`
- `D1 Read (account)`
- `DNS Read (zone)`
- `Notifications Read (account)`
- `Page Rules Read (zone)`
- `Registrar Domains Read (account)`
- `SSL and Certificates Read (zone)`
- `Single Redirect Read (zone; API: Dynamic URL Redirects Read)`
- `Workers Scripts Read (account)`
- `Zone Read (zone)`
- `Zone Settings Read (zone)`

Kept by the host:

```sh
sudo hq-host connect cloudflare_api
```

| Setting | What it is |
| --- | --- |
| `api_token` | Asked for, and not shown. |
| `manages=yes` | Optional. Lets HQ make changes. With it, the credential also needs Access: Apps and Policies Write (account), D1 Edit (account; API: D1 Write), DNS Write (zone), Workers Scripts Write (account) and Zone Settings Write (zone). |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `cloudflare-api` | Unique among connections. |
| `provider` | `cloudflare_api` |  |
| `credential` | the secret |  |
| `website` | `https://api.cloudflare.com/client/v4` |  |
| `manages` | `1` | Optional. Lets HQ make changes. With it, the credential also needs Access: Apps and Policies Write (account), D1 Edit (account; API: D1 Write), DNS Write (zone), Workers Scripts Write (account) and Zone Settings Write (zone). |

`mise run mint:cloudflare` issues one with exactly these permissions into that item.

## Portainer

Every container on your machines, with its image, stack, volumes and networks.

An access token in Portainer, under My account, Access tokens. [Setup page](https://docs.portainer.io/api/access)

Reaches the whole account.

Kept by the host:

```sh
sudo hq-host connect portainer url=URL
```

| Setting | What it is |
| --- | --- |
| `api_token` | Asked for, and not shown. |
| `url` | The service's address. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `portainer` | Unique among connections. |
| `provider` | `portainer` |  |
| `credential` | the secret |  |
| `website` | yours |  |
| `manages` | `1` | Optional. Lets HQ make changes. |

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

Kept by the host:

```sh
sudo hq-host connect tailscale client_id=CLIENT_ID
```

| Setting | What it is |
| --- | --- |
| `client_id` |  |
| `client_secret` | Asked for, and not shown. |
| `manages=yes` | Optional. Lets HQ make changes. With it, the credential also needs devices:core, devices:routes and policy_file. |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `tailscale` | Unique among connections. |
| `provider` | `tailscale` |  |
| `username` | yours |  |
| `credential` | the secret |  |
| `manages` | `1` | Optional. Lets HQ make changes. With it, the credential also needs devices:core, devices:routes and policy_file. |

`mise run mint:tailscale` issues one with exactly these permissions into that item.

## SSH

Proxy hosts and certificates on your machines, and which of their ports answer.

An SSH key made for HQ alone, its public half in the machine's authorized_keys. A server HQ gives certificates or sites takes it as its forced-command line, never as a plain key. [Setup page](https://man.openbsd.org/ssh-keygen)

On a server HQ gives certificates or sites, the login is held to the receiver's operations. Anywhere else it reaches the whole account, since SSH offers nothing narrower.

[Connecting a Caddy server](Deployment.md#connecting-a-caddy-server)

Kept by the host:

```sh
sudo hq-host connect ssh host=HOST host_key=HOST_KEY port=PORT user=USER < KEY_FILE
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

## AdGuard Home

Your internal DNS records, and which devices look up what.

A login for AdGuard Home's web interface: the one made on first run, or another under users in AdGuardHome.yaml. [Setup page](https://github.com/AdguardTeam/AdGuardHome/wiki/Configuration)

Reaches the whole account.

Kept by the host:

```sh
sudo hq-host connect adguard url=URL username=USERNAME
```

| Setting | What it is |
| --- | --- |
| `password` | Asked for, and not shown. |
| `url` | The service's address. |
| `username` |  |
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

Repo rules on your repositories, and HQ's deploys waiting for your approval.

A GitHub App on your account; mise run wire-github-app records its ID, stores its key and points its webhook at the inbound-events Worker. [Setup page](https://github.com/settings/apps/new)

Permissions, and no others:

- `Actions: Read-only`
- `Administration: Read-only`
- `Checks: Read-only`
- `Code scanning alerts: Read-only (API: security_events)`
- `Commit statuses: Read-only (API: statuses)`
- `Contents: Read-only`
- `Dependabot alerts: Read-only (API: vulnerability_alerts)`
- `Deployments: Read-only`
- `Issues: Read-only`
- `Metadata: Read-only`
- `Pull requests: Read-only`
- `Secret scanning alerts: Read-only`
- `Variables: Read-only (API: actions_variables)`

Kept by the host:

```sh
sudo hq-host connect github_app app_id=APP_ID < KEY_FILE
```

| Setting | What it is |
| --- | --- |
| `app_id` |  |
| `failure_log_identity` | The age identity that opens a failed run's sealed failure logs, and nothing else. Optional. Asked for when the command is run again without < KEY_FILE. |
| `KEY_FILE` | The file holding the private key, which has no passphrase. |
| `manages=yes` | Optional. Lets HQ make changes. With it, the credential also needs Checks: Read & write, Commit statuses: Read & write (API: statuses), Contents: Read & write, Deployments: Read & write, Issues: Read & write, Pull requests: Read & write and Workflows: Read & write. |

In the 1Password vault, as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `github-app` | Unique among connections. |
| `provider` | `github_app` |  |
| `app_id` | yours |  |
| `failure_log_identity` | the secret | The age identity that opens a failed run's sealed failure logs, and nothing else. Optional. |
| `signing_key` | yours | The ID or title of the SSH key item holding the app's private key, never the key itself. |
| `manages` | `1` | Optional. Lets HQ make changes. With it, the credential also needs Checks: Read & write, Commit statuses: Read & write (API: statuses), Contents: Read & write, Deployments: Read & write, Issues: Read & write, Pull requests: Read & write and Workflows: Read & write. |

## 1Password

Renewed certificates published to a vault, for machines that fetch their own.

A 1Password service account that can write only to the vault certificates are published to. HQ never reads its own credentials with it. [Setup page](https://developer.1password.com/docs/service-accounts/get-started/)

Kept by the host:

```sh
sudo hq-host connect onepassword
```

| Setting | What it is |
| --- | --- |
| `api_token` | Asked for, and not shown. |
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
sudo hq-host connect acme directory_url=DIRECTORY_URL email=EMAIL
```

| Setting | What it is |
| --- | --- |
| `directory_url` |  |
| `email` |  |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an item of any type:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `acme` | Unique among connections. |
| `provider` | `acme` |  |
| `website` | yours |  |
| `email` | yours |  |
| `manages` | `1` | Optional. Lets HQ make changes. |

## Cloudflare R2 backups

An off-site copy of each nightly backup, in a bucket whose lock refuses overwrite and delete.

An R2 API token in the Cloudflare dashboard, under R2, Manage API tokens, on the backup bucket alone: its Access Key ID, Secret Access Key and the account's S3 endpoint. [Setup page](https://developers.cloudflare.com/r2/api/tokens/)

Permissions, and no others:

- `Object Read only (bucket; API: Workers R2 Storage Bucket Item Read)`

Kept by the host:

```sh
sudo hq-host connect r2 access_key_id=ACCESS_KEY_ID bucket=BUCKET url=URL
```

| Setting | What it is |
| --- | --- |
| `access_key_id` |  |
| `bucket` |  |
| `secret_access_key` | Asked for, and not shown. |
| `url` | The service's address. |
| `manages=yes` | Optional. Lets HQ make changes. With it, the credential also needs Object Read & Write (bucket; API: Workers R2 Storage Bucket Item Write). |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `r2` | Unique among connections. |
| `provider` | `r2` |  |
| `username` | yours |  |
| `bucket` | yours |  |
| `credential` | the secret |  |
| `website` | yours |  |
| `manages` | `1` | Optional. Lets HQ make changes. With it, the credential also needs Object Read & Write (bucket; API: Workers R2 Storage Bucket Item Write). |

## Cloudflare inbound events

Your providers' events as they happen, so what changed is read in seconds.

A random token, set as the inbound-events Worker's SOCKET_TOKEN secret by its deploy. [Setup page](https://developers.cloudflare.com/workers/configuration/secrets/)

Kept by the host:

```sh
sudo hq-host connect cloudflare_events url=URL
```

| Setting | What it is |
| --- | --- |
| `api_token` | Asked for, and not shown. |
| `url` | The service's address. |
| `manages=yes` | Optional. Lets HQ make changes. |

In the 1Password vault, as an API Credential item:

| Field | Value | What it is |
| --- | --- | --- |
| `connection_ref` | `cloudflare-events` | Unique among connections. |
| `provider` | `cloudflare_events` |  |
| `credential` | the secret |  |
| `website` | yours |  |
| `manages` | `1` | Optional. Lets HQ make changes. |
