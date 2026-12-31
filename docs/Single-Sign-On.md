# Single Sign-On

A new HQ signs people in with a password. It can sign them in through
[Pocket ID](https://pocket-id.org) 3 or later ([upgrade an older one](https://pocket-id.org/docs/setup/upgrade-to-v3)),
an identity provider you run, instead. That
is where passkeys come from, and agents over MCP need it ([AI and HQ](AI.md)).
HQ works with no other provider yet.

HQ's sign-in settings (`SEVERINO_OIDC_*`) go under `settings` in `host.json`
([Deployment](Deployment.md#configuration)). None of them is a secret.

## Setting it up

Where an authority of your own signed Pocket ID's certificate, Caddy's `tls internal`
included, have HQ's server [trust it](Install-Without-Tailscale.md#4-trust-it) first, which HQ
reads as it starts.

<a id="features"></a>In Pocket ID, each switch HQ uses is under Administration, Configuration,
Features. Enable the ones you need now, since each shows screens the steps name:

| Feature | For |
| :--- | :--- |
| Federated client credentials | signing in |
| APIs, Claim mappings | [agents](AI.md#let-an-agent-in) alone |
| Client ID metadata documents | Claude Code and Codex. An agent you register yourself needs none |

<a id="client"></a>Then make a group `admins` with yourself in it, and a client
for HQ: type Public, a custom client ID, here `example-sign-in`, the callback URL
`https://hq.example.com/oidc/callback/`, and under Access, Allowed groups,
`admins`. Once it is made, set its type to Confidential and save. A client made
Confidential at once is given a secret, which HQ has no use for.

HQ's client proves itself at Pocket ID with a key of its own, so it has no
client secret ([Security](Security.md#sign-in-key)). Make the key on the server,
one of two ways:

- **Without a TPM,** this makes the key file and prints what to register:

  ```sh
  sudo docker exec severino-hq python manage.py sign_in_key
  ```

- **With a TPM,** which then holds the key, take a copy of `host.json`:

  ```sh
  sudo cat /etc/severino-hq/host.json > host.json
  ```

  Add `signer` to it, as `deploy/host.example.json` shows: Pocket ID's address,
  and the client IDs of sign-in and of the manager. The manager's client is for
  [agents](API.md#setting-up-a-client): give its ID now, and make its key with
  `sudo hq-host sign --provision controller` when you register it. Install the
  file, then make the sign-in key and print what to register:

  ```sh
  sudo hq-host install --config host.json
  ```

  ```sh
  sudo hq-host sign --provision web
  ```

It prints an Issuer, HQ's own address, and a public key. The Subject and the
Audience it prints may be blank until the settings below name them, and Pocket ID
fills them in by itself. On the client's Credentials tab, open Advanced, press Add
credential, and give it that Issuer. Leave Subject and Audience empty. Choose
Public keys, paste the key, press Add public key, and save with Replay
protection on.

Then take a copy of `host.json`, unless you have one from above:

```sh
sudo cat /etc/severino-hq/host.json > host.json
```

Add these lines inside its `settings`, beside those already there, which let your
devices reach HQ:

```json
"SEVERINO_OIDC_ENABLED": "1",
"SEVERINO_OIDC_ISSUER": "https://id.example.com",
"SEVERINO_OIDC_CLIENT_ID": "example-sign-in",
"SEVERINO_OIDC_ROLE_GROUPS": "admins=operator"
```

Install it, which restarts HQ on them:

```sh
sudo hq-host install --config host.json
```

This closes the password form, so it is refused, and nothing changes, where HQ
cannot reach Pocket ID or does not trust its certificate. It says which.

**Check:** you sign in through the identity provider. A key it refuses lands
on the sign-in page saying so. `sudo hq-host check` says whether HQ still
reaches Pocket ID. To sign in with a password while it does not, add
`"SEVERINO_PASSWORD_LOGIN_ENABLED": "1"` to those settings and install them again.

If you add `signer` later, register its key, then run
`sudo systemctl restart severino-hq-web`, which reads what holds the key only as
it starts.

The account you installed HQ with holds no email address, so your first sign-in
makes a new one, `ana-2` beside `ana`. Keep the first for a day when Pocket ID is
down: it signs in with its password once that setting is on. An account made by
`createsuperuser` with your address is the one you sign in to, where Pocket ID has
verified that address.

## Another person

A group of Pocket ID's gives each of its members a role in HQ:

| Role | May |
| :--- | :--- |
| `operator` | read and change everything, approve what an agent asks for, and add agents |
| `viewer` | read everything, and change only their own theme, which calendars they see and their GitHub account |

For someone who should only look:

1. In Pocket ID, make a group, here `family`, add the person, and put them in it.
2. On HQ's client, under Access, add `family` to the Allowed groups. Pocket ID
   signs in nobody else there.
3. In a copy of `host.json`, map it beside yours, and install it as above:

   ```json
   "SEVERINO_OIDC_ROLE_GROUPS": "admins=operator,family=viewer"
   ```

4. Pocket ID's menu for that person makes a login code, a link that has them add
   a passkey. Send it to them, and then HQ's address. On a network of your own, their
   computer first has to find both names in its DNS and
   [trust the certificate](Install-Without-Tailscale.md#4-trust-it): a browser makes no passkey
   on a page it does not trust.

A person in several groups holds the highest role. One moved to another group
holds what it gives from their next sign-in, and so do their agents
([Roles](Security.md#roles)).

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
