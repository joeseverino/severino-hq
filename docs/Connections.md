# Connections

What to create for each service HQ connects to, in the order to connect them,
and how to give HQ its credential. The Connections page shows the same, for each
one not yet connected. Written by `mise run fix` from what HQ expects of each.

A host keeps its connections itself, given to it by the command shown for each,
or reads them from a 1Password vault where its `host.json` names `connect`
([Secrets](Secrets.md#connections)). Each table names a setting as the command
takes it and as the vault's item holds it. Every connection also takes these:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `connection_ref` | `connection_ref` | Its name in HQ, unique among connections. The command uses the provider's unless given one, so a second connection needs it. |
| | `provider` | The name after `connect` in its command. |
| `manages=yes` | `manages`, set to `1` | Lets HQ make changes. Optional, except where a table says it is needed. |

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

To let HQ make changes (manages=yes). Without that, read access is enough:

- `Access: Apps and Policies Write (account)`
- `D1 Edit (account; API: D1 Write)` for Web; without it, `D1 Read (account)`
- `DNS Write (zone)`
- `Workers Scripts Write (account)`
- `Zone Settings Write (zone)`

```sh
sudo hq-host connect cloudflare_api
```

In the 1Password vault, as an API Credential item:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `api_token` | `credential` | Typed when asked. Not shown. |
|  | `website` | `https://api.cloudflare.com/client/v4` |

`mise run mint:cloudflare` issues one to read into that item, and with `--manages` one that also makes changes.

## Portainer

Every container on your machines, with its image, stack, volumes and networks.

A Portainer administrator's access token, under My account, Access tokens. [Setup page](https://docs.portainer.io/api/access)

Reaches the whole account.

```sh
sudo hq-host connect portainer url='URL'
```

In the 1Password vault, as an API Credential item:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `api_token` | `credential` | Typed when asked. Not shown. |
| `url` | `website` | The service's address. |

## SSH

Proxy hosts and certificates on your machines, and which of their ports answer.

An SSH key made for HQ alone, its public half in the machine's authorized_keys. [Setup page](https://man.openbsd.org/ssh-keygen)

Where HQ manages Caddy, only updating its sites and certificates. Full access anywhere else.

[Connecting a Caddy server](Deployment.md#connecting-a-caddy-server)

```sh
sudo hq-host connect ssh host='HOST' host_key='HOST_KEY' port='PORT' user='USER' < KEY_FILE
```

In the 1Password vault, as an item of any type:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `host` | `host` | The machine's address, or a name the controller's machine resolves. |
| `host_key` | `host_key` | The machine's host key, from its /etc/ssh/ssh_host_ed25519_key.pub. |
| `KEY_FILE` |  | The file holding the private key, which has no passphrase. |
|  | `identity` | The ID or title of the SSH key item to sign in with, never the key itself. |
| `machine` | `machine` | For a playbook login: the machine it signs in to, by its name in HQ. Optional. |
| `port` | `port` | The port its SSH answers on, such as 22. |
| `profile` | `profile` | For a playbook login: read, or the privilege its playbooks name. Optional. |
| `role` | `role` | caddy where HQ manages Caddy, or runner for playbooks. Optional. |
| `user` | `user` | The account to sign in as: hq-controller where HQ manages Caddy. |
| `manages=yes` | `manages` | Needed with the role caddy, else optional. |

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

To let HQ make changes (manages=yes). Without that, read access is enough:

- `devices:core`
- `devices:routes`
- `policy_file`

```sh
sudo hq-host connect tailscale client_id='CLIENT_ID'
```

In the 1Password vault, as an API Credential item:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `client_id` | `username` | The OAuth client's ID. |
| `client_secret` | `credential` | Typed when asked. Not shown. |

`mise run mint:tailscale` issues one to read into that item, and with `--manages` one that also makes changes.

## AdGuard Home

Your internal DNS records, and which devices look up what.

A login for AdGuard Home's web interface: the one made on first run, or another under users in AdGuardHome.yaml. [Setup page](https://github.com/AdguardTeam/AdGuardHome/wiki/Configuration)

Reaches the whole account.

```sh
sudo hq-host connect adguard url='URL' username='USERNAME'
```

In the 1Password vault, as a Login item:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `password` | `password` | Typed when asked. Not shown. |
| `url` | `website` | The service's address. |
| `username` | `username` | The user to sign in as. |

## GitHub App

HQ's deploys that need your approval, and repo rules on your repositories.

A GitHub App installed on your account. Its settings page gives its App ID and a private key to download. [Setup page](https://github.com/settings/apps/new)

Give it these permissions, and no others.

Only to read:

- `Administration: Read-only`
- `Code scanning alerts: Read-only (API: security_events)`
- `Dependabot alerts: Read-only (API: vulnerability_alerts)`
- `Metadata: Read-only`
- `Secret scanning alerts: Read-only`
- `Variables: Read-only (API: actions_variables)`

To let HQ make changes (manages=yes). Without that, read access is enough:

- `Actions: Read & write`
- `Checks: Read & write`
- `Commit statuses: Read & write (API: statuses)`
- `Contents: Read & write`
- `Deployments: Read & write`
- `Issues: Read & write`
- `Pull requests: Read & write`
- `Workflows: Read & write`

```sh
sudo hq-host connect github_app app_id='APP_ID' < KEY_FILE
```

In the 1Password vault, as an item of any type:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `app_id` | `app_id` | The App ID its settings page gives, a number. |
| `client_secret` | `client_secret` | A client secret from its settings page, which lets each person connect their GitHub account. Optional. To add it, run the command again without < KEY_FILE. |
| `failure_log_identity` | `failure_log_identity` | An age key that opens the logs of failed runs. Optional. To add it, run the command again without < KEY_FILE. |
| `KEY_FILE` |  | The file holding the private key, which has no passphrase. |
|  | `signing_key` | The ID or title of the SSH key item holding the app's private key, never the key itself. |

## 1Password

Renewed certificates published to a vault, for machines that fetch their own.

A 1Password service account that can write only to the vault HQ publishes certificates to. [Setup page](https://developer.1password.com/docs/service-accounts/get-started/)

```sh
sudo hq-host connect onepassword
```

In the 1Password vault, as an API Credential item:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `api_token` | `credential` | Typed when asked. Not shown. |

## ACME certificate authority

Certificates for the names you serve, issued and renewed.

An account at an ACME certificate authority: its directory address and a contact email. [Setup page](https://letsencrypt.org/docs/client-options/)

Reaches the whole account.

```sh
sudo hq-host connect acme directory_url='DIRECTORY_URL' email='EMAIL'
```

In the 1Password vault, as an item of any type:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `directory_url` | `website` | The authority's ACME directory, such as https://acme-v02.api.letsencrypt.org/directory. |
| `email` | `email` | The address the authority writes to about the account. |

## Cloudflare R2 backups

An off-site copy of each nightly backup, which nothing can change or delete.

An R2 API token in the Cloudflare dashboard, under R2, Manage API tokens, on the backup bucket alone: its Access Key ID, Secret Access Key and the account's S3 endpoint. [Setup page](https://developers.cloudflare.com/r2/api/tokens/)

Give it these permissions, and no others.

To let HQ make changes (manages=yes). Without that, read access is enough:

- `Object Read & Write (bucket; API: Workers R2 Storage Bucket Item Write)`

```sh
sudo hq-host connect r2 access_key_id='ACCESS_KEY_ID' bucket='BUCKET' url='URL'
```

In the 1Password vault, as an API Credential item:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `access_key_id` | `username` | The access key's ID. |
| `bucket` | `bucket` | The bucket's name. |
| `secret_access_key` | `credential` | Typed when asked. Not shown. |
| `url` | `website` | The account's S3 endpoint, https://ACCOUNT_ID.r2.cloudflarestorage.com, with no bucket. |
| `manages=yes` | `manages` | Needed to copy backups. |

## Events Worker

Your providers' events as they happen.

A random token, set as the Events Worker's SOCKET_TOKEN secret by its deploy. [Setup page](https://developers.cloudflare.com/workers/configuration/secrets/)

```sh
sudo hq-host connect cloudflare_events url='URL'
```

In the 1Password vault, as an API Credential item:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `api_token` | `credential` | Typed when asked. Not shown. |
| `url` | `website` | wss://NAME/socket, where NAME is the Worker's hostname. |

## Forgejo

Your servers' sites, kept in a git repository on your own server.

A private repository and an account for HQ with two tokens. HQ's setup script makes them. [Setup page](https://forgejo.org/docs/v15.0/user/authentication/token-scope/)

Give it these permissions, and no others.

To let HQ make changes (manages=yes). Without that, read access is enough:

- `write:repository`

Each token reaches only that repository.

[A git host of your own](Forgejo.md#3-connect-it-in-hq)

```sh
sudo hq-host connect forgejo repository='REPOSITORY' url='URL'
```

In the 1Password vault, as an item of any type:

| Setting | 1Password field | What it is |
| --- | --- | --- |
| `read_token` | `read_token` | The read-only token, which servers use to fetch their files. Typed when asked. Not shown. |
| `repository` | `repository` | The one repository, as OWNER/NAME. |
| `url` | `website` | Forgejo's own address, such as https://git.example.com. |
| `write_token` | `write_token` | The token that can also write. No server gets it. Typed when asked. Not shown. |
| `manages=yes` | `manages` | Needed to publish sites. |
