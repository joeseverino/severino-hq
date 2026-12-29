# Single Sign-On

A new HQ signs people in with a password. It can sign them in through
[Pocket ID](https://pocket-id.org), an identity provider you run, instead. That
is where passkeys come from, and agents over MCP need it ([AI and HQ](AI.md)).
HQ works with no other provider yet.

HQ's sign-in settings (`SEVERINO_OIDC_*`) go under `settings` in `host.json`
([Deployment](Deployment.md#configuration)). None of them is a secret.

## Setting it up

Where an authority of your own signed Pocket ID's certificate, have HQ's server
trust it first, which HQ reads as it starts. `ca.crt` is the authority's
certificate, for Caddy's `tls internal` the
[`hq-root.crt`](Install-Without-Tailscale.md#4-trust-it) your devices trust:

```sh
sudo install -m 0644 ca.crt /usr/local/share/ca-certificates/example-ca.crt && sudo update-ca-certificates
```

<a id="client"></a>In Pocket ID, make a group `admins` with yourself in it, then
a client for HQ: type Confidential, callback URL
`https://hq.example.com/oidc/callback/`, and under Access, Allowed groups, `admins`.
Its client ID is the one the settings below name.

HQ's client proves itself at the identity provider's token endpoint with a key
of its own (`private_key_jwt`, [Security](Security.md#sign-in-key)), so it has
no client secret. On a host with a TPM, the TPM holds it: add `signer` to
`host.json` (`deploy/host.example.json` shows it: HQ's address, the
provider's issuer, and the sign-in and manager client IDs), install it
(`hq-host install --config`), then make each key and print what to register:

```sh
sudo hq-host sign --provision web
```

```sh
sudo hq-host sign --provision controller
```

Each says what holds its key. Register each as below.

On a host already running HQ, the order is: add `signer` to a copy of
`host.json`, `hq-host install --config` it, provision each key and register it, then restart the web,
which reads what holds its key only as it starts, and check:

```sh
sudo systemctl restart severino-hq-web
```

```sh
sudo hq-host check
```

`hq-host check` fails while the running web holds its key otherwise than
`host.json` names, with that restart.

On a host without a TPM, leave `signer` out and
print what to register, which makes the key file the first time:

```sh
docker exec severino-hq python manage.py sign_in_key
```

It prints the Issuer, HQ's own address (`https://hq.example.com`); the
Subject, HQ's client ID; the Audience, the provider's issuer URL; and the
public key. The Subject and the Audience print blank until the settings below
name them. Each assertion names those three and carries a one-use `jti`. In
Pocket ID: enable Federated client credentials (Administration,
Configuration, Features), which shows the section of a client's Credentials
tab that holds them; there, under Advanced, add a credential with that Issuer,
Subject and Audience, choose Public keys, paste the key, press Add public key,
and save with Replay protection on. A client created Confidential also holds a secret, which nothing uses: remove
it. Then add the settings to a copy of `host.json`
(`sudo cat /etc/severino-hq/host.json > host.json`) and
`sudo hq-host install --config host.json`, which restarts HQ on them:

```json
"settings": {
  "SEVERINO_OIDC_ENABLED": "1",
  "SEVERINO_OIDC_ISSUER": "https://id.example.com",
  "SEVERINO_OIDC_CLIENT_ID": "example-sign-in",
  "SEVERINO_OIDC_ROLE_GROUPS": "admins=operator"
}
```

This closes the password form, so it is refused, and nothing changes, where HQ
cannot reach Pocket ID or does not trust its certificate. It says which.

**Check:** you sign in through the identity provider. A key it refuses lands
on the sign-in page saying so. `sudo hq-host check` says whether HQ still
reaches Pocket ID. To sign in with a password while it does not, add
`"SEVERINO_PASSWORD_LOGIN_ENABLED": "1"` to those settings and install them again.

The account you installed HQ with holds no email address, so your first sign-in
makes a new one beside it. An account made by `createsuperuser` with your address
is the one you sign in to, where Pocket ID has verified that address.

## Your GitHub account

Each person connects their own GitHub account on the Connection page, in their
name's menu. Starred repos reads the account you connected.

Whoever owns HQ's GitHub App sets it up once, on the App's settings page at
GitHub:

1. Under **Identifying and authorizing users**, press **Add redirect URI** and
   enter `https://<HQ's address>/github/callback/` as the **Redirect URI**.
   Leave wildcard matching off.
2. Generate a client secret, and give it to HQ as the
   [GitHub App](Connections.md#github-app) connection's `client_secret`.

HQ must be allowed to make changes through that connection (`manages`). For
several people to connect, the App is public, or an organization they all belong
to owns it.

HQ opens each change to a repository as its App, and the person who approves it
merges it as themselves: an app update, a site or a firewall path you press or
approve is merged on GitHub by you. The App merges HQ's own work, and yours while
you are not connected or cannot write to that repository. The approval page says
who will merge under **Merges as**, and the finished run who did under
**Merged by**.

**Disconnect** ends HQ's access at GitHub and forgets the account in HQ. You can
also end it at GitHub, under Settings, Applications, Authorized GitHub Apps.
GitHub ends it by itself after six months unused. Connect again on the same page,
or press **Disconnect** there to have HQ forget the account.
