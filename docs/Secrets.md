# Secrets

Where each credential HQ uses is kept, and how to add, rotate and revoke one.

**1Password is optional.** Without it, HQ's server keeps each credential itself,
encrypted. Everything you do is one of these commands, run on that server:

| To | Run |
|---|---|
| Add a connection, or give it a new credential | `sudo hq-host connect PROVIDER` |
| List the connections | `sudo hq-host connect` |
| Remove one | `sudo hq-host disconnect NAME` |

[Kept on this machine](#kept-on-this-machine) says the rest. Skip
[Read from 1Password](#read-from-1password) and [Minting a
credential](#minting-a-credential). Only an extension that reads its settings from
the environment needs a vault.

With 1Password, HQ reads its connections from one vault instead, through 1Password
Connect. A server uses one way or the other, never both: the vault where
`/etc/severino-hq/host.json` names `connect`, else its own files.

## Where each secret lives

| Secret | Kept in | See |
|---|---|---|
| Each provider's credential | `/etc/severino-hq/secrets/` on the server, encrypted, or your 1Password vault | [Connections](#connections) |
| 1Password Connect's credentials file and token | `/etc/credstore.encrypted/`, encrypted | [Setting up 1Password Connect](#setting-up-1password-connect) |
| A secret setting an extension reads | one item in the vault | [An extension's settings](#an-extensions-settings) |
| A credential that can make other credentials | a vault HQ cannot read, never the server | [Minting a credential](#minting-a-credential) |
| What you type into HQ for it to keep, such as a calendar feed's address | HQ's database, sealed | [Sealing to the controller](#sealing-to-the-controller) |
| The key HQ signs sessions with | the server, made there | [Security](Security.md#signing-key) |
| HQ's sign-in keys for Pocket ID | the server's TPM, or a file | [Security](Security.md#sign-in-key) |
| The identity that opens backups | off the server, with you | [Backup](Backup.md#enabling-it) |
| The Events Worker's secrets and deploy token | Cloudflare, the server or GitHub | [Provider Events](Provider-Events.md) |
| What GitHub's workflows hold | GitHub | [Security](Security.md#what-the-workflows-hold) |

A root job, `severino-hq-secrets.service`, refreshes HQ's connections and those
settings at boot and every hour. It writes them to `/run/severino-hq-secrets/`,
which is in memory, never swapped to disk, and open to root alone:

| File | Read by |
|---|---|
| `controller-connections.json` | the controller, which gets a copy for each run |
| `ssh/` | the controller: SSH and signing keys, and each server's pinned host key |
| `web/severino_hq_env` | HQ's web container: the settings an extension reads |
| `status.json` | HQ: how the last refresh went. It holds no secret |

The web container never gets a provider's credential, and the controller never
gets the web's settings. Neither can read where the credentials are kept.

## Connections

A connection is HQ's way into one provider. [Connections](Connections.md) says
what to create at each, the settings it takes and its 1Password item.

| To | On this machine | In 1Password |
|---|---|---|
| Add one | `sudo hq-host connect PROVIDER` | add an item with `connection_ref` and `provider` |
| Add a second for the same provider | the same, with `connection_ref=NAME` | another item with its own `connection_ref` |
| Let HQ make changes through it | the same, with `manages=yes` | set the item's `manages` to `1` |
| Rotate its credential | `sudo hq-host connect PROVIDER connection_ref=NAME` | put the new value in the item |
| Remove it | `sudo hq-host disconnect NAME` | archive or delete the item |
| Have it take effect | nothing more to do | wait for the hourly refresh, or [refresh now](#refreshing-now) |

**To rotate one,** create the new credential at the provider, give it to HQ, and
check that the Connections page says it answers. Then revoke the old one at the
provider.

**To revoke one,** revoke it at the provider first. Removing it from HQ does not
stop it working there, and older backups may still hold it. Then remove it from
HQ, and press **Stop tracking** on it in Notifications.

HQ says when a credential is refused, lacks a permission or is about to expire,
with the command or the step that puts it right.

HQ verifies every provider's TLS certificate. For one of your own authority, see
[Roots](Security.md#roots).

## Kept on this machine

`sudo hq-host connect PROVIDER [NAME=VALUE ...]` keeps one connection:

- It asks for each required setting you did not give, then for the secret, which
  it does not show. A secret given as an argument is refused.
- It reads the secret from a pipe or a file too. A private key only comes this
  way: `sudo hq-host connect ssh ... < KEY_FILE`.
- It tries the credential with the provider before it keeps anything. A refused
  one changes nothing.
- HQ then loads it at once.

Run it again to change a connection. Settings you do not give stay as they are,
and Enter keeps the secret it has. A connection is named for its provider unless
you give `connection_ref=NAME`. To change a setting it already has, name the
connection that way, even one with the provider's own name.

Each connection is a file in `/etc/severino-hq/secrets/` that only this server
can decrypt. On a server with a TPM, a stolen disk does not open them. Without
one, the key is on the same disk, so encrypt the disk.
[`controller/host/connect.go`](../controller/host/connect.go) says what this
protects against and what it does not.

The nightly [backup](Backup.md) holds the connections, and a restore encrypts
them again for the server it runs on.

### A connection that cannot be read

If one file does not decrypt, HQ keeps every connection it last loaded, even one
you have removed since, and takes no change until it is fixed.
`sudo hq-host connect` names the file and the command that repairs it. Connect it
again, or disconnect it.

## Read from 1Password

1Password Connect is 1Password's own server for reading a vault from your
machines. HQ runs it beside itself, and only the refresh job reads it.

### Setting up 1Password Connect

1. Make a vault for HQ alone. If this server already keeps connections, add an
   item for each now. They are not copied over, and the switch is refused while
   the vault holds none.
2. Do the first step of [Get started with a 1Password Connect
   server](https://www.1password.dev/connect/get-started): create a Secrets
   Automation workflow. Let it and its token read HQ's vault and nothing else. It
   gives you `1password-credentials.json` and a token. Keep a copy of both in a
   vault this Connect cannot read. HQ runs the server, so skip the guide's other
   steps.
3. On HQ's server, encrypt both. Paste the file's contents into the first command
   and the token into the second, each ended with Enter and Ctrl-D. This keeps
   them out of your shell history:

   ```sh
   sudo install -d -m 0700 /etc/credstore.encrypted && sudo systemd-creds encrypt --name=op_connect_server - /etc/credstore.encrypted/op_connect_server
   ```

   ```sh
   sudo systemd-creds encrypt --name=op_connect_token - /etc/credstore.encrypted/op_connect_token
   ```

4. In a copy of `/etc/severino-hq/host.json`, add the vault's name and an empty
   `connect` beside `address`:

   ```json
   "vault": "Example Vault",
   "connect": {}
   ```

5. Install that copy, then check it:

   ```sh
   sudo hq-host install --config COPY
   ```

   ```sh
   sudo hq-host check
   ```

HQ now reads the vault alone. What it kept in `/etc/severino-hq/secrets/` stays
there unused until you delete it.

Both files decrypt on this server alone, and no backup holds them. On a new
server, do step 3 again from your copies.

### Items in the vault

Beside the fields [Connections](Connections.md) lists for its provider, a
connection's item takes:

| Field | What it is |
|---|---|
| `connection_ref` | its name in HQ, unique in the vault |
| `provider` | the provider's name, as Connections gives it |
| `manages` | `1` lets HQ make changes. Without it, HQ only reads |
| `bootstrap` | optional: `op://VAULT/ITEM`, the credential that [mints](#minting-a-credential) this one. HQ refuses one in the vault it reads |

Every value but the item's notes is one line. One item HQ refuses stops the
whole refresh, and HQ keeps what it had. The refresh job's log names the item by
its `connection_ref`.

If you remove the last connection from the vault, HQ keeps using the ones it has
until the server restarts, in case the vault was emptied by mistake. Revoke them
at their providers.

### SSH keys

An SSH connection's `identity` names the SSH Key item that holds its key, in the
same vault. 1Password can generate it. A GitHub App's `signing_key` works the same
way. To rotate an SSH key:

1. Generate a new SSH Key item.
2. Authorize its public half on the machine, for one account or forced command
   ([Remote targets](Deployment.md#remote-targets)).
3. Point `identity` at the new item and [refresh](#refreshing-now).
4. Remove the old public half from the machine.

### An extension's settings

An extension that reads its settings from the environment takes them from one
item:

1. Add an item with a field for each setting. The label is the variable's name,
   such as `EXAMPLE_API_KEY`, and the value is its value. The item needs at least
   one.
2. Name the item in `host.json`, beside `vault`, and install it as in
   [step 5](#setting-up-1password-connect):

   ```json
   "env_item": "example env"
   ```

A variable set both here and under `settings` in `host.json` is refused. HQ
tries a change before it uses it. If HQ would not start with it, HQ keeps the old
settings and the refresh fails. If it would, HQ restarts.

### Refreshing now

```sh
sudo systemctl start severino-hq-secrets.service
```

### Rotating Connect's own credentials

Run the command from [step 3](#setting-up-1password-connect) for the one you
replaced. Then:

| You replaced | Run |
|---|---|
| the token | the [refresh](#refreshing-now) |
| `1password-credentials.json` | `sudo systemctl restart severino-hq-connect-api.service`, then the refresh |

Revoke the old one in 1Password once `sudo hq-host check` passes.

### Keeping the vault safe

- **Give it only what HQ reads.** Whoever holds the token reads every item in it.
  A [credential that makes others](#minting-a-credential) never goes there.
- **Publish certificates to another vault.** The
  [1Password connection](Connections.md#1password) has a service account token
  that can write, and it is an item in this vault. Let it write only to the vault
  the certificates go to. It needs 1Password's cloud, not Connect.
- **Never publish Connect.** It answers on `127.0.0.1` alone. Do not put a
  reverse proxy, Tailscale Serve or a LAN listener in front of it.
- **Revoke at the provider, not only in 1Password.** While Connect cannot reach
  1Password it answers from its own copy, so a deleted item can live on. HQ raises
  **1Password Connect has stopped syncing**.

### A Connect of your own

To have HQ read a Connect you already run on this server, encrypt only its token
in step 3, and name the server in `connect`:

```json
"connect": {
  "unit": "example-connect.service",
  "url": "http://127.0.0.1:880",
  "credential": "op_connect_example"
}
```

| Field | What it is |
|---|---|
| `unit` | the systemd service that runs it, which each refresh starts first |
| `url` | its address: `127.0.0.1`, on a port below 1024 |
| `credential` | the name its token is encrypted under, in place of `op_connect_token` in step 3 |

The port is below 1024 because only root can listen there. On a higher one, any
program could answer while Connect is down and be sent the token. No setting
relaxes this.

## Minting a credential

HQ holds no credential that can create others. For Cloudflare and Tailscale, two
tasks create the credential with the permissions HQ needs and put it straight
into the connection's 1Password item. The secret is never shown or written to a
file. Without 1Password, create it at the provider and run `hq-host connect`.

Run them in a checkout of HQ on your own computer, where the 1Password CLI (`op`)
is signed in. To replace or change a credential, copy the command HQ gives beside
the connection, with its values filled in.

1. Keep the credential that mints, the bootstrap, in a vault HQ cannot read. Name
   its item in the connection item's `bootstrap` field, so that HQ's commands
   include it.

   | Task | The bootstrap needs | Variables it is read from |
   |---|---|---|
   | `mint:cloudflare` | a token with API Tokens Edit on your user | `CLOUDFLARE_BOOTSTRAP_TOKEN` |
   | `mint:tailscale` | an OAuth client with the `oauth_keys` scope | `TAILSCALE_BOOTSTRAP_CLIENT_ID`, `TAILSCALE_BOOTSTRAP_CLIENT_SECRET` |
   | | or an API access token | `TAILSCALE_BOOTSTRAP_TOKEN` |

2. Make the connection's item, with the fields the credential goes in. The task
   fills fields that exist and adds none.
3. Run the task. Without `--store` it creates nothing and says what it would
   create:

   ```sh
   CLOUDFLARE_BOOTSTRAP_TOKEN='op://Example Bootstrap/cloudflare/credential' op run -- mise run mint:cloudflare --account 0123abcd --manages --store 'op://Example Vault/exampleitem01/credential'
   ```

   Tailscale needs `--store` for the secret and `--store-id` for the client's ID,
   both on one item.

Leave `--manages` out for a credential that only reads. With it, Tailscale also
needs `--tag`, the tag its devices take. A Cloudflare token lasts 90 days unless
you say otherwise. `mise run mint:cloudflare --help` and
`mise run mint:tailscale --help` list every flag.

### Changing a Cloudflare token in place

A Cloudflare token that lacks a permission, or can write more than HQ uses, does
not need replacing. This adds the one and removes the other. The secret, the
expiry and any IP limits stay as they are:

```sh
CLOUDFLARE_BOOTSTRAP_TOKEN='op://Example Bootstrap/cloudflare/credential' op run -- mise run mint:cloudflare --manages --token 0123456789abcdef0123456789abcdef
```

It prints the change. Add `--apply` to make it. Leave `--manages` out for a
connection that only reads: with it the token gains writes, and without it the
token loses every write.

## Sealing to the controller

HQ's database holds a few secrets: a calendar feed's address, and the tokens of a
[person's GitHub account](Security.md#a-persons-github-account). Each is encrypted
to a key only the controller holds, so a copy of the database opens none.

There is nothing to set up. The server makes the key before HQ first starts, in
`/opt/apps/severino-hq/secrets/seal/`, and never replaces it. **Losing it loses
every sealed value,** so keep [backups](Backup.md) on, which hold it.

If HQ says it does not have the sealing key yet, it stored nothing. Run
`sudo hq-host controller`, then `sudo systemctl restart severino-hq-web.service`,
and try again.

[`controller/internal/sealing`](../controller/internal/sealing/sealing.go) states
the encryption and the format.

## When a refresh fails

HQ keeps the last credentials it loaded, and raises a notification that says why
and what to run. The Finding rules page, `/infrastructure/findings/rules/`, says
when each is raised. The job's log on the server says more:

```sh
journalctl -u severino-hq-secrets.service
```

| `class` in the log | What to do |
|---|---|
| `config` | the line says which setting was refused. Run `sudo hq-host install`. If it names a credential, encrypt the token again |
| `host` | the line says what on the server is not as required |
| `busy` | nothing: another refresh was running |
| `connect_unavailable` | read `journalctl -u severino-hq-connect-api.service`. If the vault was being edited, refresh again |
| `connect_denied` | Connect refused the token: [replace it](#rotating-connects-own-credentials) |
| `connect_response` | check that the token reaches one vault with the name `host.json` gives |
| `content` | the line names the item or setting. Fix it, then refresh |
| `web_unhealthy` | HQ did not come back after its settings changed: `journalctl -u severino-hq-web.service` |
| `internal` | read the line |

If the job could not start and nothing has a `class`, look for [a connection that
cannot be read](#a-connection-that-cannot-be-read), or a Connect that did not
start.
