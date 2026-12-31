# Provider Events

HQ reads providers on a schedule. With this, those that send events are read
within seconds. It needs a Cloudflare zone and [your own copy of the
repository](Blueprint-Setup.md), whose workflow deploys the Worker.

## Setting it up

Providers' webhooks reach a Cloudflare Worker on a name of your own
zone, never HQ, and HQ's listener dials out to it
([Security](Security.md#the-inbound-events-worker)).

Run these from a checkout of your repository, with `gh` and `op` signed in.
They keep `OWNER/REPO`, `events.example.com` for the name on your zone the
Worker answers on, `0123abcd` for your Cloudflare account ID, and the vault
and item names for you to fill in.

1. Create the item holding the Worker's secrets, `GITHUB_WEBHOOK_SECRET`,
   `TAILSCALE_WEBHOOK_SECRET`, `CLOUDFLARE_WEBHOOK_SECRET` and
   `SOCKET_TOKEN`. Tailscale makes its own
   secret (6 below), so until then that field holds one nobody signs with,
   and the Worker's Tailscale route takes nothing:

   ```sh
   op item create --vault 'Example Vault' --category password --title 'example events' "GITHUB_WEBHOOK_SECRET[password]=$(openssl rand -hex 32)" "TAILSCALE_WEBHOOK_SECRET[password]=$(openssl rand -hex 32)" "CLOUDFLARE_WEBHOOK_SECRET[password]=$(openssl rand -hex 32)" "SOCKET_TOKEN[password]=$(openssl rand -hex 32)"
   ```

2. Mint the Worker's deploy token, Workers Scripts Write alone, into an API
   Credential item of its own. The bootstrap token is one that may create API
   tokens ([Secrets](Secrets.md#minting-observer-credentials)). The deploy token
   lasts 90 days, so mint it again and repeat 3's third command before then:

   ```sh
   op item create --vault 'Example Vault' --category 'API Credential' --title 'example worker deploy'
   ```

   ```sh
   CLOUDFLARE_BOOTSTRAP_TOKEN='op://Example Bootstrap/cloudflare/credential' op run -- mise run mint:cloudflare --account 0123abcd --name hq-worker-deploy --permissions mise-tasks/worker/deploy.permissions --store 'op://Example Vault/example worker deploy/credential'
   ```

3. Create the `inbound-worker` environment, deploying from `main` alone, and
   give it the token, the account and the hostname. Deploy's Events Worker job runs there
   once each release is live, and deploys nothing until they are set:

   ```sh
   gh api -X PUT repos/OWNER/REPO/environments/inbound-worker -F 'deployment_branch_policy[protected_branches]=false' -F 'deployment_branch_policy[custom_branch_policies]=true'
   ```

   ```sh
   gh api -X POST repos/OWNER/REPO/environments/inbound-worker/deployment-branch-policies -f name=main -f type=branch
   ```

   ```sh
   op read 'op://Example Vault/example worker deploy/credential' | gh secret set CLOUDFLARE_API_TOKEN --repo OWNER/REPO --env inbound-worker
   ```

   ```sh
   gh secret set CLOUDFLARE_ACCOUNT_ID --repo OWNER/REPO --env inbound-worker --body 0123abcd
   ```

   ```sh
   gh secret set HQ_INBOUND_HOSTNAME --repo OWNER/REPO --env inbound-worker --body events.example.com
   ```

4. Deploy the Worker the first time, with its secrets, from a checkout of the
   commit production runs, the only one `worker:deploy` deploys. A later
   deploy keeps them; run this again after rotating one:

   ```sh
   CLOUDFLARE_API_TOKEN='op://Example Vault/example worker deploy/credential' CLOUDFLARE_ACCOUNT_ID=0123abcd HQ_INBOUND_HOSTNAME=events.example.com GITHUB_WEBHOOK_SECRET='op://Example Vault/example events/GITHUB_WEBHOOK_SECRET' TAILSCALE_WEBHOOK_SECRET='op://Example Vault/example events/TAILSCALE_WEBHOOK_SECRET' CLOUDFLARE_WEBHOOK_SECRET='op://Example Vault/example events/CLOUDFLARE_WEBHOOK_SECRET' SOCKET_TOKEN='op://Example Vault/example events/SOCKET_TOKEN' op run -- mise run worker:deploy --with-secrets
   ```

5. Point HQ's GitHub App's webhook at the Worker: the command that
   [set the repository up](Blueprint-Setup.md#1-from-a-copy-to-a-release), with the secret it signs with.

   ```sh
   HQ_INBOUND_HOSTNAME=events.example.com mise run wire-github-app --vault 'Example Vault' --item 'example github app' --client-id EXAMPLE_CLIENT_ID --webhook-secret 'op://Example Vault/example events/GITHUB_WEBHOOK_SECRET'
   ```

   Then, on the App's settings page, tick Active and subscribe to the events
   the command prints. GitHub has no API for either.
6. With a Tailscale connection, point the tailnet's webhook at the Worker.
   In the admin console, under Settings, Webhooks, add an endpoint,
   `https://events.example.com/tailscale`, with the events
   `worker/src/generated/routes.json` lists for `tailscale`. Tailscale shows
   its secret once: put it in the item's `TAILSCALE_WEBHOOK_SECRET` field,
   then set it on the Worker, which keeps every other secret it holds:

   ```sh
   cd worker && CLOUDFLARE_API_TOKEN='op://Example Vault/example worker deploy/credential' CLOUDFLARE_ACCOUNT_ID=0123abcd TAILSCALE_WEBHOOK_SECRET='op://Example Vault/example events/TAILSCALE_WEBHOOK_SECRET' op run -- sh -c 'printf %s "$TAILSCALE_WEBHOOK_SECRET" | ./node_modules/.bin/wrangler secret put TAILSCALE_WEBHOOK_SECRET'
   ```

   Then send the console's test event: it shows on Events as `test`,
   Ignored, since HQ takes no `test` event and reads nothing for it.
7. With a Cloudflare API connection, send the account's notifications to
   the Worker. In the dashboard, under Notifications, Destinations, create a
   webhook, `https://events.example.com/cloudflare`, its secret the item's
   `CLOUDFLARE_WEBHOOK_SECRET`, and Save and Test: the test shows on Events
   as `test`, Ignored. Then add a notification for each alert type
   `worker/src/generated/routes.json` lists for `cloudflare_api`, with that
   webhook as its destination.
8. Add the `cloudflare_events` connection, which the listener waits for
   before it starts. Its credential is the `SOCKET_TOKEN` of 1 above, and its
   address the Worker's socket. On a host that keeps its own connections:

   ```sh
   sudo hq-host connect cloudflare_events url='wss://events.example.com/socket'
   ```

   On one that reads a vault, it is an item there, laid out as
   [Connections](Connections.md#events-worker) says. The listener
   starts as the renderer installs it.

**Check:**

- **Events** (`/infrastructure/events/`) lists the Worker channel with when
  it was last heard, and each event under the channel it came by, with what
  it made due and its outcome. A push to a repository the App is installed
  on appears there within seconds.
- **Controller** (`/infrastructure/controller/`) shows the event listener
  online. Until the connection is installed it reads not set up, with a
  Setup guide link to this page.
- A Deploy waiting on `production` is a finding under **Notifications**, its
  link the run's page on GitHub, where you approve or reject it.

## Senders on this host

A sender on HQ's own host, Pocket ID among them, never reaches HQ through the
internet. The same Worker runs on the host in workerd
(`severino-hq-workerd.service`), serving only those senders' routes, and the
listener holds its socket beside Cloudflare's. Every install runs it, and
mints on the host each key it shares with its senders, under
`/var/lib/severino-hq/local-events`: no vault item and no Worker secret.
It answers its senders over HTTPS, with a certificate for the address below
from a CA of the host's own, which the setup renews daily. Beside the keys
the install publishes `senders.json`: each sender's URLs, its key file and
the CA file it trusts (`ca.pem`), which its own configuration reads.

1. Name the address the senders' containers reach this host on, such as
   the gateway of their Docker network, in a copy of `host.json`, then
   `hq-host install --config` it.
   Without it the Worker answers on `127.0.0.1:8788` alone:

   ```json
   "local_events": {"senders": "192.0.2.1:8788"}
   ```

   A host firewall that drops what arrives from a container's bridge (ufw's
   input chain) admits that network to this address and port, and nothing
   wider. A new address issues a new CA and certificate, so restart each
   sender after the install.

2. Have Pocket ID trust the CA: mount `ca.pem` read-only into its container,
   in a directory of its own, and add that directory to `SSL_CERT_DIR`
   beside the system's (`/etc/ssl/certs:/etc/hq-events`). `SSL_CERT_FILE`
   would replace the public roots it needs.
3. Send Pocket ID's audit-log stream there, so a change to a client or a
   group is read in seconds: in its environment, set `AUDIT_LOG_STREAM_URL`
   to `senders.json`'s `pocket_id.url` (`https://192.0.2.1:8788/pocket-id`),
   `AUDIT_LOG_STREAM_FORMAT` to `json`, and `AUDIT_LOG_STREAM_KEY_FILE` to
   its `key_file` mounted read-only into its container, then restart it.
4. Send its back-channel logout there, so signing a person out at Pocket ID
   ends their HQ sessions at once: on HQ's client, set the Back-channel
   logout URL to its `logout_url` (`https://192.0.2.1:8788/pocket-id/logout`).

**Check:** **Events** lists the local event listener online, a change to a
client appears there within seconds, and a sign-out at Pocket ID shows as a
Sign-out with HQ's session ended.
