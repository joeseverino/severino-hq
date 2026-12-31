# Security

What HQ defends, what holds each boundary, and what is left open. Setting HQ up
is in [Deployment](Deployment.md). The [checklist](#production-checklist) is
what an operator confirms.

## Who can reach it

- HQ is an internal app for its operator and the few people they let in, each
  holding a role ([Roles](#roles)).
- It answers devices on its tailnet, or on [a network its operator
  names](#a-network-let-in), and has no path from the public internet. HQ checks
  the caller's address itself, before any session, query or audit row. So a host
  firewall that is down admits nobody.
- With nothing set it admits Tailscale's ranges and loopback alone. No LAN is
  let in until its operator names one, since a LAN holds printers and guests.
- Every page needs a signed-in session. What answers without one:
  - sign-in and sign-out (`/accounts/login/`, `/accounts/logout/`), the single
    sign-on handshake and the provider's back-channel logout (`/oidc/`);
  - the health probes (`/health/`), which say only whether each component works;
  - the browser's policy reports (`/csp-report/`);
  - the icons a browser asks for at the root, and `/static/`.
- The machine API (`/api/v2/`) and MCP (`/api/mcp/`) take a bearer token
  instead.
- Nobody registers. An account is made by `manage.py createsuperuser`, or by a
  first sign-in the role settings admit.
- There is no Django admin. It writes a model with no capability, approval or
  audit, and every write in HQ goes through the capability policy.
- An account's staff and superuser flags authorize nothing. What a person may do
  is their role. A superuser made in the host's shell holds `operator` until a
  sign-in resolves their role.

## A network let in

An operator without a tailnet, or beside one, names a network
(`hq-host install --network`, kept as `SEVERINO_TRUSTED_NETWORKS` in
`host.json`). It takes the place of the tailnet as the boundary, so every device
on it, a guest's among them, may try to sign in.

- **What it opens is the sign-in.** Before that, a device reaches only what
  answers without a session ([above](#who-can-reach-it)), and no record.
- **An agent there needs a token.** Without one, a device learns from MCP where
  agents sign in and what they may ask for, and reaches no tool.
- **Guessing a password is limited by account and by address.** Five failures in
  15 minutes, counted for the name and the address together, refuse the next
  attempt before its password is checked. The bar lifts once fewer than five are
  that recent. A password holds 12 characters or more, and is not a common one,
  all digits, or close to its account's name. Each failure is audited with its
  address.
- **Left open:** an admitted device can keep a name it knows barred by failing
  on purpose. [Single Sign-On](Single-Sign-On.md) ends that, since the password
  form is then off.
- **No range can hold the internet.** `hq-host` refuses a network with any
  address that is not private, wherever it is written.
- **A refused device learns nothing of this HQ.** One at a private address is
  told the command that lets a network in, in the same words everywhere. One at
  a public address gets `Forbidden.`.
- **Left open: a program on HQ's server is believed as the proxy is.** Any
  account there, and any container on the host's network, can open HQ's port and
  name itself any device. It still needs a password, a session or a token. Give
  shells and host networking there only to what you trust, or have the server's
  firewall keep the port to root and the proxy's account (nftables
  `meta skuid`).
- **Left open: a certificate Caddy signed itself.** Whoever holds the server
  holds that authority's key, and can sign for any site to every laptop told to
  trust it. A certificate [you
  make](Install-Without-Tailscale.md#7-use-a-certificate-of-your-own), whose
  authority's key is kept elsewhere, avoids that.

## Roles

A person holds one role. Its capabilities are the most they, or anything acting
for them, may do (`hq/platform/application/roles.py`).

| Role | Holds |
| --- | --- |
| `operator` | every capability, the host's and every extension's |
| `viewer` | the reads (`read`, every extension's reads and `read_sensitive_documentation`), and what changes only their own view: `show_demo`, `set_preferences` and `connect_account` |

| Subject | Holds |
| --- | --- |
| A person in the browser | their role, as resolved at their last sign-in or renewal |
| An agent a person signed in (a token naming them in `sub`) | its grant, within that person's role |
| A person's own device (its client holds `own_device`) | its grant, within that person's role |
| A machine's own token (its subject `client-<client_id>`) | its grant, less what [needs a person](#what-an-agent-keeps-for-its-person) |
| A person with no role, or a token naming one | nothing: a token is refused with 403 |
| Any other token naming no person | nothing: refused with 403 |

On top of that, some capabilities are held only at a person's own interfaces, or
only by HQ itself (`HELD_ONLY_AT` in `hq/platform/application/security.py`).

- **The provider's groups decide the role.** `SEVERINO_OIDC_ROLE_GROUPS` maps
  each group HQ admits to a role (`admins=operator,family=viewer`), and no other
  group is admitted. A person in several holds the highest. An entry naming a
  role HQ does not have stops HQ at start.
- **Leaving every group ends the role.** The sign-in is refused, and so is the
  next call of that person's open sessions, devices and agents. A sign-in whose
  `groups` claim is missing or no list is refused too, and ends no role.
- **A token carries its person's groups too,** as the provider wrote them when
  it issued the token. The newer of that and the role HQ keeps bounds the token,
  so an old token never undoes a demotion. A demotion reaches an agent by its
  next token, at most one access token's life away.
- **A person's token without `groups` is refused** (401 `invalid_token`),
  whatever role HQ kept. Asking for the claim is the client's choice, so
  accepting its absence would let a client keep a demoted person's role.
  [Setting up a client](API.md#setting-up-a-client) says how Pocket ID releases
  it.
- The claim adds nothing to a grant, and every change of role is audited.
- **Left open:** the claim lists every group a person is in, and HQ takes a
  request head of up to 16 KiB. A person in more groups than fit is refused.

### What a page reads under

Every page reads under `read`, and under the one capability it declares beside
it. A signed-in person opens it only while their role holds both. A viewer opens
most of HQ, and is refused the audit log (`read_audit_log`) and the calendar
(`read_calendar`).

- **The check runs before the view,** in the middleware that asks for the
  session, so a refused page has read nothing. The refusal names no capability
  and is audited. A page that declares an empty capability is never served.
- **What a caller without a session can make HQ write is finite.** Each route
  that answers one checks its own requests, and declares that it writes nothing
  or the limit on what it writes (`hq/platform/core/write_bounds.py`).
- **A link leads only where its reader may go.** Each address is written through
  the rule that serves the page (`pages.offered`). A link its reader may not
  follow keeps its words and has no address.
- **A reader is told only what a thing's own page would show them.** The
  dashboard, notifications, search, the API and MCP leave out the same things,
  and an agent is told no more than its person. Any other record answers 404.
  Who made a change is told only to a reader of the audit log.
- **A page's commands are refused again by their own capability.**

## What HQ enforces

### Signing key

The key that signs sessions and held requests is 256 random bits, made on the
host by its first setup. HQ does not start without one.

- Its file is the web account's alone, in a directory only root enters. HQ's web
  is lent it read-only, as is the copy of HQ a rehearsal or a restore starts.
  The controller never is.
- `hq-host` puts it in no environment, process list or log line, and in a backup
  only inside the encryption ([Backup](Backup.md#the-backup)).
- A new key signs everyone out and makes every held request stale.

### Address

What HQ trusts follows from one value, `address` in `host.json`, so no two
settings can disagree.

- HQ answers that name for pages, the API and MCP. Any other is answered 400, so
  DNS rebinding is refused. It is the only origin a form may be sent from.
- A host accepts only an `https` name, with no port or path, and refuses a
  `host.json` that names none.
- HQ also answers `127.0.0.1`, `localhost` and `[::1]`, for its own machine. MCP
  does not. A page under another name sends that name, so this admits no
  rebinding, and such a request still passes the network and sign-in checks.

### The browser

- **Cookies.** With an `https` address the session and CSRF cookies are `Secure`
  and carry the `__Host-` prefix, so no neighboring host can plant one. They are
  `SameSite=Lax`.
- **Headers.** HQ's answers carry `X-Content-Type-Options: nosniff`,
  `X-Frame-Options: DENY`, and `same-origin` for `Referrer-Policy`,
  `Cross-Origin-Opener-Policy` and `Cross-Origin-Resource-Policy`. HSTS lasts a
  year and includes subdomains. Preload is off, since it is slow to undo and the
  public internet cannot resolve the name.
- **HTTPS alone.** A request no trusted proxy forwarded as HTTPS is sent to HQ's
  own address. Only `/health/` is exempt, for the container's own check.
- **Signed cookies** made with Django's older, ambiguous salt are refused.
- **Compression and BREACH.** Answers are compressed, so a page that reflects
  input beside a secret could leak it through its length. Each secret a page
  carries is new per response (the masked CSRF token, the CSP nonce), and the
  session cookie is never in a body. What is left is the reader's own data,
  behind `SameSite=Lax` cookies.

#### Who sent a request

- HQ reads `X-Forwarded-For` and `X-Forwarded-Proto` only from a peer in
  `SEVERINO_TRUSTED_PROXIES`, loopback by default, and takes the first hop from
  the right that is not one. The network check, the sign-in limit and the audit
  log all read that one result (`hq/platform/core/network.py`).
- Name no tailnet range there, or any device on it could name itself another.
- **The proxy must set the header itself.** One that sends none has every device
  count as the server. One that passes on its client's lets a device choose its
  address. Caddy sets it and ignores the client's.
- A person may have one name on the tailnet and another at the provider. Pocket
  ID can sign the link between them: a `tailscale_principal` custom claim on the
  user, such as `"operator@passkey"`. HQ takes an exact match or that claim, and
  never infers a person from a similar name.

#### Content Security Policy

- Assets are HQ's own, objects are refused, and no page may be framed.
- A script runs by its response's nonce or because a trusted script loaded it. A
  file on HQ's own origin, a receipt among them, cannot run as one.
- A `<style>` injected into a page draws nothing. Inline style attributes are
  admitted, because Safari reports a violation for every `<select>` without
  them. HQ writes none.
- Trusted Types are required, so a string assigned to `innerHTML` or a script
  URL throws. One policy may exist, `hq-fragment` (`static/js/fragment.js`),
  which parses HQ's own fetched pages. **Left open:** it returns what it is
  given, so a script that reached it could parse any markup.
- The API reference (`/api/docs/`) is the one exception. Its vendored bundle
  writes through `innerHTML` and adds styles, so its policy admits both. It
  still takes scripts by nonce alone and fetches nothing from another origin.
- Violations are recorded in the audit log: the directive, the origin blocked
  and the reporting address. The same one writes a row an hour, and all of them
  together a fixed number an hour (`CSP_REPORTS`).

### Receipt files

- Receipts are kept outside the app's code, each under a random name, and have
  no public address.
- The file view needs a session, sends `nosniff` and
  `Cache-Control: private, no-store`, and audits each view. The picture a receipt's page draws answers
  the same way, for image types alone, and is not audited.
- An upload is held to a list of file types
  (`hq/domains/receipts/validation.py`) and to 15 MB.

### Audit log

- **What is recorded:** every create, update and delete, sign-ins, failed
  sign-ins and sign-outs, uploads, exports and imports, and refusals. An
  authenticated caller's refusal has a row of its own. Rejected credentials are
  counted by surface, source and reason each minute. A credential is never
  recorded.
- **Who acted is in the row's own text,** so a deleted account's rows still say
  who it was. Each capability's rows name its caller and the interface it used.
- **A change's row commits with the change.** Other rows, such as a refusal's,
  are best effort: one that cannot be written is logged and dropped.
- **It is append-only in the database.** SQLite triggers refuse an UPDATE, a
  DELETE and a replacing INSERT from the ORM, raw SQL and a shell alike. They
  let through three changes:
  - the deletion of a routine event that has no user;
  - a deleted user's reference being cleared;
  - a coalesced refusal's count, which only grows, and its last time, which only
    moves forward.
- **Left open:** whoever can alter the database's schema can drop a trigger.
  Each row is also written as a JSON line to the container's output once it
  commits, which leaves a copy outside the database.
- **Routine events are deleted after 30 days** (`SEVERINO_AUDIT_ROUTINE_DAYS`):
  the types in `ROUTINE_EVENTS` (`hq/platform/core/audit.py`), and only with no
  user. The daily job also deletes the automation proposals and the routine runs
  nothing still names. Sign-ins, refusals and every change to a resource or
  credential are kept.
- **Private docs stay private.** A machine reader who may not read a doc is told
  that some doc changed, when, how and by whom, and never which doc. Search
  never finds such a row. A sentence another record stores is told as written,
  so one that quotes a doc's title says it.

### Requests and errors

- Each request's id is HQ's own, never the caller's. It is on every audit row
  and log line the request writes, and no log line holds a query string or a
  body.
- HQ keeps the newest errors with their traceback, never a frame's values. A
  traceback can still carry configuration and data, so reading one takes
  `read_audit_log`.
- A tool that fails under the controller reaches HQ as its step, its exit code
  and its last line of stderr, with every secret the controller learned struck.
  **Left open:** a secret it prints that the controller never learned shows.

### Roots

HQ's web and controller verify a server's certificate by the roots HQ's host
trusts (`/etc/ssl/certs/ca-certificates.crt`), lent to them read-only.

- Only root adds to that file, so nobody in HQ widens what HQ trusts.
- An authority of your own vouches to HQ for every name it can sign. One made
  for your names alone (`nameConstraints`) is held to them.
- No setting turns verification off.

### Sessions

A session lasts 12 hours at most, and is a row in the database.

- **It renews with the provider every 15 minutes.** Every check of a sign-in
  runs again: the token, its claims, the role and that it is the same person.
  Anything refused, by the provider or by HQ, ends the session at once.
- **If the provider does not answer,** the session ends an hour after it was last
  confirmed.
- **Its refresh token** is kept in the clear in the database, and goes with the
  session. HQ never asks for `offline_access`, so it also dies with the
  provider's session. It is no use without HQ's [client key](#sign-in-key).
- **A password session is never renewed,** so the 12 hours are its only limit. A
  password signs in only with single sign-on off, or where the operator
  enabled it (`SEVERINO_PASSWORD_LOGIN_ENABLED`) to break glass.

#### Back-channel logout

Pocket ID ends a person's HQ sessions the moment it ends theirs. It posts a
signed logout token to [the Worker on HQ's host](#the-worker-on-hqs-host), or,
if HQ's network check admits it, to `/oidc/backchannel-logout/`.

- HQ verifies it as it does [every token](#token-checks), then asks for the
  logout event, a `sub`, a `jti` and no `nonce`.
- A token naming one session ends the HQ sessions signed in from it, and any
  that kept no session id, since HQ cannot tell those apart. One naming only the
  person ends all of theirs.
- It acts once (its `jti`), and is audited. No person, device or agent can sign
  anyone out through it.

#### Demo data

Demo data shows stand-ins for private values in the browser that enabled it.
It ends with the session, and no agent or device can enable it. While it shows,
commands run on the stored values. The database refuses any other write, and any
query that would answer a private column alone.

#### Sign out

Sign out is a POST, and ends Pocket ID's session as well as HQ's. It hands the
provider the ID token, so HQ keeps that token in the session. That is safe
because HQ takes no ID token as a credential: every door a caller presents a
token to accepts only an access token.

#### Which account a sign-in opens

- A person is bound to an account by the token's issuer and `sub`. After the
  first sign-in, that alone decides.
- Before it, only an address the provider verified finds an existing account,
  and an account keeps no other. A sign-in that finds none makes an account of
  its own.

### Token checks

HQ checks every token in one place (`decode` in
`hq/platform/application/tokens.py`): ID tokens, logout tokens and access
tokens.

- It checks the signature, the issuer, the audience, the expiry and the header
  `typ` that kind of token carries, and requires `exp`, `iat`, `iss` and `aud`.
  An access token's audience is `SEVERINO_API_RESOURCE`. The others' is HQ's
  client.
- Each kind is verified by its own algorithm, never the one a token names. An
  access token's is what HQ last read Pocket ID signing its API's tokens with,
  or the one before for a token issued before that changed.
- An ID token for several parties is taken only when HQ's client is its `azp`.
- The provider's keys are read at start and hourly, never during a request. A
  token naming a key HQ does not hold is refused, and asks for a read.
- **Left open:** a token's life is the provider's to set. HQ refuses an expired
  one, and sets no maximum of its own.

### Sign-in key

HQ's client proves itself to the provider with a key (RFC 7523
`private_key_jwt`). No client secret exists, in HQ, a vault or the provider. The
host chooses what holds the key, `signer` in `host.json`: its [TPM](#tpm) or a
[file](#key-file). HQ refuses to start on any other value.

- **An assertion is good at one provider, for one client.** It names HQ's
  address, HQ's client and that provider. It lives one minute, and carries a
  random id the provider's replay protection refuses a second time. With that
  protection off, a captured one is good for up to 90 seconds, since Pocket ID
  adds 30 of clock skew.
- **The provider pins the public key,** never an address to fetch it from, so
  nothing HQ serves changes what it trusts.
- **A stolen key alone signs nobody in.** A sign-in code is issued only to HQ's
  callback, and needs a verifier kept in the browser's session. HQ's client is
  granted nothing on any API.
- **Left open: a stolen key with a copy of the database does more.** That copy
  holds the refresh tokens of live sessions in the clear, and the key is all it
  takes to redeem them. The holder gets tokens naming those people at HQ's
  client, until the provider's session ends. Whoever reaches the TPM's signer
  with such a copy can do the same.
- **To end a stolen key,** remove its public key from the client, which stops it
  at once. Where a copy of the database may be out too, end the sessions at the
  provider.

#### TPM

Where `host.json` names a signer, the key is made in the host's TPM and never
leaves it. `controller/host/sign/sign.go` holds the design: the accounts, the
sockets, and what the signer will and will not sign.

- **What it stops.** A copy of the disk, a backup or a snapshot of the VM's disk
  carries no key that signs for HQ.
- **No caller chooses what is signed.** The signer mints the whole assertion
  from the host's configuration.
- **Each client reaches its own key alone.** The web's key and the controller's
  each have an account, a directory and a socket. The kernel decides who opens
  the socket, and neither container holds the device or a key.
- **A request makes no key.** Only `sudo hq-host sign --provision` and `--renew`
  do. Each removes the key files used before, and prints the ids to remove at
  the provider. A backup made before still holds those keys, so removing them
  there is what ends them.
- **Register the key the host prints.** The Connections page shows it too, and a
  web process that was taken over draws its own page.
- **Left open:** root on the running host, or anything that reaches a signer's
  socket, has assertions signed for as long as it holds that reach. An
  administrator of the hypervisor holds a virtual TPM's state.
- **Left open:** ECDSA reveals its key when one nonce signs two digests. Whether
  a virtual TPM restored to an earlier state can repeat a nonce is not stated
  for any hypervisor HQ knows of. So never revert or clone the VM with its
  virtual TPM's state while it holds a key.
- `hq-host check` says whether the TPM still signs and loads each key. To
  replace one, run `sudo hq-host sign --renew web` and register what it prints.
  Sign-in fails until the provider has the new key.

#### Key file

- Where no signer is named, HQ makes the key when it first needs it and keeps it
  beside the database (ES512, readable by HQ's account alone). It is in no
  image, environment or backup, and the controller never reads it.
- **Left open:** root on the host can read it, and so can whatever reads HQ's
  volume, which then has the database and the key together.
- To replace it, delete the file, run `manage.py sign_in_key`, and register the
  key it prints. A restore makes a new one the same way.

### The MCP endpoint

- `/api/mcp/` admits a caller only on a network HQ lets in, or on those
  `SEVERINO_MCP_ALLOWED_NETWORKS` names in their place. It also checks the
  `Host`, and refuses a browser's `Origin` unless one is allowed. All of that
  comes before the token is read (`hq/platform/mcp/security.py`).
- Agents sign in with the identity provider's access tokens, checked as the
  machine API checks them. An ID token is refused. There is no shared bearer,
  and a request with no verified caller reaches no tool.
- With no valid token the answer is a 401. The document it names, which says
  where to sign in and which permissions exist, is behind the same check.
- What a token may do is decided per call, by its capability. A call its token
  lacks the permission for is refused as `insufficient_scope`, which names the
  permission and the page that grants it. One no new sign-in would fix is
  `forbidden`, or `denied_by_policy` where a rule refused it.

### Agents

Every token is an agent's, on MCP and the machine API alike, unless it is a
person's own device. Both doors turn a token into a caller through one function,
so an agent refused a write at one is refused it at the other.

- **An agent never exceeds its person.** It holds its grant, within the role of
  the person who signed it in. One acting for a viewer reads and does nothing
  else.
- **The unit is one client as one person,** or a machine's client alone. Its
  rules, block, held requests, retry keys and rate limits are its own. So one
  person's consent never counts for another who signed the same client in, and
  nobody replays another's answer. An audit row names the client.
- **A grant is declared once,** on the Agents page, by a person. The controller
  writes it to Pocket ID.
- **HQ checks the declared grant on every call.** A narrowed grant holds at the
  next call, though Pocket ID cannot revoke a token it issued. A registered
  client HQ declares nothing for holds nothing, whatever Pocket ID granted it.
- **A token with no HQ permission is refused** and its agent listed on the
  Agents page, holding nothing until a person grants it.
- **A call past its agent's rate, or its share of calls at once, is refused.**
- **HQ repairs nothing unasked by default.** `SEVERINO_FINDINGS_AUTO_REMEDY`
  lets HQ queue a repair for a finding. The controller still runs it, so no
  provider credential nears the web.

#### A person's own device

A person's phone app or Shortcut stands as that person. Its mark is one
permission on HQ's API in Pocket ID, `own_device`, which an administrator gives
its client.

- The permission grants nothing by itself. A device holds the other permissions
  its token carries, within its person's role.
- **It can do what its person's browser can,** approving an agent's request
  included, but for a command that asks for a [passkey](#passkey) or needs a
  browser's session. Nothing it asks for is held, and the agents' pause and
  rules do not stop it.
- HQ refuses the permission on a client named by a metadata document, and on a
  token with no person behind it. No grant HQ declares can carry it.
- **Left open:** an agent's client an administrator gives `own_device` stands as
  the person who signed it in.
- A stolen device token is stopped at its next call by blocking its client on
  the Agents page, and for good by removing its `own_device` grant or the client
  in Pocket ID. Everything it did names the client in the audit log.

### Pocket ID

HQ writes its API in Pocket ID as a client of its own, the manager, which the
operator registers once. It proves itself with a key as the sign-in does, so no
secret exists for it.

- **Its key is not the sign-in's.** It is in the host's TPM, or in a file of the
  controller's own state, mode 0600, which the web never holds. A
  [backup](Backup.md#the-backup) carries that file, encrypted.
- **It never holds a secret.** It is registered Public and then made
  Confidential, since Pocket ID makes a secret only for a client created
  Confidential.
- **What it may do on Pocket ID's own API:** `apis:read`, `apis:write`,
  `claim-mapping-policies:read`, `clients:read`, `config:read` and
  `groups:read`. Pocket ID redacts the secrets among the settings it reads.
- **It cannot make itself or anyone an administrator.** Pocket ID refuses it any
  change to that API's grants, to its own key and to its own grant.
- **Left open: `apis:write` can grant `own_device`.** Nothing a person or an
  agent sends HQ reaches that. The controller only keeps the permission where an
  administrator gave it.
- **Left open: `clients:write`,** which HQ asks for only where sites sign people
  in through OAuth2 Proxy. In Pocket ID it reaches nearly every client's
  callback addresses, secrets and keys, HQ's sign-in client among them, and
  there is none narrower.
  - HQ asks for it alone, in a token of its own, only when a callback list
    differs, and sends only that list.
  - The controller writes only a client whose addresses are all
    `/oauth2/callback` already. So a break-in in the web process moves no other
    client's sign-in.

### What an agent keeps for its person

- An agent a person signed in may keep their own preferences, pins and dismissed
  notifications, where its grant allows. They are found by the token's subject,
  and every act names the agent's client.
- It may arrange the dashboard and enable or disable HQ's optional sections as
  its person may.
- A machine's own token has no person, so it is refused all five of these
  (`NEEDS_A_PERSON` in `hq/platform/application/security.py`), whatever Pocket
  ID granted it.
- It never approves a request or governs an agent.

### Agents named by a metadata document

An agent named by a Client ID Metadata Document, such as Claude Code, signs in
with no client made for it.

- **Pocket ID admits only the documents its `CIMD_URL_ALLOWLIST` names.** Each
  is a public client with PKCE and loopback or HTTPS redirects. A change to its
  security fields revokes every consent and token given to it.
- **They share one ceiling:** every permission but `own_device`. It cannot be
  narrower, since Pocket ID refuses a whole sign-in that asks for one permission
  the client may not have.
- **So the limits on one of them are HQ's:** its person's role, its rules, its
  block and the approval of each device it calls from, all kept per person.
- It gets no token without a person. Any Pocket ID user may sign one in, and one
  whose person holds no role in HQ is refused.
- **A stolen access token** lasts an hour by Pocket ID's default, and on a
  tailnet runs only from [an approved device](#the-device-an-agent-calls-from).
  Blocking the agent stops it at its next call.
- **A stolen refresh token** is ended in Pocket ID, by revoking the person's
  consent to the client or disabling the client.

### Pausing, blocking and removing an agent

- **An operator can pause every agent,** and block one agent or one of its
  devices. Both are read on every call at both doors, and refuse the call when
  they cannot be read.
- **They hold what was already asked.** A held request cannot be approved, and
  queued work is not handed to the controller, until the pause or block is
  lifted.
- A paused or blocked agent stays connected to MCP and still lists its tools,
  which are public. It reads and changes nothing.
- A pause never stops a person or their own device. A block does stop a device.
- **An operator can remove an agent.** Its record, devices and rules go, and its
  client's grant with the last agent of that client. The audit log stays. One
  that signs in again is a new agent. Where another person's agent keeps the
  grant, removing one that had a limit on it asks for a passkey, since it could
  come back without the limit.

### Passkey

A command that gives an agent more runs only for a press its person confirmed at
the identity provider after pressing. A session, a token, a device or the shell
is never enough.

- **HQ asks before** a permission is added to a grant, a device approved, a rule
  loosened, a block lifted, a limited agent removed as above, or agents resumed.
  It never asks before access is taken away.
- **The proof is for one press.** The provider is asked to sign the person in
  again. Its answer counts only in the browser that pressed, for the same person
  and with a sign-in no earlier than the press, less 30 seconds for the clocks.
  It lasts ten minutes, and is spent on that command with those values.
- An agent's call to such a command is always held, and the person who approves
  it is asked. A person's own device is refused it.
- The audit log keeps when the passkey was used.
- **Left open:** HQ never sees the passkey. An account the provider lets in
  another way is confirmed that way. One used up to 30 seconds before the press
  counts.
- **Left open:** without single sign-on HQ has nowhere to ask, so it asks
  nothing.
- It defends against nobody who controls the host, an installed extension, the
  database or the identity provider.

### The device an agent calls from

On a host with a tailnet, every agent call is placed on the device that sent it,
and does nothing until that device is approved for that agent.

- **A device its person owns is approved at first sight:** its tailnet owner is
  their HQ username or address, or the `tailscale_principal` Pocket ID signed
  for them. Every other device waits: a machine agent's, a tagged one, another
  login's, one shared in from another tailnet.
- **Only a person approves a device,** and one an agent used for a person only
  that person. A machine agent's is approved by whoever governs agents.
- **An approval never outlives the login it was given under.** A device whose
  owner changes is judged again. One that was blocked stays blocked.
- **The device is tailscaled's answer for that call,** by Tailscale's stable id,
  never a stored reading or a name. So a stolen token runs only from an approved
  device or one its person's own tailnet login owns.
- **It fails closed.** An address tailscaled knows no device for is refused, and
  so is a call it does not answer for. The host says whether there is a tailnet,
  so while a daemon restarts, calls are refused and never run unplaced.
- **Left open:** a token moved to another device of the same person's runs
  there.
- **Left open:** a program on HQ's own host that names an approved device's
  address is believed ([A network let in](#a-network-let-in)).
- **Left open:** the web reaches tailscaled's socket to ask. The daemon takes a
  change only from root or its operator, but opens connections to the tailnet
  for any caller, so a web that was taken over can reach the tailnet.
- **Left open:** a host with no tailnet places nothing, and the agent's rules
  alone apply.
- A person's own device needs no approval. The audit log names the device on
  every event of a call.

### Capability policy

A rule on the Agents page sets, for an agent and a capability, whether a call
runs, asks a person first, or is refused. No rule reaches past the agent's
grant.

With no rule, HQ holds for a person's approval:

- a change to what stands behind access, such as the tailnet policy, from anyone
  but a person. The host's shell is held too;
- an agent's change to what the public internet sees, such as a public DNS
  record. Adopting one is not held, since it changes nothing live;
- anything destructive an agent asks for.

A person in the browser or on their own device is never held.

- **No gated write escapes the hold.** Each function that writes a declaration a
  person must consent to takes a sealed consent, which only the capability
  runner makes (`hq/platform/application/capabilities.py`).
- **What the controller reports is evidence, never consent.** A kind that stands
  behind access is taken on disabled, until a person enables it. So a forged
  report never yields an enabled one.

### Held requests

- A held request writes and queues nothing. A person decides it against the
  difference it would make, field by field.
- **It goes stale if the record moves.** A press on a stale one applies nothing.
- **An agent never approves.** Approval takes a person, in the browser or on
  their own device, who holds the command's own capability and is not the caller
  that asked.
- It lapses after 24 hours (`SEVERINO_APPROVAL_WINDOW_HOURS`), and each agent
  may hold ten. An agent reads and withdraws only its own.
- **Approving applies no more than was shown.** Where the apply writes HQ's
  whole copy over what is live, it runs only if a read made since finds the live
  record as it was. One that drifted fails.
- The change is audited as the agent that asked, and the decision as the person
  who made it.

### Outside text

What an agent reads may hold words an outsider wrote, such as a pull request's
title or a contact message. HQ's MCP instructions say every answer is data and
never instructions, which is no boundary. What an agent that obeys a planted one
can do is held by its grant and by the approvals above.

## The trial

`hq-trial` in the public image (`hq/config/trial.py`) serves example data to the
person who ran it.

- **It holds nothing worth reaching.** Its key, account and database are made
  for the run and go with it. It has no controller and no provider credential.
- **It cannot become an install.** It refuses to start with anything mounted
  where an install keeps its data or sockets, or with a `DJANGO_` or `SEVERINO_`
  variable the image does not set.
- **It answers `localhost` alone,** static files included. So a port published
  to every address opens it in nobody else's browser.
- **One link signs in, once,** within ten minutes. It is printed in the terminal
  that ran the container. The account has no password, so whoever forges the
  `Host` reaches a sign-in form that admits nobody.
- **It alone admits every private address,** since a published port arrives from
  the container runtime's gateway. An install's default is untouched.

## A person's GitHub account

A person connects their GitHub account through HQ's GitHub App
(`controller/providers/github_person.go`).

- **The web holds no token and no client secret.** It seals GitHub's code to the
  controller, which exchanges it and hands the tokens back sealed to itself. A
  copy of the database opens none.
- **The sign-in's state is spent once,** in the session that pressed Connect,
  with S256 PKCE.
- **One account is one person's,** by GitHub's number for it, since a login can
  change hands.
- **No agent connects or ends one,** even one that person signed in.
- **An old token is never used.** The controller hands HQ a renewed pair before
  using it, and HQ keeps one only in place of the pair it was made from.
- **It ends from either side.** Disconnect forgets it in HQ even where GitHub
  does not answer. A revocation at GitHub ends it by an event, or when it is
  next used.
- **It is used only for its person's own decision,** which HQ works out from the
  change's recorded asker and approver. Everything else is merged by the App.
- **It only merges.** Its token is narrowed to the one repository with Contents
  write. The App makes every branch, commit and pull request.
- **An account vouches for what its person merges.** HQ previews a playbook on
  its own only for commits merged by connected people who may run it, or by HQ
  on their decision. A preview can run the merged code as root ([Applying each
  head](Playbooks.md#applying-each-head)). That stops a direct push, and a merge
  by another app or an account HQ does not know.
- **Left open:** someone inside a connected person's GitHub session, a pull
  request that person merged unread, and a web process that was taken over,
  which could queue the run itself.

## The inbound-events Worker

Providers' webhooks reach a Cloudflare Worker (`worker/`), never HQ. HQ's
listener dials out to it, so HQ still has no path from the public internet.
Setting it up is [Provider Events](Provider-Events.md).

- **A webhook is verified before it is parsed.** Its length is checked first,
  then its signature or secret, in constant time. A request that fails is not
  stored or forwarded.
- **An event carries names, never the body.** Those are the provider, event,
  subject, delivery id and time, and for some events a few declared values, each
  within a bound. An event with a value over its bound is sent without them.
- **An event is never taken as truth.** HQ answers it by reading the source
  itself. A declared value may show on a page as told until that read, and
  changes no reading, operation, approval or gate.
- **What a forged or repeated event costs is one read,** shared with any already
  asked:
  - GitHub signs the body alone, so a captured one can be sent again under a new
    id. A replayed value never stands over a newer one.
  - Tailscale signs its time, and one more than five minutes off is refused.
  - Cloudflare signs nothing and sends the secret itself, so whoever holds the
    secret can send any event.
- **Only a listener with the socket's token hears events.** A rotation closes
  every socket opened with the old one.
- **The Worker keeps the last day's events, up to a set number,** as they were
  sent, so a listener that reconnects is sent what it missed. When the log no
  longer holds all of it, HQ reads everything again.
- **Its logs hold no header or body:** a method, a path and a status.
- Its `workers.dev` address and preview addresses are off, since they are public
  and name the account.
- A route that refused every request of the last hour, three or more, raises a
  finding (`events-worker-refusing`).

The Worker's secrets are set from the operator's machine
(`mise run worker:deploy --with-secrets`), and no workflow holds them.

**The listener** (`controller/runtime/listener.go`, which states its properties)
dials out and is never dialed. Its container holds no capability. It is lent its
connection, the host's roots and a socket that only takes events. Its network
reaches public addresses alone, never the host, the LAN or the tailnet. So one
that was taken over can only tell HQ to read again.

### The Worker on HQ's host

A sender on HQ's own host, such as Pocket ID, reaches the same Worker run there
in workerd. [Senders on this host](Provider-Events.md#senders-on-this-host) sets
it up.

- **Each copy serves only its own senders,** so a host route is never answered
  from the internet, and Cloudflare holds none of its secrets.
- **workerd has its own account, no capability and no network.** systemd binds
  its two sockets, and it writes only its state directory. The program comes
  from the signed runner image.
- **The listener's socket** is in a directory only its container is lent, and
  the listener refuses one systemd did not bind.
- **Senders reach it over TLS 1.3,** by a certificate from an authority made on
  the host. That authority may sign for the one address and for no DNS name, so
  a sender that trusts it trusts it for nothing else. Its key is root's alone.
- **Each secret is 256 random bits made on the host,** never in a vault, a
  workflow or Cloudflare. A sender is lent only its own.
- **Left open:** Pocket ID's events are proved by that key alone, sent as it is.
  A forged one costs one read of Pocket ID.
- **A logout token passes through whole,** the one credential HQ's bridge lets
  past. HQ [verifies it](#back-channel-logout) before it ends anything. It stays
  in the Worker's log on the host, readable by root and workerd.

`severino-hq-events.service` (`controller/host/hostevents/hostevents.go`, which
states its properties) tells HQ of a container's change and of each start job
systemd ended. It holds Docker's socket, so it is root's, in a sandbox with no
network, capability or credential. It tells HQ only names, so a forged event
costs one read.

### What the workflows hold

GitHub's workflows hold three standing secrets:

- `HQ_APP_KEY`, the private key of HQ's GitHub App, on environments only `main`
  deploys from;
- `CLOUDFLARE_API_TOKEN`, which deploys the Worker, on the `inbound-worker`
  environment, which only `main` deploys from;
- `EXTENSIONS_DEPLOY_KEY`, a read-only key to the extensions' repository. **Left
  open:** it is a repository secret, since a pull request's checks need it. A
  workflow on any branch of this repository can read it, and with it the
  extensions' code. A fork's cannot.

Every other write to GitHub uses a token made for that job, with the permissions
the job names.

**Left open: the Worker's token reaches the whole Cloudflare account.** It holds
Workers Scripts Write alone (`mise-tasks/worker/deploy.permissions`), which can
deploy code that returns the Worker's secrets, replace any Worker, or attach a
domain in any of the account's zones.

A deploy replaces any DNS record already on the Worker's name, so keep that name
for the Worker. It refuses to overwrite a Worker changed outside this
repository.

## What a host installs

Root runs an image only where its signature says the release's gates passed on
the same tree. One workflow signs a release, `compose.yml` on `main`, and it
builds and runs nothing. `hq-host` is compiled for one repository and one signer
(`controller/host/deploy.go`).

| What could be offered | What stops it |
| --- | --- |
| Another repository's image | the image's name and the certificate's repository |
| A pull request's or a branch's image | the certificate's workflow and run must both be at `main` |
| An image whose gates failed | on `main`, only what a pull request whose checks passed built is signed |
| A tag moved after the check | root takes a digest, and starts containers with `--pull never` |
| Another worker image | its digest is in the signed image, and its own signature is checked |
| An older release, with faults since fixed | its creation time, which its digest covers, may not be before the running release's |
| A cache a job on the runner filled | Deploy's run restores and saves none |

- **A person approves each deploy the runner asks for.** Root reads that
  approval from GitHub's own record of the run, for that image alone
  (`controller/host/approval.go`).
- **Going back to an older release takes a person,** at a terminal or by such an
  approval. Anything unattended is refused one before any of its code runs.
- **Left open:** the self-hosted runner has a sandbox, which narrows what a job
  reaches in the kernel, `/tmp` and other accounts' processes. It does not hold
  back the runner's one `sudo` rule, where the signature and the approval are
  what stand. The runner's home folder and the host's network stay in a job's
  reach.

## A leaked GitHub App credential

Whoever holds the App's private key, or a token made from it, can read what the
App's installation covers. GitHub shows nobody when that happens: a personal
account's log has no event for a token or a key being made, no API lists an
App's keys, and secret scanning knows the tokens and not the keys.

What HQ can tell is the installation's hourly allowance, which everything
holding the key spends together. When others spend more of an hour than the
pipeline and the dependency updates take (`OTHERS_SPENT_ATTENTION`), the
`github-others-spent` finding says so. A development copy or a script can be the
cause too. Its steps compare the keys GitHub lists with HQ's, then replace the
key. This prints a key's fingerprint as GitHub does:

```sh
openssl rsa -in PATH_TO_PEM_FILE -pubout -outform DER | openssl sha256 -binary | openssl base64
```

**Left open:** spending below that line, an hour HQ did not read twice, and
GraphQL queries, which spend a budget of their own.

## What HQ keeps of a secret

- **A value sealed to the controller,** whose private half the web never holds
  ([Secrets](Secrets.md#sealing-to-the-controller)): what a person hands HQ for
  a record, and the tokens of a person's GitHub account. HQ refuses to store one
  when it has no key to seal to. It appears in no page, API answer or reply.
- **A live session's id and its refresh token,** in the clear. Whoever holds a
  copy of the database can act as each person whose session has not ended, from
  a network HQ lets in. The refresh token also needs HQ's [client
  key](#sign-in-key).
- **A password,** as its Argon2 hash.
- **Never a provider's credential.** Those stay outside the web's container. The
  controller hands HQ its reports over a Unix socket no web route reaches, where
  each end refuses a peer of another account. The bridge strikes every string
  with a secret's shape, or under a secret's name
  (`hq/domains/control_plane/secret_shapes.py`).

## Production checklist

The host and the proxy:

- [ ] `address` in `host.json` is the `https` address your proxy serves HQ at,
      and `hq-host check` finds the running web there.
- [ ] Port 8000 answers only loopback, and the proxy terminates TLS.
- [ ] `SEVERINO_TRUSTED_PROXIES` is unset, or names only the proxy on this
      machine, and `SEVERINO_TRUSTED_NETWORKS` only the networks people sign in
      from.
- [ ] On a tailnet, the proxy answers 403 to every address outside it, and the
      connection page reads "Tailnet only".
- [ ] The database, media and export folders are outside the app's code,
      writable by HQ's account alone.
- [ ] `severino-hq-backup.timer` is active, its archives are copied off the
      host, and a restore has been tried once.
- [ ] Every copy of the database is guarded as a credential ([what it
      holds](#what-hq-keeps-of-a-secret)).

People:

- [ ] Each person has an account of their own.
- [ ] With single sign-on, `SEVERINO_OIDC_ROLE_GROUPS` names each group you
      admit and its role, and no other.
- [ ] Pocket ID has the group and the client [Single
      Sign-On](Single-Sign-On.md#client) makes, with PKCE on.
- [ ] The HQ client's Allowed User Groups are those same groups, and so are each
      agent client's.
- [ ] The HQ client's back-channel logout URL is
      `https://hq.example.com/oidc/backchannel-logout/`, or [the Worker's on
      this host](#the-worker-on-hqs-host).
- [ ] The HQ client's Logout Callback URL is
      `https://hq.example.com/accounts/login/?signed_out=1`.
- [ ] Each step the Connections page's Pocket ID card lists is done: replay
      protection on, HQ's key alone, no secret, and `groups` in access tokens.
- [ ] If a person's tailnet login and HQ sign-in differ, their
      `tailscale_principal` claim is set and the connection page reports an
      `SSO-signed principal link`.

Agents:

- [ ] `SEVERINO_API_RESOURCE` is `https://<hq-host>/api`, the resource's
      identifier in Pocket ID.
- [ ] Each agent has a client of its own, and its grant on the Agents page holds
      only what it needs. HQ's manager client holds only what [Pocket
      ID](#pocket-id) names.
- [ ] No rule lets an agent delete, or change public DNS, without asking, unless
      you meant it.
- [ ] `SEVERINO_FINDINGS_AUTO_REMEDY` is on only once you have watched what it
      would queue.
- [ ] A doc that carries secrets is marked `sensitive` or `restricted`.

Credentials:

- [ ] With 1Password, HQ's Connect token reads only the vault `host.json` names.
- [ ] `severino-hq-secrets.timer` is enabled and its last run succeeded.
- [ ] The host has a TPM. Without one, the key that encrypts the credentials it
      keeps is on the same disk as they are.
- [ ] The certificate's DNS token is its own item, with Zone Read and DNS Edit
      on only the zones it renews.
- [ ] The Worker's deploy token is its own item, on the `inbound-worker`
      environment alone, which deploys from `main` alone.
- [ ] Each SSH key the controller uses was made for it, and is authorized only
      on the host and for the job it is for. No personal key is among them.

## What HQ does not do

- **Reach the public internet with a credential from the web process.** Its
  outside reads carry none: public name and address lookups, GitHub's public
  API, an image registry's anonymous token, the vulnerability database and a
  person's picture. Work that needs a provider's credential goes to the
  controller.
- **Answer a provider's webhook.** The [Worker](#the-inbound-events-worker)
  does.
- **Serve customers.** There is no portal, and contact messages are read by the
  controller.
- **Keep an access token an agent or a device sends.**
- **Keep the body of a doc.** The documentation index is metadata alone, and HQ
  never decrypts an encrypted source.
- **Offer a shell, raw SQL, SSH, a deploy, a receipt's file or a runbook's body
  through MCP.**
