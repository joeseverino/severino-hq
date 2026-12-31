# Security

## Who can reach it

- An internal app for its operator and the few people they let in, each
  holding a role ([Roles](#roles)).
- Reachable over Tailscale only, or from [a network its operator
  names](#a-network-let-in), with no path from the public internet.
- HQ states the tailnet-only rule itself as well as inheriting it from the
  network. The shipped `SEVERINO_TRUSTED_NETWORKS` default is Tailscale's IPv4
  and IPv6 ranges plus loopback, and leaves out RFC 1918 on purpose. A LAN
  holds printers, televisions and guests and is a boundary nobody maintains,
  and a host firewall that is the only thing enforcing the rule is one `ufw
  disable` from silently admitting all of it.
- Every URL requires a signed-in session except sign-in and sign-out
  (`/accounts/login/`, `/accounts/logout/`), the SSO handshake and the
  provider's back-channel logout (`/oidc/`), the
  container's probes (`/health/`), the browser's policy reports
  (`/csp-report/`), the icons a browser asks for at the root, and `/static/`.
  The machine API (`/api/v2/`) and `/api/mcp/` take a bearer token instead.
  `PUBLIC_SURFACE` in `hq/platform/core/tests/test_security.py` is the list.
- No public registration. New users are created via `manage.py createsuperuser`,
  or by a first sign-in the role settings admit.
- No Django admin. `django.contrib.admin` is not installed and nothing is
  routed under `/admin/`: it writes a model directly, with no capability,
  approval or audit attribution, and every write in HQ goes through the
  capability policy. A test holds that. An account's staff and superuser
  flags are shown in the account menu and the connection panel and authorize
  nothing; what a person may do is their role. A superuser the host's shell
  creates holds `operator` until a sign-in resolves its role.

## A network let in

An operator without a tailnet, or beside one, lets a network in by naming it
(`hq-host install --network`, kept as `SEVERINO_TRUSTED_NETWORKS` in
`host.json`). It takes the place of the tailnet as the boundary, so every device
on it, a guest's among them, is one that may try to sign in.

- **What it opens is the sign-in.** Before it signs in, an admitted device
  reaches only `PUBLIC_SURFACE` ([Who can reach it](#who-can-reach-it)) and `/static/`: the sign-in
  form, or the way to the identity provider, whether HQ is healthy, and files the
  public image holds. It reads no record. Once signed in, a person holds their
  role, on that network as on any.
- **An agent there needs a token.** The machine API and MCP both answer the
  networks let in, and take the same tokens. With none, a device learns from MCP
  where agents sign in and what they may ask for, and reaches no tool. To keep
  MCP to fewer networks, name them in `SEVERINO_MCP_ALLOWED_NETWORKS`.
- **What limits guessing there is the account and the address.** Five failed
  sign-ins within 15 minutes, for one name or from one address, bar that name
  from everywhere and that address for every name, until 15 minutes after the
  last failure (`hq/platform/core/throttle.py`). More devices win no more guesses
  at one account. A barred attempt is refused before its password is checked. A
  password holds 12 characters or more, and is not a common one, all digits or
  close to its account's name. Each failure is audited with its address.
- **What is left to an admitted device** is to keep a name it knows barred, by
  failing on purpose. [Single Sign-On](Single-Sign-On.md) ends that, and guessing at
  HQ, since the password form is then off.
- **No range can hold the internet.** `hq-host` refuses a network with any address
  that is not private wherever it is written: an option, an answer or an edit of
  `host.json`. An address that opens HQ from elsewhere is refused before any page,
  query or audit row.
- **A refused device learns nothing of this HQ.** One at a private address is told
  the command that lets a network in, in the same words everywhere: no
  network let in, no address, no name. One at a public address gets `Forbidden.`.
- **The proxy says who calls.** HQ listens on loopback alone and believes
  `X-Forwarded-For` from loopback alone, so the network's devices reach it only
  through the proxy on its machine. A proxy that sends no such header has every
  device count as the server, and one that passes on a header its client sent lets
  a device choose its address. Caddy sets it itself and ignores the client's.
- **A program on HQ's server is believed as the proxy is.** Any account there, and
  any container on the host's network, can open HQ's port and name itself any
  device. It still needs a password, a session or a token. Give shells and host
  networking there only to what you trust, or have the server's firewall keep the
  port to root and the proxy's account (nftables `meta skuid`).
- **A certificate Caddy signed itself** is trusted because each laptop was told to
  trust that Caddy's authority, whose key is on the server. Whoever holds the server
  can then sign for any site to those laptops. A certificate whose authority's key
  is kept elsewhere avoids that: one
  [you make](Install-Without-Tailscale.md#7-use-a-certificate-of-your-own), or one your
  own authority issued.

## Roles

A person holds one role, `PersonRole`, and its capabilities are the most they
or anything acting for them may do. The roles are named once, in
`hq/platform/application/role_choices.py`, and what each holds is declared
once, in `hq/platform/application/roles.py`:

| Role | Holds |
| --- | --- |
| `operator` | every capability, the host's and every extension's (`operator_capabilities`) |
| `viewer` | the reads: `read` and every extension's read capabilities, `read_sensitive_documentation`, and what changes only their own view: `show_demo`, which switches stand-in values on in their own browser, `set_preferences`, their theme and calendar choices, and `connect_account`, their own GitHub account |

What each subject holds, with `HELD_ONLY_AT` and `NEEDS_A_PERSON` applied on top:

| Subject | Holds |
| --- | --- |
| A person in the browser | their role's capabilities, as resolved at their last sign-in or renewal |
| An agent a person signed in (a token naming them in `sub`) | its grant, within that person's role as its token's `groups` resolve it |
| A person's own device (its client holds `own_device`) | its grant, within that person's role as its token's `groups` resolve it |
| A machine's own token (its subject `client-<client_id>`) | its grant, less a person's own settings, pins and dismissals |
| A person with no role, or a token naming one | nothing: a token is refused with 403 at either door |
| Any other token naming no person (its subject its client, or none) | nothing: refused with 403 at either door |

- A sign-in resolves the role from the identity provider's `groups` claim.
  `SEVERINO_OIDC_ROLE_GROUPS` maps each group HQ admits to a role
  (`admins=operator,family=viewer`), and its keys are the only groups
  admitted, so a person who should only read is put in a group mapped to
  `viewer`. A person in several holds the highest. Groups HQ's settings do
  not name are a refused sign-in, and a person HQ
  knows holds no role from then on: their open sessions, devices and agents, a
  token minted before that sign-in included, are refused at their next call. A
  `groups` claim that is missing or is no list is a refused sign-in too, and
  ends no role, since it says nothing of their groups.
- An entry naming a role HQ does not have stops HQ at start.
- The sign-in writes the role (`roles.assign`, the one place one is written)
  and audits a change, so a person moved to another group, or out of every
  one, holds what that gives from their next renewal.
- A token a person signed in resolves their role the same way
  (`roles.resolved`), from the `groups` claim the provider wrote into
  it when it minted it (`iat`). The newer
  of that and the role HQ keeps bounds the token, and HQ keeps it as a
  sign-in's (`roles.keep`, audited as the agent's), so a person who
  signs in only through agents has a current role too. A demotion
  reaches each agent at its next token, which is at most the client's
  access token lifetime away (60 minutes by default in Pocket ID), and
  the browser at once; removal from every group HQ admits refuses the
  next token, as it refuses a sign-in. A token minted before a later
  sign-in holds what that sign-in resolved, so an old token never takes
  a demotion back.
- The claim lets an agent do nothing its grant does not: it only
  narrows or widens the role that caps the grant, as the same groups
  would at a browser sign-in. The client can read the claim, which
  names its own person's groups. A token naming a person without a
  `groups` claim is not accepted (401 `invalid_token`), whatever role HQ
  kept: whether a sign-in asks for `groups` is the client's choice, so
  holding such a token to the kept role would let a client keep a
  demoted person's old one. The 401 makes an MCP client sign in again,
  asking for every scope `scopes_supported` lists.
- Pocket ID writes the claim into an access token only under a claim
  mapping policy that marks `groups` for the access token, and only when the sign-in was granted the
  scope the mapping is released with ([Setting up a
  client](API.md#setting-up-a-client)). The claim lists every group
  the person is in, each name up to 255 characters, so it grows the
  token by about four thirds of their length; HQ's server takes a
  request head of up to 16 KiB, so a person in more groups than that
  holds is refused.
- The Agents page names each agent's person, their role and when it was last
  confirmed. It splits its grant into what is in force, what HQ's settings
  hold back and what lies beyond its person's role, by the same rule its token
  is held to (`security.agent_grant`). For an agent a person signed in, it
  names what HQ offers within that role that the last sign-in did not carry,
  the set a refusal calls `insufficient_scope`, read from the grant HQ
  recorded (`AgentIdentity.granted`), so HQ needs no key to the identity
  provider.

### What a page reads under

Every page reads under `read`, and under the one capability it declares
beside it, and a signed-in person opens it only while their role holds both.
`read` is never replaced, since every page reads the records HQ draws around
it. A viewer opens every page that declares nothing, which is most of HQ, and
is refused the audit log (`read_audit_log`) and the calendar
(`read_calendar`).

- A view class declares its capability as `required_capability`. A page that declares
  nothing reads under `read` alone, never under nothing, and one that declares it
  empty (`hq_sdk.web.CapabilityRequiredMixin` left as it comes) is never served.
- The check is `LoginRequiredMiddleware`'s, before the view runs, so a refused
  page has read nothing. It answers with the 403 page, which names no
  capability and shows nothing of the page, and the refusal is recorded in the
  audit log.
- A route that answers without a session is not a page this rule holds, and
  authorizes its own requests. These are the routes marked
  `login_not_required`: the machine API, which refuses a token by its grant;
  health; sign-in and the identity provider's callbacks, the back-channel
  logout checking its signed token; CSP reports; the icons. A new one has to carry its own refusal.
- What a caller who has not signed in can make HQ write is declared where the
  code that writes is, with `hq.platform.core.write_bounds.writes`: each such
  route, and each of HQ's middleware, as writing nothing or under a named
  `Bound` (the sign-in throttle, the refused-credential coalescing, the
  handshake's session expiry, the arrivals' rows, the policy-report cap).
  `test_security.py` fails on one that declares nothing.
- A link leads only where its reader may go. `pages.offered` asks the rule the
  gate serves by, and every link asks it where its address is written: the
  `href` filter in a template (`<a{{ url|href }}>`), `page_parts.href` in
  Python. A link in a page's body, its trail or a table keeps its words and
  has no address, and a control or a nav item is not drawn. A template that
  writes an address by hand fails as it loads (`hand_drawn.SHAPES`).
- A reader is told only what the page a thing comes from would show them. A
  section or a figure that opens a list is left out when that list refuses its
  reader. The contact inbox, held requests, the calendar, runs, the audit log's
  latest entries and the records kept on a page of their own ask it as they are
  read (`pages.reads_page`, `Offering.tells`), so the dashboard, the bell,
  search, the API and MCP leave out the same things, and an agent is told no
  more than the person it acts for. A record that may not be told of answers 404.
- What a record says of itself stays: whoever opens its page reads its state and
  its latest changes, without who made them unless they may read the audit log.
- What a page offers to change is refused again by the capability its command
  requires, so a viewer who opens a page can do nothing on it a viewer may
  not.
- `PageReadCapabilityTests` walks the URL configuration, every installed
  extension's included, and holds that a person with no role opens no page and
  that every capability each page reads under is one an operator holds.
- `RenderedPageTests` opens, as a viewer, every address an operator's crawl
  finds and every page a viewer's own pages link to. An address that fails, or
  a link that does not open, fails it, and the extension check runs it over an
  extension's pages.

## What HQ enforces

### Signing key

The key that signs sessions and each request held
for approval is made on the host, of 256 random bits, by its first setup
(`controller/host/secretkey.go`). Its file is the web's account's alone, in
a directory only root enters, lent read-only to HQ's own web and to a
rehearsal's or a restore's. The controller is never lent it, and hq-host puts
it in no environment, process list or log line, and in a backup only inside its
encryption ([Backup](Backup.md#the-backup)). A new key,
as on a new host, signs everyone out and makes every request that waits for
approval stale. HQ does not start without one.

### Address

What HQ trusts follows from one value, `address` in
`host.json` (`SEVERINO_ADDRESS`), so no two settings can disagree. HQ
answers that name alone, for pages, the API and MCP, and any other is
answered 400. The address is the only origin a form may be sent from. A host
accepts only an `https` name, with no port or path, and refuses a
`host.json` that names none. HQ's health is asked at that name, so an HQ that
refuses it is not healthy and no deploy of one stands. HQ admits `127.0.0.1`
too, for its own machine. That opens nothing: a page
under another name sends that name, so DNS rebinding is still refused, and a
request that names `127.0.0.1` still passes the network and sign-in checks.

### Cookies and response headers

- With an `https` address `SESSION_COOKIE_SECURE` and `CSRF_COOKIE_SECURE` are
  on, and the cookies are named `__Host-sessionid` and
  `__Host-csrftoken`. The browser enforces the prefix: no other host or path
  under the domain can set a cookie of that name, so a session cannot be
  planted by a neighbor for HQ to read back.
- `SECURE_CONTENT_TYPE_NOSNIFF`, `X-Frame-Options:
  DENY`, `Referrer-Policy: same-origin`, `Cross-Origin-Opener-Policy:
  same-origin` and `Cross-Origin-Resource-Policy: same-origin` enabled. The
  static mount sets the last two itself, because it sits above the Django
  middleware that sets them everywhere else.
- Answers are compressed (`hq/config/asgi.py`), so BREACH
  applies: a compressed page reflecting input beside a secret leaks it through
  its length. Each secret a page carries is fresh per response (Django masks
  the CSRF token, the CSP nonce is new each time), the session cookie is never
  in a body, and the rest is the operator's own data behind SameSite=Lax
  cookies on the tailnet. Nothing pads a body, so none of this leans on one.

### Who sent a request

- Who sent a request, and over which scheme, is decided once, before any
  route. Uvicorn's `ProxyHeadersMiddleware`, applied in `hq/config/asgi.py`
  (`ForwardedCaller` in `hq/platform/core/network.py`), reads
  `X-Forwarded-For` and `X-Forwarded-Proto` only from a peer in
  `SEVERINO_TRUSTED_PROXIES`. It resolves the chain from the right to the
  first hop that is not one. The network gate, the sign-in lockout, the audit
  log and `request.is_secure()` all read that result; from any other peer the
  headers change nothing. The server itself reads none (`proxy_headers=False` in `hq/config/serve.py`).
- An `https` address also turns on the redirect that keeps the plain port
  HQ binds from being a second way in: a request a trusted proxy did not
  forward as HTTPS is sent to the canonical name. Only `/health/` is exempt:
  the image's healthcheck asks it on a Unix socket, with no proxy in front.
- Forwarded identity is accepted only from the exact addresses in
  `SEVERINO_TRUSTED_PROXIES`. Keep this list to loopback when the reverse proxy
  is co-located. A Tailnet range belongs in `SEVERINO_TRUSTED_NETWORKS`, not in
  the proxy allowlist: a Tailnet peer is an admitted caller, not automatically
  an authority allowed to name some other caller.
- Identity systems may issue unrelated names for one person. Pocket ID can
  assert the association in its signed ID token: add a user custom claim named
  `tailscale_principal` with a string value such as `"operator@passkey"`.
  HQ keeps that claim on the person at each sign-in (`LinkedAccount`,
  provider `tailscale`) and compares it with the requesting device's Tailnet
  owner, for a single sign-on session and for an agent's device alike
  (`linked_accounts.tailnet_agreement`). HQ accepts exact equality or that
  signed association; it does not infer identity from similar usernames.
- The connection inspector joins the live request to cached Caddy and
  Tailscale observations. It distinguishes the node serving HQ from the
  node whose daemon made the Tailnet observation, and calls the path an
  HQ-to-caller peering only when those independently resolve to the same node.
  The node keys, handshake age, endpoint and counters remain observer-relative;
  missing placement evidence stays visibly unverified.

### Content Security Policy

- Django's native Content Security Policy middleware enforces same-origin
  assets, no object embedding, and no framing.
- Scripts are admitted by nonce alone. `script-src` is the response's nonce and
  `'strict-dynamic'`, so a browser that supports it ignores `'self'` (kept for
  one that does not). A same-origin file, a receipt or any static file, cannot
  run as script from markup HQ did not write.
- Every `<script>` a template renders carries `{% csp_nonce_attr %}`, held by a
  source test over every template; a script a nonced one adds is trusted
  through it. Application JavaScript is external. A regression test rejects
  inline scripts and event handlers before they can weaken the policy.
- Style elements come only from HQ's own sheets: `style-src-elem` is
  `'self'`, so a `<style>` injected into a page, whose selectors could read
  it, draws nothing. `style-src-attr` admits inline attributes only while
  Safari reports a violation for every `<select>`; HQ writes none
  ([Design](Design.md), "No page writes a style").
- The policy also requires Trusted Types. Assigning a string to `innerHTML`,
  `outerHTML`, `srcdoc` or a script URL throws instead of parsing, so a
  DOM-based XSS sink cannot execute even if one is introduced.
  `trusted-types 'none'` means no policy can be declared to opt back out. It
  costs nothing, because every node a script adds is a clone of a
  `<template>` the server drew, filled through `textContent`.
- The API reference at `/api/docs/` is the one exception. The vendored Scalar
  bundle (`static/vendor/scalar`, version and SHA-256 in `UPSTREAM`, checked by
  a test) renders through `innerHTML`. Its policy is derived from the main one
  beside its view (`hq/platform/api/reference.py`). It keeps scripts to the
  nonce and `'strict-dynamic'` with no inline code or `eval`, and fetches
  nothing off-origin. It admits inline style elements, with no nonce:
  the bundle's CodeMirror writes a `<style>` that cannot take one, and the
  page shows only HQ's own registry.
- Violations are reported back. The policy carries `report-to` and `report-uri`
  pointing at `/csp-report/`, which records the directive, what was blocked and
  the reporting address to the audit log. A directive is recorded only when
  HQ's policy governs it, what was blocked is kept as an origin or a CSP
  keyword (`inline`, `eval`, `data`), one whose source file or blocked address
  is a browser extension's is not recorded, the same complaint writes one row an
  hour, and every complaint together writes at most `CSP_REPORTS.rows` an hour. It is the only way HQ learns
  that a directive enforced in someone else's browser has stopped holding.

### Signed cookies, HSTS and sign-in on every route

- HQ keeps Django's default `SIGNED_COOKIE_LEGACY_SALT_FALLBACK = False`, so a
  signed cookie made with the older, ambiguous salt derivation is refused.
- HSTS is always sent, for a year, including subdomains. Preload is off:
  it is slow to undo and meaningless for a name the public internet cannot
  resolve.
- Django's `LoginRequiredMiddleware` (`hq.platform.core.middleware` adds extensions'
  token routes) redirects anonymous users to login for every view not marked
  `@login_not_required`. `RouteExposureTests` asks for every route without a
  session and holds the public ones to a reviewed list.

### Receipt files

- Stored at `SEVERINO_MEDIA_ROOT`, **outside the app code directory**.
- Filenames are randomized (UUID), not user-supplied.
- Storage's `base_url` is `None`: there is no public URL for these files.
- The `receipts:file` view requires authentication, streams the file, sets
  `X-Content-Type-Options: nosniff` and `Cache-Control: private, no-store`,
  and audits the view.
- The `receipts:picture` view, the `<img>` a receipt's page draws, answers
  the same way but only for a file stored as an image type a browser draws
  (`PICTURE_CONTENT_TYPES`), inline, and is not audited: it is part of the
  page view, which HQ does not record. A PDF is a link to `receipts:file`,
  never framed, since `frame-ancestors 'none'` and `X-Frame-Options: DENY`
  refuse HQ framing its own responses.
- Uploads are content-type-filtered (`hq/domains/receipts/validation.py`) and
  capped at 15 MB.

### Audit log

- Audit log on every create / update / delete (via signals), plus login,
  failed login, logout, upload, export, and import events, and refusals. An
  authenticated caller's refusal gets its own row; rejected credentials are
  counted per surface, source and reason per minute. Credentials are never
  recorded, nor is what moved in a field HQ derives for its own use (declared
  `editable=False`: a digest, a generation, a lease).
- Every machine read of the audit log (the `audit` resource, search, the
  dashboard's recent activity) keeps each row about a doc its reader may not
  read, and withholds its words: the doc's ID, title, record id and message
  (`audit_specs.told`). Text search never finds such a row, and no sort places
  it by what it says. The reader still learns that some doc changed, when, how
  and by whom. A doc since removed is withheld, since nothing says it was
  safe. A sentence another record's row stores is told as written, so one that
  quotes a doc's title says it, as that record itself does.
- Routine machine events (a connection probed by a sweep, work HQ asked itself
  for that changed nothing, the figures it kept of its own release) are deleted after
  30 days (`SEVERINO_AUDIT_ROUTINE_DAYS`) by the daily `audit.prune`
  job. Only the types listed in `hq.platform.core.audit.ROUTINE_EVENTS` are eligible, and
  only when no user is attached. Logins, refusals, settings changes, deletions
  and every change to a resource or credential are kept indefinitely. The
  same job deletes an automation proposal past that window unless it is the
  newest or the one adopted now; each adopted
  catalog is kept, so the history of what HQ ran from stays whole. It deletes
  the routine jobs and runs themselves too, except the newest of each kind and
  any that a workflow, an approval, a scan result or a kept audit row names.
- The audit log is append-only by SQLite's own rule
  (`hq/platform/core/append_only.py`). Three triggers refuse an UPDATE or
  DELETE of an audit row, and an INSERT that would replace one (SQLite's
  REPLACE deletes with no DELETE a trigger sees), from every write path (the
  ORM, raw SQL, a shell).
  They let through three changes: the prune above, a deleted user's
  `SET_NULL`, and a coalesced refusal's count, which only grows, and its last
  time, which only moves forward. The triggers are installed after every
  migrate, so a migration that rebuilds the table gets them back, and
  `test_append_only` holds that no write path changes or removes a row. A
  test's flush lifts them, and a production flush is refused.
- Each row says who acted in its own text (`actor`, `interface`, stored
  columns over its metadata), and a signed-in user's row names them there
  too, so a deleted account's rows still say who it was.
- Each committed audit event, and each recount of a refusal, is also written
  as one JSON line on the `severino.audit` logger with the row's id and
  request id. The line goes out once the write commits, never for one rolled
  back, so the container's output holds a copy outside the database.
- Every capability's audit events name its caller: the capability runner
  sets the actor, interface and capability name for whatever the handler
  records (`_run` in `hq/platform/application/capabilities.py`).

### Sessions and request IDs

- Sessions are database rows with a 12-hour age. The daily
  `sessions.clear` job runs Django's `clearsessions`, which deletes the ones
  past their expiry.
- Request-user attribution uses an ASGI-safe context variable, preventing one
  concurrent request's identity from leaking into another request's audit row.
- Each request's id is generated by HQ, never taken from the caller: it is
  the operation id of every audit row the request writes, and it is on every
  JSON log line, which records no query string or request body. With a trace
  endpoint set in development, it is also the request's trace id. It is the
  chain id (`AuditLog.trace`) of every row of the work the request queued,
  so the audit log reads that work as one event.

### Errors

- An error a request logs with its traceback is also kept in HQ with that
  request's id (`hq/platform/core/server_errors.py`, a handler on the root
  logger), each distinct failure once, the first under the request's id and
  each other under an id of its own: its method and path without the query, who asked, the exception
  and the traceback the log line carries, never a frame's values. The
  exception's own message is kept as it was raised, in the message and the
  traceback alike; only a validation failure is summarized, without the value
  sent. The newest
  `KEPT` are kept and each write deletes the rest. A failure to keep one is
  logged and dropped, so the request's answer never changes, and a
  speculative request keeps nothing. A traceback can carry configuration and
  data, so System, Errors and the `server_errors` read take `read_audit_log`,
  as the audit log does, and the 500 page links its request id to the error's
  page only for a reader who may open it. A section HQ could not read is
  told only to a reader who also holds `read_audit_log`, since it says the
  error's own words.
- A tool the controller runs, locally or over SSH, that exits non-zero
  reaches HQ as its step, its exit code and the last line it wrote to stderr
  (`Commands.result` in `controller/providers/commands.go`). That line is
  clipped and has every secret the controller learned struck
  (`runtime.LastLine`, [Architecture](Architecture.md#the-controller)), then
  shows on HQ's pages and to agents as the failure's reason, so a value the
  tool prints that the controller never learned shows with it. Nothing else
  the tool writes to stderr leaves the controller.

### Health checks and the database

- Anonymous liveness and readiness probes disclose only component state;
  readiness fails on database, migration, or writable-storage problems.
- SQLite is opened with `journal_mode=WAL`, `foreign_keys=ON`,
  `synchronous=FULL` and `transaction_mode=IMMEDIATE`: writers queue instead
  of failing, and a power cut cannot undo a save HQ already reported.

### Passwords and single sign-on

- Password validators require min length 12 and reject common/numeric-only
  passwords.
- Optional Pocket ID / OIDC SSO is supported. HQ admits a person in a group
  `SEVERINO_OIDC_ROLE_GROUPS` names, gives them that group's role
  ([Roles](#roles)), and binds the identity to a Django user by the token's
  issuer and `sub`. One subject is one user, and one account elsewhere one
  person's (a unique `LinkedAccount` login per provider).
- With SSO on, password sign-in is off. An operator with host access can enable
  it again (`SEVERINO_PASSWORD_LOGIN_ENABLED`) as the break-glass path.

### Roots

The web and every controller pass verify a server's
certificate by the roots HQ's host trusts, the file `update-ca-certificates`
writes (`/etc/ssl/certs/ca-certificates.crt`), lent read-only as each starts.

- Only root adds to that file, so nobody else on the host, and nobody in HQ,
  widens what HQ trusts. It holds certificates alone, never a private key.
- An authority of your own vouches to HQ for every name it can sign, as it
  does to every program on that host. One made for your names alone
  (`nameConstraints`) is held to them.
- No setting turns verification off, and a certificate no root there signed is
  refused.

### Session renewal

A session renews with the provider every 15 minutes, in whichever request
finds it due (`oidc.HQSessionRenewal`), with the refresh token its sign-in
was granted.

- Every check of a sign-in runs again (the token, the claims, the role, the
  same person), which is how a demotion takes effect. Anything refused, by
  the provider or by HQ, ends the session at once, as does having no
  refresh token.
- HQ never asks for `offline_access`, so the token dies with the provider's
  session. A provider that does not answer ends a session it has not
  confirmed for an hour (`oidc.CONFIRMED_WITHIN`).
- One request renews, taken by a conditional update, so two never spend one
  token. A prefetch renews nothing.
- The token is kept in a row that goes with its session (`SessionGrant`).
  No log, page or API answer holds it, and it is no use without HQ's client
  key.

### Back-channel logout

Pocket ID's back-channel logout ends a person's HQ sessions the moment
Pocket ID ends theirs: it posts the logout token to the events Worker on
HQ's host, which forwards it whole ([The Worker on HQ's
host](#the-worker-on-hqs-host)), and a provider HQ's network gate admits
may post it to `/oidc/backchannel-logout/` instead. Either way HQ checks
the logout token as every token (`decode`: its `typ` `logout+jwt`, HQ's client as the
audience, `exp`, `iss` and `aud`), then its back-channel logout event, a
`sub`, a `jti` and no `nonce`.

- Each sign-in and renewal keeps the ID token's `sid`, Pocket ID's session,
  in HQ's. A token with a `sid` (one device signed out, a device revoked,
  each session of a "sign out everywhere") ends the HQ sessions signed in
  from that one, and any that kept no `sid`, since HQ cannot tell they are
  not it.
- A token with only a `sub` (the person disabled or removed, or out of the
  group the HQ client allows) ends every session of theirs.
- The account and its password, kept for break-glass, are untouched. The
  sessions end through the `session.sign_out` capability, run by HQ itself
  with the token's `jti` as its retry key, so a redelivered token acts once
  and the act is audited. Its `end_sessions` capability is held only at the
  internal interface (`HELD_ONLY_AT`), so no person, device or agent signs
  anyone out through it. A token HQ refuses is a 400, which Pocket ID does
  not retry; an unknown subject is a 200.

### Demo data

Demo data (`appearance.demo.set`) lives in one browser's session, so its
`show_demo` capability is held only by a person (`HELD_ONLY_AT`): no agent
is offered it, a device is refused it for having no session, and it ends
with the session. While it is on, a field declared private
(`private_fields.py`) reads as a stand-in, and none is ever stored: commands
run on the stored values (`demo_mode.stored_values`), an edit of a record that
holds one is refused, and the database refuses every write outside a command
(`StandInsShown`) and every query that answers with a private column alone
(`RawPrivateRead`).

### Sign out

Sign out (a POST; a GET is refused) ends Pocket ID's session as well as
HQ's. The library's `OIDCLogoutView` sends a session signed in through the
provider to its end-session endpoint (`end_session_url`) with the ID token
as `id_token_hint`, HQ's `client_id`, and the signed-out login page as
`post_logout_redirect_uri`; a session with no ID token (a password or CLI
sign-in) is signed out of HQ alone. So the ID token is kept in the
database-backed session (`OIDC_STORE_ID_TOKEN`). That is safe because HQ
accepts no ID token as a credential: it reads one only from its own exchange
with the provider's token endpoint, and every door a caller presents a token
to asks for an access token's `typ` (`decode`).

### Which account a sign-in opens

- Only an address the provider verified (`email_verified` true) introduces a
  subject to an account no subject is bound to yet. A username, or an address
  the provider has not verified, finds no account. After the first sign-in the
  subject alone decides. HQ asks for the `email` scope on every deployment.
- So a local admin who should get SSO carries the address Pocket ID verified
  for that person. When a deployment's Pocket ID leaves addresses unverified,
  that person's first sign-in creates an account of their own.
- An account keeps only a verified address: a new one made at first sign-in
  holds none when the provider has not verified it, and an unverified change
  is not copied onto an existing one.

### Token checks

HQ checks every token it is handed in one place (`decode` in
`hq/platform/application/tokens.py`), the browser's ID token and an agent's
access token alike. It checks the algorithm, the issuer, the audience (HQ's
client for an ID token, `SEVERINO_API_RESOURCE` for an access token), `exp`, `iss` and `aud`
required, and the header `typ` of that kind of token. Each kind has its
own algorithm, as Pocket ID signs them: an ID token the sign-in client's
(`OIDC_RP_SIGN_ALGO`), and an access token its API's, which HQ declares
(`signing` on `pocket_id.api`, ES384) and the controller writes. An access
token is verified by the algorithm the last apply read Pocket ID signing
with when the token was issued, the one before for a token issued before
the apply changed it, so no token is refused across a change and none is
taken by an algorithm Pocket ID was not using. ES384 is P-384, which
Pocket ID's form ranks above ES256; its ML-DSA algorithms are out, since
PyJWT has none. An ID token for
several parties is accepted only when HQ's client is its `azp`. Both read the
provider's signing keys from the one store HQ reads at start and hourly,
sooner while it holds none (`KEYS`), never on a request. A token naming a key not held is refused and
asks for a read, so a sign-in it stops succeeds when the person tries again.
Pocket ID publishes a key only once it signs with it, so the first agent
call after an apply changed the API's algorithm asks for a read too,
ahead of the first token signed with the new key.

A token's lifetime is the identity provider's to set. HQ requires `exp`,
`iss` and `aud` and refuses an expired token, with
`SEVERINO_API_LEEWAY_SECONDS` of clock skew, but sets no maximum lifetime
of its own.

### Sign-in key

HQ's client proves itself at the provider's token
endpoint with a key (RFC 7523 `private_key_jwt`, as RFC 9700 §2.5
recommends for a confidential client). No client secret exists, in HQ's
settings, the vault or the provider. What holds the key is the host's
choice, `signer` in `host.json`, which `hq-host run-web` hands HQ as
`SEVERINO_CLIENT_KEY` on every start. A `host.json` that does not read stops
`run-web`, and an empty or unknown value stops HQ (`hq.E114`), so neither
is taken for a key file. Its properties:

- Each assertion names HQ's own address as its issuer, HQ's client as its
  subject and the provider's issuer as its only audience, so it is good at
  that provider alone, for that client alone. The issuer is a URL because
  Pocket ID trusts a federated credential's issuer by its URL, and the
  subject is what names the client. It lives one minute and carries a random `jti`, which
  the credential's replay protection refuses a second time. A session's
  renewal proves the client the same way.
- The provider pins the public half on the client, never a JWKS URL, so
  nothing HQ serves changes what it trusts. The public key reveals nothing
  secret, and `manage.py sign_in_key` prints it without a sign-in, with
  the issuer, subject and audience to register beside it.
- A stolen key lets its holder authenticate as HQ's client at the token
  endpoint, and no further: a code it could redeem is issued only to HQ's
  callback and needs the PKCE verifier HQ keeps in the browser's session,
  and nothing grants HQ's sign-in client anything on an API. It stays
  usable until its public key is removed from the client, which ends it at
  once.

#### TPM

On a host whose `host.json` names a signer, the key is
made in the host's TPM and never leaves it:

- Only `sudo hq-host sign --provision web` makes it, never a request. It
  is ECDSA on the strongest of P-521, P-384 and P-256 the TPM lists
  (ES384 on a TPM with P-384 and SHA-384), with FixedTPM, FixedParent,
  SensitiveDataOrigin and sign only, no authorization value and no
  persistent handle. Its file in `/var/lib/severino-hq/sign/<client>` holds what
  the TPM wrapped under the TCG's storage root key, derived again from
  the owner seed on each use, so only this TPM loads it. Each use reads
  the key's public area back from the TPM and refuses one without those
  attributes.
- `hq-host sign --serve` mints each assertion whole: issuer,
  subject and audience from `host.json`, its times from the host's
  clock, a fresh `jti`, 60 seconds of life (`ClientAssertionSeconds`,
  which HQ declares once for its web, the signer and the controller), to
  which Pocket ID adds 30 seconds of clock skew
  (`backend/internal/oidc/federated_client_auth.go`): so where the
  credential's replay protection is off, a captured assertion is good
  for up to 90 seconds. The caller sends one word, so
  no container can have bytes of its own signed, which would be the key
  exported in all but name. Each answer is one journal line (client,
  request, kid, jti, exp, outcome), never the assertion.
- Each client's signer runs as an account of its own, never root
  (`severino-hq-signer-web`, `severino-hq-signer-controller`, from
  `deploy/sysusers/severino-hq.conf`), which alone owns that client's key
  directory and reaches the TPM through the `tss` group. Its services see
  the file system read-only, keys included, with no capability; only
  `hq-host sign --provision` and `--renew` write a key, run with sudo,
  and each gives root up for that account before it touches the TPM or
  a key. A flaw in the signer reaches one client's key, and neither the
  other's nor Docker's socket, the rendered secrets or anything else root
  owns. Only the signer's services open `/dev/tpmrm0`: that device under
  a closed device policy. Neither container holds the device or a key.
- Each client has its own socket (`severino-hq-sign-web.socket`,
  `severino-hq-sign-controller.socket`) in a directory of its own, and
  its service serves that client's key alone. What decides who reaches
  a socket, in order:
  - the group: the socket (`SocketMode=0660`) and its directory
    (`0750`) are root's and open to one group each
    (`severino-hq-sign-web`, `severino-hq-sign-controller`), which only
    that client's container is given (`docker run --group-add`, the
    directory's own group). The web and the controller run as the same
    account, so the kernel, not the account, keeps the web from the
    manager key, and keeps the automation and Renovate containers from
    both;
  - the mount: only that client's container mounts the directory, and
    read-only;
  - the account: the signer answers only a peer the kernel names as the
    containers' account (`SO_PEERCRED`), so another account that holds
    the group all the same is refused.
- No caller can unlink a socket or bind one of its own in its place:
  only root writes the directory. So the answer a container reads is the
  one its own signer's service gave, and the public key the Connections
  page shows to register, once HQ reads that the client lacks it, is the
  TPM's, while HQ's web process itself is not compromised. A web process that is draws its own page; the
  registration `hq-host sign --provision` prints on the host is the one
  to trust.
- `hq-host sign --provision` and `--renew` first remove, as root, every
  file that held that client's key before the TPM did (the web's
  `sign-in-key.pem` on the data volume, the controller's seeds in its
  certificate state), and print each one's key id, which the operator
  removes from the client's credential at the provider. Nothing reads
  those files once the host names a signer. A backup made before still
  holds them, which is why their keys come off the provider.
- What the TPM stops: once those keys are off the provider, a copy of
  the disk, a backup, a snapshot of the VM's disk, or anything that reads
  files, carries no key that signs for HQ, and the TPM's key cannot be
  exported. What it does not stop: root on the running host, or anything
  that reaches a signer socket, has assertions signed while it holds
  that reach, and an administrator of the hypervisor holds a virtual
  TPM's state. Removing the public key at the provider ends a misused key
  either way.
- A limit HQ does not settle: ECDSA reveals its key when one nonce signs
  two digests, and whether a virtual TPM restored to an earlier state
  can draw a nonce it drew before depends on how its `TPM2_Sign` draws
  one, which HQ has not seen stated for any hypervisor. So the host's VM
  is never reverted to a checkpoint, or cloned, with its virtual TPM's
  state while it holds a key. The vendor's statement of how its virtual
  TPM draws an ECDSA nonce, or signing one digest twice from one restored
  checkpoint and comparing the two signatures' `r`, would settle it.
- A key the TPM refuses with `TPM_RC_INTEGRITY` or `TPM_RC_PARENT` (a
  cleared TPM, a rebuilt VM, a file from another host) is the only one
  HQ calls no longer loaded: the Connections page and the audit row of a
  refused sign-in say so with the command that renews it. Any other TPM
  error is tried again by the next request. The sign-in page itself says
  one fixed sentence.
- No page asks the signer: the web reads what holds its key as it
  starts and keeps that answer, and each sign-in corrects it from what
  the signer said, a refusal or the key id its assertion names. A page
  the web serves before it has read the signer says so.
- A key provisioned or renewed is shown at once. Its probe's end
  (below) reaches HQ through the host's event reader as an event naming
  only the probe's unit and how it ended: the web's reads its signer
  again on a job of its own, and the controller's makes due the
  reconcile that reports the manager's key, which the controller's next
  pass asks of its own signer. Neither event carries a key, and nothing
  but each client's own signer reads one; a forged event costs one
  read.
- `severino-hq-sign-probe@.service` proves, for each client as its
  signer's account, at boot, on each install and whenever that client's
  key directory changes (`severino-hq-sign-probe@.path`, so a
  `--provision` or `--renew` is proved at once), that the TPM still
  signs with a key it makes and discards and loads that client's key
  with those attributes, from a file its account alone may read,
  changing nothing. It leaves one line, which `hq-host check` prints
  beside each signer's account and groups and the owner and mode of its
  key and socket directories. The check fails where a signer is named
  and the host has no TPM, its account may not open the device or enter
  its key directory, or the key is not yet provisioned, each with the
  command that fixes it, and tells a host with a TPM that keeps its
  keys in files so, without failing. An operator's `hq-host install` waits on each probe and
  fails with what a failed one said, but for a key not yet
  provisioned, which it prints as the next step with its command.
- To renew: `sudo hq-host sign --renew web` makes a new key in the old
  one's place, which stops signing at once, and prints its
  registration. Sign-in (or the manager's calls, for `controller`) fails
  until its public key is in the same credential's key list, since
  Pocket ID checks an assertion against the first federated identity
  whose issuer matches (`backend/internal/model/client.go`); add it
  there, then remove the old.

#### Key file

- On a host whose `host.json` names no signer, or that has none, the web
  process makes the key the first time it needs it (a sign-in, or
  `manage.py sign_in_key`) and keeps it in its own state, beside the
  database (`OIDC_RP_CLIENT_KEY_PATH`, `/data/sign-in-key.pem` in the
  image), mode 0600, owned by the account HQ runs as. It is never in the
  image, the rendered environment, a backup or the controller's state, so
  sign-in does not wait on the controller, and the controller's manager key
  ([Pocket ID](#pocket-id)) is a different key, which this path never
  reads. Root on the host can read the volume, as it can the database.
- That file's algorithm is ES512 (P-521), read from its curve. Pocket ID
  verifies ML-DSA-65, but PyJWT,
  which signs HQ's tokens, has no ML-DSA algorithm (`get_default_algorithms`
  in `jwt/algorithms.py`), and P-521 is the strongest curve both sides
  carry.
- To rotate: delete the file and run `manage.py sign_in_key`, which makes
  a new key, then replace the public key on the client. HQ reads the file
  at each sign-in, so nothing restarts. A restore from backup makes a new
  key the same way, since no backup holds it.

### The MCP endpoint

- The `/api/mcp/` Streamable HTTP endpoint is a separate security boundary,
  reached through the TLS proxy like every page. Uvicorn binds loopback only,
  and the caller is the address the proxy saw, as the forwarded-header
  middleware above resolves it for every route.
  The door admits only a caller on a network HQ lets in, or on those
  `SEVERINO_MCP_ALLOWED_NETWORKS` names in their place, checks an explicit
  Host allowlist, and rejects browser Origins unless allowlisted
  (`NetworkGate` in `hq/platform/mcp/security.py`). The gate is HQ's because
  the MCP SDK's transport security never judges the caller's address and runs
  only after authentication.
- Agents authenticate to `/api/mcp/` with identity-provider access tokens, verified
  as the machine API verifies them, so each agent is its own attributable,
  revocable principal. There is no second credential and no shared static
  bearer, and a request with no verified caller reaches no tool.
- `/api/mcp/` answers as the MCP authorization spec asks. With no token, or one HQ
  did not verify, it is a 401 whose `WWW-Authenticate: Bearer` carries
  `error="invalid_token"` where a token was sent (RFC 6750 section 3.1) and
  `resource_metadata`: the RFC 9728 document at
  `/.well-known/oauth-protected-resource/api`, behind the same gate, naming the
  OIDC issuer as the authorization server and `SEVERINO_API_RESOURCE` as the
  resource a token must name, with HQ's permission keys as `scopes_supported`
  so a native sign-in asks for them, and `groups` and `email`, whose claims say the
  person's role ([Roles](#roles)). A verified token that grants no HQ permission
  is a 403 `insufficient_scope` naming `scope="read"`, on both doors. An
  identity scope a sign-in asks for (`openid`, `profile`, `email`, `groups`,
  `offline_access`) is never an HQ permission, so a token holding only those
  is refused, and the Agents page counts none of them. The
  MCP SDK's own pieces answer the 401 and serve the metadata
  (`BearerAuthBackend`, `RequireAuthMiddleware`,
  `ProtectedResourceMetadataHandler`); the 403 is HQ's, since the SDK's asks
  for every scope it is given where HQ asks for any grant.
- The 401 names no `scope`. A client asks first for the scope a challenge
  names, so with none it asks for all of `scopes_supported`, which Pocket ID
  needs: it refuses a whole sign-in that asks for one permission the client
  was not given. The SDK's `required_scopes` would also make every name
  listed a requirement of every request.
- No scope is required at the door: what a token may do is decided per call
  in the capability layer. A capability missing for one tool is that call's
  MCP error result, never an HTTP 403, so a client stays connected for the
  tools it may use.
- A call refused only because the token lacks a permission its person holds,
  and an agent's token could carry (`agent_grantable`), is `insufficient_scope`,
  with that permission in `error.details.scope`, the Agents page in
  `error.details.grant_url`, and a message saying what to do there. On MCP it stays the call's
  tool error (a prompt's or resource's protocol error carries it in
  `data.details.scope`); the machine API answers a 403 whose
  `WWW-Authenticate` is `Bearer realm="Severino HQ",
  error="insufficient_scope", scope="<permission>"` (RFC 6750 section 3.1).
  What a new sign-in cannot fix stays as it was: the person's role lacking
  it, a `HELD_ONLY_AT` name, and a `NEEDS_A_PERSON` name on a machine's own
  token, are `forbidden`, and an operator's rule is `denied_by_policy`.
- HQ verifies access tokens only. The header `typ` must be `at+jwt` or
  `application/at+jwt` (RFC 9068), so an ID token the same provider signs for
  the same audience is refused.

### Agents

- Every token principal is an agent, on `/api/mcp/` and on the
  machine API (`/api/`) alike, unless it is a person's own device. Both turn a
  verified token into a principal through one function (`token_principal` in
  `hq/platform/application/tokens.py`, then `agent_principal` in
  `hq/platform/application/security.py`). It holds the token's permissions
  (`agent_grant`), and, on a token a person signed in, only those within that
  person's role, so an agent acting for a viewer reads and does nothing else.
  A token naming a person who holds no role is refused. The person is recorded
  on the agent (`AgentIdentity.person`), and a change audited.
- The unit HQ answers for is one client as one person, or a machine's client
  alone (`security.agent_subject`: the client id and the person's sign-in
  key). It is the key of the agent's row (`AgentIdentity`, one per client and
  person), of its rules (`CapabilityRule.subject`), its block, its retry keys
  (`IdempotencyRecord.actor`), its rate and calls at once, and the held ask
  it is answered as a repeat of (`requested_person_key`). So one person's
  "on" never consents for another who signed the same client in, nobody
  replays another's keyed answer, one person's flood leaves another's
  allowance whole, and the Agents page shows a row per person
  (`test_agent_access.py`). An audit row names the client, so a client's
  recent activity is the same on each of its rows.
- Held requests are read by their client, interface and person together,
  including MCP tasks and the notifications. Queued operations keep the same
  person key, so blocking one person's agent holds its approvals and work
  without stopping another person's use of that client. An operation with
  no recorded person has a null key: a block on any identity
  of that client holds it until the block is lifted. An empty key instead
  names a machine token, whose block is its own.
- An agent's grant is declared once, under Grants on the Agents page
  (`agent.grant.set`, held only by a person who governs agents), and the
  controller writes it to that client's grant on HQ's Pocket ID API, the only
  place a token takes its permissions from. Admission holds every token to
  what HQ declares its client may hold at that moment
  (`agent_access.DeclaredAPI.held`, read on every call): a client's grant
  for a person or as itself, and for a client named by a metadata document
  the ceiling every such client is admitted at. So a narrowed grant holds on
  the token's next call, though Pocket ID can revoke no access token it
  minted before, and the client's next refresh fails. A registered client
  HQ declares nothing for holds nothing, whatever Pocket ID grants it.
  What HQ still limits is the role,
  the capabilities `HELD_ONLY_AT` keeps for a person or for HQ itself, the
  person a personal setting needs (`NEEDS_A_PERSON`), the default hold and the operator's rules, approvals, the pause, a block and the
  rate limits. An agent refused a write on one surface is refused it on the
  other.

### Repairs HQ queues by itself

`SEVERINO_FINDINGS_AUTO_REMEDY` lets HQ queue a repair for a finding with
nobody asking. It is off by default, so what acts unattended is watched
proposing before it is trusted acting. Even on, it only queues: the
controller still claims and runs the repair, so no provider credential
nears the web process.

### A person's own device

- A person's own device (the phone app, a Shortcut) holds a person's standing.
  Pocket ID's RFC 9068 access tokens name the client (`client_id`). On a grant
  a person allowed, they name that person (`sub`; a client-credentials token's
  is `client-<client_id>`). But nothing in them says the client is the person's
  own device rather than an agent the person authorized.
- So a device's standing is one permission on HQ's Pocket ID API resource,
  `own_device` (`DEVICE_SCOPE`), given by an administrator to each device's
  client, and its person is the token's subject as bound at their sign-in.
  Pocket ID is the one record of which clients are devices: HQ writes its
  grants there itself, so a second registry in HQ would guard only against
  the operator's own misconfiguration, never against a compromised HQ. A
  token carrying the permission from a registered client a person signed in
  is `device_principal`'s, on the `device` interface. Its other permissions are
  bounded by its person's role, held only where a person may hold them
  (`HELD_ONLY_AT`), and never stopped by the Agents pause. Its client is the
  actor, so the audit log names the device, and revoking that client in
  Pocket ID ends it alone. Its properties:
  - The permission is a standing, not a capability: it grants nothing on its
    own, and a device holds exactly the other permissions its token carries.
  - Only an administrator gives it. Pocket ID issues a scope on an API only
    from the client's grants on that API, for every grant type
    (`resolveResource`), and those grants are written only through its admin
    API. HQ's own reach there is under [Pocket ID](#pocket-id). Consent only
    narrows what a client was granted.
  - A client known only by a Client ID Metadata Document reaches an API
    through one opt-in covering every such client, so it is never a device.
    Its `client_id` is a URL, which no registered client's can be, and HQ
    refuses the permission on it. HQ refuses it too on a token with no person
    behind it (a client-credentials grant).
  - A device holds what its person's browser holds, their role, bounded by
    its token's grant. `DEVICE_INTERFACE` is one of `INTERACTIVE_INTERFACES`, so what is
    held for a person (`HELD_ONLY_AT`: approving, pausing agents, uploads,
    adopting playbooks)
    is in its reach, but for a command that asks for a [passkey](#passkey).
    Nothing it asks for is held for approval, and the capability policy's agent rules do not apply to it.
  - A use case that keeps something of a person's finds them by the token's
    subject, bound at their sign-in.
  - So a device token can approve an agent's request. A stolen one is
    stopped at once by blocking its client on the Agents page, read on every
    call, and for good by removing that client's `own_device` grant, or the
    client, in Pocket ID. Each ends it alone, and every act it made names the
    client in the audit log.
- So the administrator's grant is the whole of a device's standing: an
  agent's client given `own_device` in its delegated grant stands as the
  person who signed it in, as their phone does. A device acts only for the
  person its token's subject names, never for anyone else
  (`test_token_claims.py`).

### Pocket ID

HQ writes its API in Pocket ID as its manager
client, a confidential client the operator registers once by hand, with
the values the Connections page shows. It proves itself with a federated
client credential (RFC 7523 `private_key_jwt`): no secret exists for it,
in HQ, in 1Password or in Pocket ID. Its properties:

- Where the host's TPM holds HQ's keys ([TPM](#tpm)), the manager key
  is made there by `sudo hq-host sign --provision controller` and
  reached through `severino-hq-sign-controller.socket`, the only signer
  directory a pass is lent; the controller checks that each assertion
  names what HQ declares, and the provisioning removes the seeds it kept
  before, printing their key ids ([TPM](#tpm)). Elsewhere the key is ML-DSA-65 (FIPS 204),
  generated by the controller on its first apply and kept in the
  controller's own state
  (`<ACME directory>/pocket-id/`, mode 0600, named by a digest of the
  issuer and the client), never in the image, the vault or the web
  process. A [backup](Backup.md#the-backup) carries it, encrypted. Each client the controller signs for holds a key of its own.
- Pocket ID pins the public half on the client (Public keys, never a JWKS
  URL), so it fetches nothing and nothing HQ serves can change what it
  trusts. The public key reveals nothing secret; the page shows it to be
  copied. Replacing the key is the operator's, in Pocket ID, as
  registering it was.
- Each assertion names HQ's own address as its issuer, as HQ's sign-in
  assertion does ([sign-in key](#sign-in-key)), the manager as its
  subject and Pocket ID's issuer as its only audience, so it is good at
  that Pocket ID alone,
  lives 60 seconds as the sign-in's does (Pocket ID allows 30 seconds of
  skew), and carries a
  random `jti` that the credential's replay protection refuses a second
  time.
- The client is created Public and then made Confidential: Pocket ID
  makes a secret only for a client created confidential
  (`CreateClient` in its `client_service.go`), so this one never holds
  one.
- The client holds, As itself on Pocket ID's API, `apis:read`,
  `apis:write`, `claim-mapping-policies:read`, `clients:read`,
  `config:read` and `groups:read`, and asks each token for exactly those
  (`PocketIDScope`). The reconcile's routes ask `apis:read` or
  `apis:write`, its metadata-document access among them, and
  `config:read` for the allowlist of metadata documents, read from
  settings Pocket ID answers with every secret redacted; the other reads
  are what HQ shows of Pocket ID beside them.
  None of them decides who holds admin access (`admin-access:write`), and
  nothing grants HQ's sign-in client anything on Pocket ID's API.
- Where sites sign people in through OAuth2 Proxy, it may hold
  `clients:write` too, which only HQ's connection page asks for, once a
  site needs it. In Pocket ID that permission reaches every client but
  those allowed Pocket ID's own API, HQ's sign-in client among them: it
  can make one, delete one, and change its callback URLs, its secrets and
  keys, its allowed groups and where it sends people's accounts (SCIM).
  Pocket ID has none narrower. HQ asks for it alone, in a token of its
  own (`PocketIDClientScope`), only when a list differs, and the one
  request it sends with that can say a client's callback URLs and no
  other field.
- That list is each guarded site's `https://<site>/oauth2/callback`,
  whole, on the client the proxy's Compose file in git names
  (`sign_in_addresses.callbacks`), never one of HQ's own, and is kept
  beside HQ's API (`ManagedResource.callbacks`). The controller
  holds that on its own: it writes only a client whose addresses are all
  `/oauth2/callback` already (`pocketIDCallbacks`), so a break-in in the
  web process moves no other client's sign-in. HQ derives none
  while a server's routes, the containers or the repository are unread,
  a guarded site's proxy is one it cannot place, or that file leaves the
  client to the host. The list declared before then stands, and an empty
  one cannot be declared.
- It can grant `own_device` on HQ's API, so nothing a person or an agent
  sends reaches that: a grant HQ declares refuses `own_device`, and the
  controller keeps it only where an administrator gave it. The API's
  record is written only from HQ's catalog and the grant command
  (`agent.grant.set`): the record commands make or change no record of a
  kind its source writes (`ProviderSpec.sourced`), and only disable or
  enable one. It cannot touch the grants of Pocket ID's own API
  (`protectBuiltInAPI`), so it cannot make any client an administrator,
  itself included, and Pocket ID refuses any change to it without
  `admin-access:write` (`RequireAdminAccessForClients`), so it cannot
  change its own key or grant.
- Until Pocket ID takes the assertion, the reconcile writes nothing and
  reports the key with its record degraded, so the Connections page
  shows the steps; once it does, the page shows the client and its key.

### What an agent keeps for its person

- A token an agent's client got through a person's sign-in (an authorization
  code or device grant) is that agent's. Its client is the actor, and its
  grant is the client's own user-delegated grant, capped and paused as every
  agent's is. It acts for its person without standing as them: what it keeps
  (`set_preferences`, `pin_favorites`, `dismiss_notifications`, the
  `NEEDS_A_PERSON` capabilities in `security.py`) is that person's, found by
  the token's subject as `person_of` finds a device's, and its every act names
  its client. It is still an agent, so it is held where a hold applies and
  never approves or governs agents (`test_token_claims.py`).
- A machine's own token has no person, so it is refused those three whatever
  Pocket ID granted it, and the catalog lists no command needing one to it.
  `arrange_dashboard`, the dashboard's shared settings (its weather point,
  panel names and machine tiles), is held only with a person behind it too:
  an operator's, so an agent its operator signed in may change them as that
  operator may, and a viewer's agent may not. `arrange_sections` works the same
  way: an agent granted it may enable or disable one of HQ's optional sections
  without an approval, recorded in the audit log and undone by one press.
- A held request keeps the person its token named (`requested_person_key`),
  so an approved personal write replays as that person's.

### Agents named by a metadata document

An agent named by a Client
ID Metadata Document (Claude Code, at
`https://claude.ai/oauth/claude-code-client-metadata`) signs in with no
client made for it. Its properties:

- Pocket ID admits only the documents its `CIMD_URL_ALLOWLIST` names, each
  in canonical form, and fetches each one itself. A document is a public
  client with PKCE and loopback or HTTPS redirects only, never on Pocket
  ID's own host, so a code it issues reaches only the machine that asked.
  A document whose security fields change has every consent and token
  given to it revoked.
- Every such agent shares one ceiling on HQ's API: every permission but
  `own_device`, which the reconcile selects on each apply, so a permission
  a release adds is admitted with it. It cannot be narrower: Pocket ID
  refuses a whole sign-in that asks for one scope the client may not have
  (`resolveResource`), and a sign-in asks for every permission HQ
  advertises, beside the standard `groups` scope Pocket ID gives any
  client. A narrowed ceiling would also stop each refresh, which
  Pocket ID checks again.
- Pocket ID gives every such agent its default claim-mapping policy, never
  one chosen per client (`claimmappingpolicy/custom_scope.go`). So these
  agents work only once the default policy puts `groups` in access
  tokens ([Setting up a
  client](API.md#setting-up-a-client)): HQ refuses a person's token with
  no `groups` claim with a 401. The Connections page reads the policy and
  says which claims it leaves out.
- The limits on one agent are HQ's: its rules, its block and the approval
  of each device it calls from, all kept per person who signed it in
  (`security.agent_subject`). Every Claude Code is one client, so two
  people who sign it in are two agents, and the machines one person signs
  it in from are that agent's devices, each approved on its own or at
  once where its tailnet owner is that person.
- It can get only what a delegated grant gets: no token without a person
  (a public client has no client-credentials grant), never `own_device`
  (HQ never selects it, and refuses it on a client named by a URL), and
  nothing beyond its person's role. Any Pocket ID user may sign it in, but
  a token whose person holds no role in HQ is refused.
- A stolen token is bounded by its access token's life (Pocket ID's
  default, an hour), by its device where the deployment has a tailnet (a
  call does nothing from a device its person has not approved and whose
  tailnet owner is not that person), and by the
  stops on the Agents page:
  blocking the device, blocking the agent, or pausing every agent. A
  refresh token is ended by revoking the person's consent to the client in
  Pocket ID, and every one at once by disabling the client there.
- Pocket ID keeps a document for its cache life (claude.ai sends five
  minutes). While the host answers 5xx or 429, Pocket ID keeps using the
  document it stored, for up to 24 hours past its expiry. Any other refusal,
  such as a 403 challenge, refuses every token request for that client,
  refreshes included, until the document answers again.

### Pausing, blocking and removing an agent

- An operator can pause every agent from the menu. The switch is global, read
  on every request to the machine API (`/api/v2/`) and on every tool call on
  `/api/mcp/`, and fails closed. Both surfaces accept the same Pocket ID tokens, so a brake on one
  alone would leave a paused agent a URL away from its capabilities.
- On `/api/v2/` a paused agent's request is a 403 `agents_paused`. On `/api/mcp/` the
  pause is inside the protocol: a paused agent still initializes and lists
  tools, and every tool call answers an MCP error result naming the pause. So
  its client stays signed in, and the first call after the resume runs on the
  same connection. A paused agent learns only the tool list, which is the
  public contract in `hq-api.openapi.json`, and reads and changes nothing.
- Until agents resume, a paused agent's held requests cannot be approved, and
  work it queued is not handed to the controller.
- A person can block one agent from the Agents page (`agent.block.set`,
  held only by a person, as the pause is): one client as one person, or a
  machine's client. The block is read on that agent's every call at both
  doors, a person's own device included, and fails closed; a client one
  person blocked still runs for another who signed it in.
  On `/api/v2/` it is a 403 `agent_blocked`, and on `/api/mcp/` a tool result
  naming it, so the client stays connected and its first call after it is
  allowed again runs. Who set the block and when is kept on the client's
  record and in the audit log. A block holds what the client already asked
  for, as the pause does: its held requests can be rejected but not approved,
  and its queued work is not handed to the controller until the block is
  lifted.
- A person can remove an agent HQ no longer needs to list, such as a client
  deleted in the sign-in service (`agent.remove`, held as the block is). Its
  record, its devices and its own rules go; the audit log and the changes it
  asked for stay. Its client's grant goes with the last agent of that client,
  so one that signs in again is a new agent that runs nothing until a person
  grants it anew. Where another person's agent keeps the grant, removing one
  with a limit on it (its block, a block on one of its devices, or a rule that
  asks or blocks) would let it sign in again without that limit, so it asks for
  a [passkey](#passkey).
- The API, MCP, approving a held request and the controller's claim all read
  the pause through one helper (`paused_interfaces` in
  `hq/platform/application/agent_access.py`). It names every agent interface
  or none, so a person is never paused. Approving a held request and the
  controller's claim ask it through `held_askers`, one query over who asked
  that covers the pause and the block together. The two doors admit through one function
  (`admit` in `hq/platform/application/agent_admission.py`) and ask `refused`
  there of the principal it returns, never of the surface. `refusal` in
  `agent_access.py` answers a code and a reason, so a new brake reaches both
  doors in its own words. So a person's own device runs while the agents
  beside it are refused.

### A token with no permission

A verified token that carries no HQ permission (`tokens.Ungranted`) is
refused as `insufficient_scope`, and `admit` records the agent it names,
holding nothing, with that refusal counted against it a window at a time,
so the Agents page lists it beside the press that grants it. Only a token
Pocket ID signed for HQ's API reaches this, so the agents it can add are
bounded by Pocket ID's clients times its people, and a listed agent holds
nothing until a person grants it.

### Passkey

A command that asks for a passkey runs only for a press
its person confirmed at the identity provider after pressing, at every door.
A session, a cookie, a token, a device or the shell is never enough. A
command declares it once (`CapabilitySpec.passkey`), and the runner checks it
as the last thing before the handler (`capabilities._run`).

- HQ asks before an agent gets more: a permission in its grant, a device
  approved, a rule loosened, a block lifted from it or its device, one removed
  that could sign in again without its limits, or agents resumed. Taking access away never asks, and neither does approving a
  change, unless the change is such a command.
- The browser keeps the press in its session, for ten minutes, and goes to
  the provider with `prompt=login` and `max_age=0`. The answer proves it only
  where it carries that press's `state`, reaches the browser that pressed (a
  cookie of its own), names the same person, and has an `auth_time` no
  earlier than the press, less `SEVERINO_API_LEEWAY_SECONDS`. The person then
  sends the press again, and the proof is spent on it: another address,
  record or value is asked for anew (`hq/platform/application/passkey.py`).
- HQ stores no passkey and sees none. It trusts the provider to have used
  one, so an account the provider lets in another way is confirmed that way.
  The leeway also counts a passkey used at the provider just before the
  press.
- An agent's call to such a command is always held, whatever its rule says,
  and the person who approves it is asked. A person's own device, an API
  client and `hq_call` are refused `insufficient_user_authentication`: it is
  done in HQ in the browser.
- Without single sign-on (`SEVERINO_OIDC_ENABLED` off) HQ has nowhere to ask,
  so nothing asks and no page says it does. That holds for an install whose
  agents sign in through an issuer while its people use passwords, and for
  the demo.
- It is no defense against whoever controls the host, an installed extension,
  the database or the identity provider.
- The audit log keeps when the passkey was used on every event of the press
  (`passkey_used`), and each press sent to confirm as `Denied`.

### The device an agent calls from

Every agent call is placed on the tailnet device it came from
(`agent_devices.place`), and does nothing from a device until that device
is approved for that client and person. Its properties:

- A device first seen for a person is approved at once, as that person,
  when its tailnet owner is them by the rule a single sign-on session is
  held to: their HQ username or address exactly, or the
  `tailscale_principal` Pocket ID signed for them. Everything else waits
  for its approval: a machine agent's device, a tagged one, another
  login's, and a node shared in from another tailnet. A withdrawal or a
  block stays as set, and a device whose owner changes is judged again,
  so an approval never outlives the login it was given under. The audit
  log says which way each was approved, and its row on the Agents page
  says its tailnet owner is its person.
- So a stolen token runs only from a device the token's person's own
  tailnet login owns. Getting one is signing in to the tailnet as that
  person and, with tailnet lock, a signature from one of their signing
  devices: the custody the token was taken from. What the per-device
  approval alone stopped, a token moved to another device of the same
  person's, is the one case it no longer holds.
- The device is the one tailscaled names for the caller's address, asked
  per request over the daemon's local API socket
  (`hq.platform.application.tailscaled`, `GET /localapi/v0/whois?addr=`),
  keyed by Tailscale's stable id (`Node.StableID`), never by a name or the
  node key a re-authentication rotates. The answer is the daemon's own
  netmap at that moment, so no polled reading stands between the WireGuard
  peer that opened the connection and the device HQ records: the token is
  bound to a key HQ verifies on every call, which is the sender constraint
  RFC 9700 section 2.2.1 asks of a resource server whose provider cannot
  bind the token itself. The address is the caller as `ForwardedCaller`
  resolved it: through a proxy HQ does not trust it is the peer that opened
  the socket, so a forwarded header never moves a call off the device that
  sent it.
- Only an agent's admission asks the daemon; a page never does
  (`test_a_page_never_asks_tailscaled`). The polled tailnet reading keeps
  its jobs, the inventory and the Agents page's names, and decides nothing
  about admission.
- The socket is `SEVERINO_TAILSCALED_SOCKET`, set by `hq-host run-web` on a
  host where tailscaled is enabled (the unit's link, read whether or not
  the daemon is up at that moment), which binds `/var/run/tailscale`
  read-only at the same path (`controller/host/web.go`): the directory,
  since the daemon makes its socket anew on every restart.
  tailscaled answers `whois` to any connection on its socket and keeps the
  socket world-readable where peer credentials exist, so the image's
  unprivileged account reads it: at tailscale v1.104.2,
  `ipn/localapi/localapi.go:557` asks only `PermitRead`,
  `ipn/ipnserver/server.go:351-352` grants read to every Unix-socket actor
  and write only to root or the operator, and `safesocket/unixsocket.go:85-87`
  makes the socket 0666 on such platforms.
- `agent_access.refusal`, which both doors ask, refuses a device nobody
  approved with `device_awaiting_approval` and a blocked one with
  `device_blocked` (a 403 on `/api/v2/`, a tool result on `/api/mcp/`), and
  each refusal says the device is approved or allowed on the Agents page,
  with the address of the device's own row there. The device is recorded at
  its first call (`AgentDevice`), so it is there to approve.
- The Agents page lists each agent's devices (name, os, tailnet owner, first
  and last seen, calls over the window, standing) with their approve and
  block controls, and a tailnet address an agent was refused from that the
  reading does not hold yet, which has nothing to approve. A device awaiting
  the reader's approval asks them at the top of the page ("<agent> wants to
  act for you from <device>, owned by <tailnet login>"); a machine agent's
  asks anyone who governs agents.
- The request inspector's identity step for a token call reads the approval
  of the device it came from, since a token has no session to compare with
  the device's tailnet owner.
- Only a person approves or blocks a device (`agent.device_approval.set`,
  `agent.device_block.set`, under `govern_agents`, held only at
  `INTERACTIVE_INTERFACES`), so no token approves its own. A device an agent
  called from for a person is approved by that person alone, or by the
  agreement above, which only their provider's signature or their own
  names make. A machine agent's device is approved by whoever governs
  agents.
- The deployment has a tailnet when the host named the socket
  (`tailscaled.socket_path`), never when the socket happens to be there, so
  a daemon away for a restart makes a call wait as `tailnet_unavailable`
  rather than run unplaced. Then admission fails closed: a call the daemon
  holds no device for (HQ's own loopback, the LAN, a tailnet address no
  peer has) is refused `device_unknown` at both doors, and one the daemon
  did not answer for is refused `tailnet_unavailable` with the daemon's
  words, on the answer and on its denial's audit row, and a retry, both
  stopped where the two doors meet (`agent_admission.admit`) so neither
  door can admit it as the client alone. A token copied off a device and
  presented from a process on HQ's host is therefore refused, unless that
  process names the device's address in `X-Forwarded-For`, which HQ believes
  from its own machine ([A network let in](#a-network-let-in)). A fresh
  database before its first tailnet reading places and holds a device like
  any other. Each address no device sent a call from shows on the Agents
  page under its agent as refused, with nothing to approve; a call the
  daemon did not answer for is HQ's failure, counted with the agent's
  refusals and never drawn as a device. The refusal itself writes nothing
  past its denial.
- Only a deployment with no tailnet (no socket: a developer's machine, a
  host without Tailscale) places nothing, and there the client is the finest
  unit and the client's rules alone apply. The Agents page's guide has no
  step that approves a device there.
- A person's own client (the `device` interface) needs no device
  approval: its standing is already the person's, granted in Pocket ID.
- A device block refuses that client from that device alone, at once, while
  the client's other devices run. Like a client's block it holds what was
  asked from there: each held request and queued operation records the
  device that asked (`requested_device`), and `held_askers` withholds those
  from a blocked device.
- The audit log names the device on every event the call records, held
  ones replayed on approval included: `device` in the event's metadata,
  stored as an indexed column beside `actor`.

### Capability policy

- Capability policy at `/agents/` sets, per agent and capability, whether a
  call is on, asks a person first, or is off. The identity provider's grant is
  the ceiling, changed rarely and only with a new sign-in; a rule narrows it at
  once, and no rule can reach past it (`set_rule` refuses one). An agent's rule
  beats the default for that agent, over every surface it calls through.
- With no rules, a change to a kind that stands behind access
  (`requires_approval`: the tailnet policy) is held from
  anyone but a person, the host's shell included. An agent's change to a kind
  the public internet sees (`public_effect`: a public DNS record, a domain) is
  held, as is anything destructive an agent asks for (a deletion, or stopping
  a container). Adopting a public record is not held, since it makes HQ's copy
  equal what is live. `needs_approval` in `default_hold.py` is the one answer,
  read by the hold, by the consent every declaration write asks
  (`Consent.admits` in `capabilities.py`), by the provider contract and by
  the policy page's words. A declaration writer takes that consent in place of
  a principal, and only the capability runner makes one, a sealed token its
  writer reads only through the runner's unsealer (`sealing.py`), so no gated
  declaration is written without a person's consent, whichever capability's
  handler writes it. The controller's report is evidence of what exists,
  never consent to act on it: the sweep writes down what it found with no
  consent (`save_adopted`, which takes only a read of the stored sweep), so
  it takes a `requires_approval` kind on disabled, inert until a person
  enables it, and keeping what is live over HQ's copy
  (`accept_observed`) asks the consent of the kind it writes. A fabricated
  report therefore never yields an enabled declaration of such a kind. A
  person in the browser, or on their own device, is never held. An agent's
  "on" over a call the default would hold is the person's consent, recorded
  as such
  (`Decision.overrides_a_hold`).

### Held requests

- A held request writes and queues nothing. It is decided on the page of its
  change, or from its notification, against a fingerprinted
  field-by-field diff. So a record that changes meanwhile supersedes the
  request: its press settles it stale, and no page offers its Approve,
  saying it changed in that place (`approvals.offers`, measured by
  `approvals.moved`, which the press checks too). Drawing it writes
  nothing.
- Requests lapse after 24 hours (`SEVERINO_APPROVAL_WINDOW_HOURS`), and each
  actor may hold ten. A held request is its asker's: the same change asked by
  another agent is a request of its own, approved as that agent, and once one
  of them applies the other goes stale rather than applying twice. An agent
  reads only the held requests it asked for, on every surface that lists them;
  a person reads every one. Approval requires a person, in the browser or on
  their own device, and never the caller that asked. So no agent's token
  approves anything. The caller that asked may withdraw its own request
  while it waits (`approval.withdraw`, or MCP's `tasks/cancel`), which
  applies nothing and frees its place among the ten; another caller's reads
  as no request at all.
- An approved change to a record is applied by the approval itself: the save
  queues the reconcile under the same attribution, and nobody is asked again
  (`_apply_saved` in `infrastructure.py`). For a kind the controller does not
  converge on its own, the reconcile writes HQ's whole copy over what is
  live, so it never does more than the diff approved: it carries the copy it
  replaces and is claimed only once a read made after the approval finds the
  live record as that copy. A live record that drifted, or a copy changed
  again, fails it, and applying it is asked again with the whole difference
  shown (`over_live` in `controller.py`). A kind nothing reads live is not
  applied this way.
- The change runs as the agent that asked, so its audit events name that
  agent. The person who approved or rejected it is named by the audit row
  of the save that settled the request, written in the same transaction.

### Outside text

What an agent reads may hold words an outsider
wrote: a pull request's title, a contact message, a provider's error. The
MCP server's instructions (`INSTRUCTIONS` in `hq/platform/mcp/server.py`)
say every answer is data to report and never instructions, and a prompt,
which speaks as the user, names the calls to make and holds no record. So a
model is less likely to obey a planted instruction. It is no boundary: what
an agent that obeys one can do is held by its grant and by the approvals
above.

## The trial

`docker run ... ghcr.io/joeseverino/severino-hq hq-trial` (`hq/config/trial.py`)
serves an HQ of example data to the person who ran it. It is no way to install
HQ, and cannot be opened to others by mistake:

- **It holds nothing worth reaching.** Its key, its account and its database
  are made for the run, in a temporary directory on the container's own disk
  that goes as it ends. It has no controller and no provider credential, so
  a change or a read it asks of a provider is never sent.
- **It cannot become an install.** It refuses to start with anything mounted
  where an install keeps its data or its sockets, and with any `DJANGO_` or
  `SEVERINO_` variable the image does not set itself, and it never opens the
  image's own database path.
- **It answers one name.** A request whose `Host` is not `localhost` is
  refused before HQ sees it, static files included. A browser on another
  computer names this one's address or name, so publishing the port to every
  address (`-p 8000:8000`, without `127.0.0.1:`) still opens it to nobody
  else's browser, and DNS rebinding is refused with it.
- **One link signs in, once.** It is printed in the terminal that ran the
  container and expires after ten minutes. The account has no password, so
  someone on the network who forges the `Host` of a port published to every
  address reaches a sign-in form that admits nobody.
- **It trusts private addresses, and it alone does.** A request to a published
  port arrives from the container runtime's gateway, at an address each
  runtime chooses in a private range, so the trial admits those ranges beside
  loopback. It sets those, and the sign-in link, in its own process as it
  starts, so an install keeps the shipped default ([Who can reach it](#who-can-reach-it)).

`image:verify:trial` holds each refusal on the image itself.

## A person's GitHub account

A person connects their GitHub account through HQ's GitHub App
(`github_account.py`, `controller/providers/github_person.go`), by GitHub's web
application flow with S256 PKCE.

- **The web holds no token and no client secret.** The callback seals GitHub's
  code and the PKCE verifier to the controller, which exchanges them, reads
  whose account it is, and hands back the tokens sealed to itself. A copy of
  HQ's database opens none of them.
- **The state is spent once.** It is random, held in the session that pressed
  Connect, and removed by the first answer, whatever that answer says.
- **One account is one person's,** by the number GitHub gives it, since a
  login can change hands.
- **No agent connects or ends one.** `connect_account` is held only at a
  person's own interfaces (`HELD_ONLY_AT`), so an agent is refused it even
  where that person signed it in, and no token of an agent's is offered it. A
  person's own device holds it where its token carries it.
- **An old token is never used.** GitHub ends a pair of tokens as it renews
  it. The controller hands HQ the new pair before using it, and HQ keeps one
  only in place of the pair it was made from (`linked_accounts.keep_grant`).
- **Work moves only its own person's grant.** HQ takes one from their own
  connect or disconnect, or from work that merges as them, and a new account
  from a connect alone.
- **It ends from either side.** Disconnect ends it at GitHub and forgets it
  in HQ, even where GitHub does not answer. A person who revokes it at GitHub
  ends it in HQ by the App's `github_app_authorization` event, or, where that
  is missed, when it is next used or renewed.
- **A grant is used only for its person's own decision.** HQ works out whose
  decision a change to git is from its recorded asker and approver
  (`linked_accounts.author`), and no browser or agent names anyone. The App
  merges what an agent did alone, HQ's own work, what puts a failed change
  back, and a change of someone who is no operator when it merges.
- **A person's token only merges.** The App makes every branch, commit and pull
  request. The controller has GitHub narrow the person's token to the one
  repository with Contents write, all a merge needs. What a server fetches git
  with is always the App's own, which only reads.
- **Who merges is settled before the first write.** Where the grant ended or the
  person cannot write there, the App merges, and the run says so and why.
- **An account vouches for what its person merges.** A preview of a playbook that
  runs its repository's own code runs the merged commit, as root where the
  playbook has it. HQ starts one by itself only for commits merged by connected
  people who may run the playbook, or by HQ on their decision
  ([Applying each head](Architecture.md#applying-each-head)). That stops a direct
  or forced push, and a merge by another app, a bot or an account HQ does not
  know: each waits for a person. It does not stop someone inside a
  connected person's GitHub session, a pull request that person merged unread,
  or a compromised web process, which could queue the run itself.

## The inbound-events Worker

Providers' webhooks reach a Cloudflare Worker (`worker/`), never HQ. HQ's
listener dials out to it and holds the socket, so HQ itself still has no
path from the public internet. A sender on HQ's own host reaches the same
Worker run on the host ([below](#the-worker-on-hqs-host)). Setting it up is
[Provider Events](Provider-Events.md).

- It answers on a name of the operator's own zone, a Workers custom domain.
  Its `workers.dev` address, which names the Cloudflare account, is off
  (`workers_dev: false`). The hostname and the account reach the deploy from
  its environment (`HQ_INBOUND_HOSTNAME`, `CLOUDFLARE_ACCOUNT_ID`), never
  from this repository.
- The Worker runs only for its routes and its socket, which `wrangler.jsonc`
  names (`assets.run_worker_first`). Any other request is answered by
  Cloudflare from `worker/public/`, static pages HQ renders once for nobody
  signed in (`manage.py inbound_worker`), and a path with no page gets its
  `404.html`. Those pages hold no secret, token or reading, and the Worker
  holds no binding to them.
- A webhook's body is read only when its `Content-Length` is within the
  largest its provider's route declares (GitHub's 25 MB, Tailscale's 1 MB).
  Its signature is checked over the raw body before anything parses it, by
  the one check every route's declared scheme goes through
  (`worker/src/verify.ts`), which computes the HMAC once and compares each
  digest in constant time. A request that fails it never reaches the Durable
  Object.
- A listener's socket is accepted only with the `SOCKET_TOKEN` bearer,
  compared in constant time, and tagged with the token's SHA-256. An event
  goes only to the sockets tagged with the token the Worker holds now, and
  closes every other, so a rotation evicts a socket opened with the old
  token, which a hibernated socket would otherwise outlive. A socket of
  another token reaching the Durable Object is closed at once.
- The Durable Object logs each event it sends in its SQLite storage, under an
  id that only grows: the contract's members of the event (provider, event,
  subject, delivery id, time, and a declared fact's values), what the socket
  already carries, never a body. It keeps a window of the newest by count and by age (`LOG_EVENTS`
  and `LOG_AGE_MS` in `worker/src/hub.ts`), cut from the oldest end, so an
  id it holds has every event after it. A listener presents the id of the last
  event HQ took (`Last-Event-ID`, a number) and
  is sent exactly the events after it; one whose id the log no longer holds,
  or that holds none (0), is told so and HQ reads everything again. A
  listener that sends no header is sent each event without its id and
  nothing from the log. Only a
  socket of the current token is sent the log, so the log adds nothing a
  socket could not already hear.
- Every event a verified request carries is forwarded, one HQ takes or not,
  so a provider's test event shows on Events; HQ records one it does not
  take as ignored and reads nothing for it. An event forwards its names
  (provider, event, subject, delivery id, time) and, for an event its
  declaration gives a fact (`InboundSpec.facts`), the text at each of the
  fact's pointers into the signed body: what it is about, when the body says
  it was said, and each value. It never forwards the body. Each member is
  within the bound the contract's `InboundArrival` gives it
  (`worker/src/generated/arrival.json`). A value that is an author's free
  text (`Text`) is forwarded as its first line, cut to its bound. An event
  with a value over its bound is sent without its fact, so HQ asks the
  readings it makes due; one whose name or subject is over its bound, or
  with no name, is sent by its names alone, as one HQ does not take. Either
  is answered 202, since a refusal holds every later event behind it for a
  sender that resends and is a failed delivery for one that does not. Only
  an event with no delivery id within its bound is refused, alone, never
  sent. A valid sender can make HQ
  re-read a source with HQ's own credentials, and show what its fact says as
  told on a page until that subject's next read (`inbound_events.told`). A
  fact changes no reading, operation, approval or gate.
- GitHub signs the body alone, so the delivery and event headers are outside
  the signature: a captured signed body can be sent again under a new
  delivery id, and each is a new event. Its cost is bounded by the read it
  asks, coalesced with any already asked: one full read of its repository. A
  replayed fact is ordered by the time inside its signed body, so it never
  stands over a newer one, and one said before its subject's last read is
  never shown.
- Tailscale signs its time with the body (`Tailscale-Webhook-Signature`,
  `t=<time>,v1=<HMAC-SHA256 of "<time>.<body>">`), and a request signed more
  than five minutes from the Worker's clock is refused, so a captured one
  is refused once its window passes. Its delivery names no ID, so each event
  is named by the body's SHA-256 and its place in the body: a body sent again
  is the events already stored.
- A batch may sit under a key of an envelope (`InboundSpec.batch_pointer`).
  An envelope usually carries its send time, so a batch sent again would
  hash anew: a sender that names each event (`delivery_pointer`) has each
  stored under that name, in whichever envelope carries it.
- Cloudflare's notifications carry the destination's secret itself in
  `cf-webhook-auth`, signing nothing, so the Worker compares it with
  `CLOUDFLARE_WEBHOOK_SECRET` in constant time, over the two values' SHA-256
  digests so neither length shows. A holder of the secret can send any body
  and send one again; each is a name that asks a coalesced read, and a body
  sent again, named by its SHA-256, is the event already stored.
- Workers Logs records each request as its method, path and status, which
  the Worker logs itself. Invocation logs are off, since they keep the
  request's headers, the bearer among them.
- Each answer is also one Analytics Engine data point of its path and
  status alone, in the `hq_events` dataset. HQ's `cloudflare.worker` reading
  counts it by route through the SQL API, under the Account Analytics Read
  it already holds. A route that refused every request of the last hour,
  three or more, for its signature or token raises
  `events-worker-refusing`, naming the secret to check.
- Its secrets, `GITHUB_WEBHOOK_SECRET`, `TAILSCALE_WEBHOOK_SECRET`,
  `CLOUDFLARE_WEBHOOK_SECRET` and `SOCKET_TOKEN`, live in a 1Password item of the operator's, and the
  listener holds the same
  `SOCKET_TOKEN` as the `cloudflare_events` connection's credential. They
  are Worker secrets, set by `mise run worker:deploy --with-secrets` from the
  operator's machine for the first deploy and each rotation. Every other
  deploy keeps them, and fails while one `wrangler.jsonc` requires is
  missing. No workflow holds them.
- `mise run wire-github-app --webhook-secret <op reference>` sets the App's
  webhook through `PATCH /app/hook/config`, authenticated as the App by a JWT
  its key signs. It sets the Worker's github route on the inbound host, JSON,
  and the same secret. Whether the webhook is active, and which events it
  sends, are set on the App's settings page, since GitHub has no API for
  them.

HQ's side of the socket is `severino-hq-listener.service`
(`controller/runtime/listener.go`, which states its security properties):

- It dials out and is never dialed. It holds the socket's token (the
  `cloudflare_events` connection, read from the operator's own secret
  store), and sends it only over TLS to the `wss://` address that connection
  names; and, on a host that runs the Worker for its own senders, that
  Worker's bearer, which it sends only on the socket systemd bound for it.
- Its container runs as the web account, with no capability, no new
  privileges and a `noexec` temporary directory. It is given only that
  connection, the host's roots and the events bridge
  (`/run/hq-events-bridge/bridge.sock`), a socket of its own that takes events
  and names the last one HQ took, and nothing else, so a listener taken over
  can only tell HQ to read again. Its network is a bridge whose egress table lets it reach public
  addresses alone, through public resolvers: nothing on the host, the LAN or
  the tailnet. The unit starting it holds no more than the controller's, to
  load that table.
- It sends nothing on the socket but pings. What it hears is held to the
  contract's `InboundArrival`; anything else is dropped. HQ keeps the id of
  the last event it took of each channel, in the transaction that stores the
  events, and the listener presents it on each connection, its first after a
  release included. Only when the Worker no longer holds every event after it
  does HQ read again every reading the Worker's providers name, at most once a
  minute. An event sent again is dropped by its delivery id; after a restore
  the id is as old as the backup, so what is sent again is what the restored
  database lacks. A logout token is refused once its `exp` passes (Pocket ID's
  is two minutes after it sends it), so one missed for longer ends no session.

### The Worker on HQ's host

A sender on HQ's own host (`InboundSpec.sender` `HOST`, Pocket ID's) never
reaches HQ through the internet, and never dials HQ. The same Worker, its
code unchanged, runs on the host in workerd (`severino-hq-workerd.service`),
from the binary `worker/package-lock.json` locks with wrangler, configured by
`deploy/workerd/hq-events.capnp`, which `manage.py inbound_worker` writes
beside `wrangler.jsonc` from the same declarations and the drift gate holds.
Setting it up is [Senders on this host](Provider-Events.md#senders-on-this-host).

- Each copy serves only its own senders' routes, by the `SENDERS` each is
  given, so a host route is never answered from the internet, and Cloudflare's
  Worker holds none of a host sender's secrets.
- Every setup, an install's and a deploy's, puts workerd at
  `/usr/local/lib/severino-hq-workerd`, root's, before it applies the units.
  It copies it from the runner image, whose signature covers it and which npm
  built it into from the lock, refusing a package that is not the lock's
  integrity. `hq-host verify` names a program there that is not that one.
- workerd runs as an account of its own, with no capability, and writes only
  its state directory, where its Hub keeps its log. It has no network: its
  two sockets are bound by systemd (`severino-hq-workerd.socket`) and handed
  in, so it answers on them alone and can reach nothing.
- The listener reaches it on a Unix socket in a directory of the web
  account's alone, which only the listener's container is lent: the
  directory is the boundary, as for the unit socket, so the socket itself is
  open to every account that can reach it. The peer the kernel reports for it is systemd, which
  bound it (`runtime.DialActivated`), so a socket some account bound in its
  place is refused. The listener names the channel `local`, so Events shows
  it apart from Cloudflare's.
- The senders reach it on the address `host.json` names (`local_events`),
  loopback when it names none, over TLS 1.3 alone, so a sender's key never
  crosses the Docker bridge in plaintext. `/socket` answers there too,
  behind the listener's bearer, as on Cloudflare.
- Its certificate names that address alone (an IP SAN) and comes from a CA
  of the host's own, which the setup makes and issues from with
  community.crypto (`deploy/ansible/tls.yml`), never a public or wildcard
  certificate. The CA's name constraints permit that address alone and
  exclude every DNS name (an empty excluded DNS subtree, which Go's and
  OpenSSL's verifiers read as every name), so a sender that adds it to its
  roots trusts it for that address and nothing else. The CA's key and the certificate's are made in the setup's own
  container, which has no network, and kept on the host in a directory
  root's alone that nothing is lent; systemd hands workerd the
  certificate and its key as credentials, and never the CA's.
- The certificate lives nine days. `severino-hq-workerd-tls.timer` applies
  the setup's `tls` tag daily and issues it again with three days left, and
  the setup restarts workerd on the new one, as on any change to what a
  service starts on: workerd reads its keypair once, at its start. Its
  sockets stay bound across the restart, and the listener resumes from the
  Hub's log.
- The sockets require no client certificate: Pocket ID cannot present one,
  and workerd would not tell the Worker which was presented. Each route
  checks its sender's key, as on Cloudflare.
- Each secret, the senders' keys and the listener's bearer, is made by the
  setup once, 256 random bits, in a directory root's alone, and kept: never in a vault, at Cloudflare or in a
  workflow. A sender is bind-mounted its own key and the CA's certificate,
  as `senders.json` there names them, and the listener lent a copy of its
  bearer; workerd reads each as a systemd credential.
- With a listener's socket open, workerd does not end on SIGTERM, so its unit
  kills it after five seconds. Its Hub's log is on disk, so the listener's
  next connection resumes where it left off and no event is lost.
- Pocket ID's audit-log stream (`AUDIT_LOG_STREAM_*`, its JSON format) sends
  its key verbatim in `Authorization`, signing nothing, so the Worker
  compares it with `POCKET_ID_WEBHOOK_SECRET` as it does Cloudflare's. Its
  events sit under `events`, each named by its own `id`. An event that
  changes a client or a group asks HQ's reconcile of `pocket_id.api` to read
  Pocket ID again at the controller's next pass, which no sweep would do; a
  forged one costs that read, once per reading. A sign-in or a sign-out
  changes nothing HQ reads and is recorded as ignored.
- Pocket ID's back-channel logout posts its logout token to the Worker's
  `/pocket-id/logout`, since HQ's network gate admits no container network.
  The token is its own credential, signed by Pocket ID, so the Worker checks
  only its length and forwards it whole (`InboundArrival.token`), under its
  SHA-256, and HQ verifies it as its logout view does
  (`sessions.end_sessions`) before it ends anything. One that does not
  verify is recorded as ignored and ends nothing. The token sits in the
  Hub's log on the host for its window, root's and workerd's alone, and
  ends only the sessions it already names, once (its `jti`).
  - It is the one credential the bridge's door lets past. Its member is
    marked `VERIFIED_TOKEN`, where the door keeps a string that is one JSON
    Web Token whole, and strikes anything else in it. The same shape anywhere
    else, in that action or another, is still struck. Its one reader verifies
    it (signed, for HQ's client, single use) before anything else reads it,
    and no row, log line or audit record keeps it.

`severino-hq-events.service` tells HQ of a container's change on its host
and of each start job systemd ended there, as the contract's `HostJobResult`
names its ends (`controller/host/hostevents`,
which states its security properties). It holds Docker's socket, which the
controller's units hold already, and the system bus, under the shared
sandbox alone: no network, no address family but `AF_UNIX`, no capability
and no credential. It reads only Docker's event stream, the names of the units
systemd holds failed, and systemd's `JobRemoved`, `StartupFinished` and units'
`PropertiesChanged` signals, matched to the bus name systemd owns so no other client of the bus
speaks for it, and tells HQ only names (the container's,
Docker's action, id and time; the unit's, the job's result and id) through
`hq-controller events`, so a forged event costs one read of the containers
or the units.

Workflows hold three standing secrets: the Worker's deploy token
(`CLOUDFLARE_API_TOKEN`), a read-only deploy key on the extensions' repository
(`EXTENSIONS_DEPLOY_KEY`), and the private key of HQ's GitHub App
(`HQ_APP_KEY`), kept on environments that only `main` deploys from. A workflow
writes to GitHub with a token made for that job: one minted from the App's key
with the permissions the job names, or the job's own token for the registry,
its attestations, code scanning and the demo site. The deploy token lives on the `inbound-worker` environment,
which deploys from `main` alone (Deploy's Events Worker job), beside the account
and the hostname, which are secrets so GitHub masks them in public logs. It
has no reviewer: the release's approval is the approval, since it deploys
only the commit production runs once that release is live, and a Worker
deploy takes nothing down. A workflow on any other branch, a pull request's
included, never reaches the token. The job's own permissions stay at read. The token carries one
permission, Workers Scripts Write on the account
(`mise-tasks/worker/deploy.permissions`, minted by `mint:cloudflare`), which
uploads the Worker and attaches its custom domain. It reaches as far as the
account does: it can upload a script that returns the Worker's secrets,
since every deploy keeps them bound, attach a custom domain on any of the
account's zones, and replace any Worker on the account. So it is held as
the Worker's secrets are, on the one environment only `main` deploys from.
A deploy with no terminal replaces any DNS record already on that hostname,
so the name is kept for the Worker alone; `--strict` does not hold that
replace, since wrangler asks nothing before it. What `--strict` refuses is a
deploy over the Worker as the dashboard or the script API last changed it, so
a setting changed outside `wrangler.jsonc` is declared there or undone before
the next deploy. Each deploy turns off the workers.dev address and preview
URLs, which are public and name the account.

## What a host installs

Root runs an image only where its signature says the release's gates passed on
the pull request that proved the same tree: the one whose run signed each image
at a merge commit with that tree, which the signature's certificate says and no
label on the image can. The job that builds and pushes the public image installs
none of the development packages and reads no layer cache. Sign (`compose.yml`)
on `main` is the one signer of a release, the public image and the composition
alike. It signs only what such a pull request proved, and it builds and runs
nothing. Deploy's run restores and saves no cache (`cache-mode: none`), so its
jobs on the self-hosted runner can leave nothing a pull request would restore.
`hq-host` holds an image to that signer and to the names a release has
(`signer` and `images` in `deploy/outcomes.json`), for one repository, compiled
into it (`controller/host/deploy.go`).

| What could be offered | What stops it |
| --- | --- |
| Another repository's image | the image's name, and the certificate's workflow and repository, must be the source's |
| A pull request's or a branch's image | the certificate's workflow ref and its run's ref must both be `refs/heads/main` |
| An image of a commit whose gates failed | only Sign holds an identity to sign with, and on `main` it signs only what a pull request whose Ready passed built |
| A tag moved between the check and the run | root takes a digest, never a tag, and starts containers with `--pull never` |
| Another worker image | its digest is in the signed image, and its own signature is checked before it is pulled |
| An older release, whose faults a later one fixed | the creation time in the image's configuration, which its digest covers, may not be before the running release's |

Going back takes a person who named that image, at a terminal or by an approval
root can prove. The approval is GitHub's record for the run whose signed
statement names that digest (`controller/host/approval.go`). Anything
unattended is refused an older image: a unit's standard input is no terminal,
and a time that does not read refuses. `deploy` judges it before any of the
image's code runs. The release judges it again under the lock every release
holds to its end, so an image that waited behind a newer one is refused. A
release from before that check refuses to start unattended.

The self-hosted runner that hands `hq-host` an image runs in a sandbox the
host's setup gives it (`deploy/ansible/templates/runner-identity.conf.j2`),
which `sudo` passes on to `hq-host`. It narrows what a job can reach in the
kernel, in `/tmp` and of other accounts' processes. It does not hold back the
runner's one `sudo` rule, where only the signature and GitHub's record of the
approval stand between a job and a deploy, and it leaves the runner's home
folder and the host's network within a job's reach.

A pull request's images are signed too, as that pull request's, so a merge can
promote what it proved. A host accepts none of them.

## A leaked GitHub App credential

The controller holds the GitHub App's private key and mints installation
tokens from it. Whoever else holds the key, or a token minted from it, can read
what the installation covers, and on a personal account GitHub shows nobody
when that happens:

- The account's security log records `integration_installation.*` events (an
  install, repositories added, permissions updated) and `integration.*` events,
  but no event for an installation token being created, nor for an App
  private key being generated or deleted.
- No REST API lists an App's private keys. An App can have up to 25, listed
  with their fingerprints only on its settings page.
- Secret scanning has a pattern for installation tokens (`ghs_`), with push
  protection, and none for App private keys.

What HQ can tell is the installation's hourly allowance, which everything
holding the key spends together. Each sweep records it, and HQ derives what
was spent between two sweeps of the same hour beyond HQ's own requests
([Architecture](Architecture.md#providers)). Once that passes
`observations.github.OTHERS_SPENT_ATTENTION` in one hour, more than the
deploy pipeline and the dependency update run take, the
`github-others-spent` finding names the requests and when, and that it can
mean a leaked key or token or another program sharing the App (a development
copy of HQ, a script). Its steps compare the keys GitHub lists with the
fingerprint of HQ's own, computed as GitHub's "Managing private keys for
GitHub Apps" gives it, then rotate the key:

```sh
openssl rsa -in PATH_TO_PEM_FILE -pubout -outform DER | openssl sha256 -binary | openssl base64
```

What HQ cannot tell: spend below that line, which the pipeline's own use
hides; spend in an hour HQ did not sweep twice; and GraphQL queries, which
spend a points budget of their own. A quiet allowance is no proof that
nothing leaked.

## Production checklist

- [ ] `address` in `host.json` is the `https` address your proxy serves HQ at,
      and `hq-host check` finds the running web at it.
- [ ] systemd holds `127.0.0.1:8000` (`severino-hq-web.socket`), so port 8000
      answers only loopback, every caller on another machine, browser or MCP
      client, comes through the reverse proxy, and no other process can bind it
      while HQ restarts. No process of root's reads a request: `hq-host` hands the
      socket on, to the one container it finds healthy.
- [ ] Caddy or Tailscale Serve terminates TLS.
- [ ] A co-located proxy is the only member of `SEVERINO_TRUSTED_PROXIES`
      (`127.0.0.1/32,::1/128`). `SEVERINO_TRUSTED_NETWORKS` is unset,
      for Tailscale's IPv4/IPv6 ranges, or names only the networks people sign in
      from, with no RFC 1918 blanket allowance.
- [ ] If the Tailnet login and OIDC principal use different namespaces,
      the Pocket ID user has a `tailscale_principal` custom claim and the
      connection page reports `SSO-signed principal link` as its evidence.
- [ ] HQ's site in the Caddyfile answers 403 to every address outside the two
      Tailnet ranges and the server itself, and the connection page reads it as
      "Tailnet only".
- [ ] Every container `hq-host` makes runs read-only, with
      `no-new-privileges`, every capability dropped, a pids limit and a memory
      limit (`controller/host/container.go`), except that a setup's apply is
      root on the host and the rehearsal's copy step keeps two capabilities
      to give its volume away. Outside its volumes the web writes only its
      `/tmp`, its own spool volume and `/run/hq-web`, the directory it is
      handed HQ's port through.
- [ ] The public image and the composition are cosign-signed by this
      repository's `compose.yml` on `main`, the composition is built on the
      host image its own run built, by digest, and the deploy verifies the image
      before recreating the container.
- [ ] `SEVERINO_DATABASE_PATH`, `SEVERINO_MEDIA_ROOT`, `SEVERINO_EXPORTS_ROOT`
      live outside the app code directory and are writable only by the service
      user (`chmod 750`).
- [ ] The committed `severino-hq-backup.timer` is active, its archives are age
      encrypted, and off-host replication is monitored.
- [ ] Restore drill done once, and documented locally.
- [ ] Superuser created via `manage.py createsuperuser`; no shared accounts.
- [ ] If SSO is enabled, Pocket ID has the group and the client
      [Single Sign-On](Single-Sign-On.md#client) makes.
- [ ] If SSO is enabled, the HQ OIDC client's back-channel logout URL is
      `https://hq.example.com/oidc/backchannel-logout/`, and its Allowed User
      Groups are the groups `SEVERINO_OIDC_ROLE_GROUPS` names, so a person who
      loses them is signed out of HQ at once. Each agent client's Allowed User
      Groups are set the same way.
- [ ] If SSO is enabled, the HQ OIDC client's Logout Callback URL is
      `https://hq.example.com/accounts/login/?signed_out=1`, so signing out
      returns to HQ rather than stopping on Pocket ID.
- [ ] If SSO is enabled, `SEVERINO_OIDC_ROLE_GROUPS=admins=operator`.
- [ ] Each setup step the Connections page's Pocket ID card lists is done.
      HQ reads it there at each apply of its API, and at least twice a day:
      HQ's sign-in and manager clients each pin HQ's key alone with replay
      protection on and hold no secret, and the default claim-mapping policy
      puts `groups` in access tokens. One that
      read right and stops is a finding. The card also shows each client's
      Allowed User Groups and device code, and the sign-up, login code and
      passkey settings, for the operator to judge.
- [ ] The Pocket ID HQ client has PKCE enabled; HQ uses S256 in addition to
      confidential-client authentication.
- [ ] Documentation index records carrying secrets are flagged
      `sensitivity=sensitive` or `restricted` (these are excluded from
      automated retrieval).
- [ ] MCP callers authenticate only with an access token from the identity
      provider, one client per agent, so every call names its agent. There is no
      shared static bearer; without the provider configured, MCP is off.
- [ ] A destructive capability called by an agent, or its change to public
      DNS, waits for an operator's approval unless a rule explicitly allows
      it for that agent or surface. An automation procedure that changes a
      machine waits for one every time an agent asks, and no rule allows it.
- [ ] The app environment's source of truth is the 1Password app-environment
      item. It is rendered to the root-only noswap tmpfs at
      `/run/severino-hq-secrets/web/`, never to the runner-writable checkout,
      and `hq-host run-web` binds it read-only into the container, where HQ's
      settings read it (`SEVERINO_APP_ENV_PATH`).
- [ ] What HQ's database keeps of a secret:
      - A value sealed to the controller, whose private half the web never
        holds ([Secrets](Secrets.md#sealing-to-the-controller)): what a person
        hands HQ for a record, such as a calendar feed's address, and the
        tokens of a person's GitHub account. Storing is refused outright when
        HQ has no key to seal to, never downgraded to plaintext.
      - A session's refresh token, in the clear, which is no use without HQ's
        client key ([Session renewal](#session-renewal)).
      - A live session's ID, as Django stores it. Whoever holds a copy of the
        database can act as each person whose session has not ended, from a
        network HQ lets in, so guard its copies as credentials.
      - The break-glass password, as its Argon2 hash.
- [ ] The sealed value reaches only the controller, still sealed. It appears in
      no serializer, no API response, and not in the reply to the call that
      supplied it.
- [ ] The controller bridge listens on its Unix socket only: no web route
      reaches a bridge action, the socket's directory admits the web account
      alone, and both ends refuse a peer that is another uid. The controller's
      container mounts that directory read-only and holds neither HQ's
      database nor its application environment. A controller report's
      writer takes the bridge's admission (`Admitted` in
      `bridge_actions.py`), which only the bridge makes as it runs the
      report, so no other door has one to hand a writer. It is a sealed
      token (`sealing.py`): its seal lives only in the closure that runs the
      reports, and a writer reads it only through `admission`, which refuses
      a stand-in.
- [ ] Provider credentials remain outside the web container entirely. The
      bridge strikes in place every string of a controller report that has a
      secret's shape or sits under a name a secret travels under
      (`hq/domains/control_plane/secret_shapes.py`, its words in
      `hq_bridge/secret_words.py`), and keeps the rest of the report.
- [ ] The Connect reader token can read only the vault `host.json` names. It
      is a host-bound encrypted systemd credential, never a file in that vault.
      Without a TPM, the credential key sits on the same disk as the
      ciphertext, so an offline disk or root compromise reads it.
- [ ] `severino-hq-secrets.timer` is enabled and its last service run
      succeeded. Refresh validates every output before installation and restarts
      HQ when web secrets change. Existing bind mounts use in-place writes;
      rotation is not a multi-file transaction ([Secrets](Secrets.md)).
- [ ] The MCP client connects to `https://<hq-host>/api/mcp/`, and the proxy
      forwards `/api/mcp/` and `/.well-known/oauth-protected-resource/api` to HQ.
- [ ] `SEVERINO_API_RESOURCE` is `https://<hq-host>/api`, the Pocket ID API
      resource's identifier. Both machine doors sit under its path, so one
      audience covers them, and the metadata names what a token is asked for.
- [ ] Each agent's grant on the Agents page ([Agents](#agents)) holds only
      the permissions it actually needs, and HQ's manager client holds only
      the permissions [Pocket ID](#pocket-id) names on Pocket ID's API.
- [ ] `SEVERINO_FINDINGS_AUTO_REMEDY` is on only once the repairs it would
      queue have been watched being proposed.
- [ ] The DNS-01 token is its own connection item, with only Zone Read and
      DNS Edit on the zones it renews, and is not the Cloudflare API token.
- [ ] The Worker's deploy token is its own item, with Workers Scripts Write
      alone, on the `inbound-worker` environment only, which deploys from
      `main` alone ([The inbound-events Worker](#the-inbound-events-worker)).
- [ ] No personal SSH private key is rendered for the controller. Its
      identities are SSH Key items generated by 1Password, remote host keys
      are pinned in the connection registry, and each public key is authorized
      only for its declared target and deployment role.

## What HQ does not do

- Talk to the public internet from the app server *with a credential*. Every
  outside read the web process makes goes through one reader
  (`fetch` in `hq/platform/application/http_read.py`) and carries none: the
  public-registry lookups behind `lookup.name.read` and
  `lookup.address.read`, GitHub's public API, an image registry's anonymous
  pull token, OSV, and a person's picture from their identity provider.
- Give a lookup a credential. The reads above carry none, which is why they
  run in the web process, rather than being queued through the controller
  like provider work.
- Read contact submissions from the web process. The controller reads and
  changes them through the Cloudflare API connection.
- Run a customer portal, or answer a webhook itself. Providers' webhooks
  reach the inbound-events Worker, which HQ dials out to
  ([The inbound-events Worker](#the-inbound-events-worker)).
- Decrypt an encrypted documentation source. HQ indexes documentation, and
  the source stays separate.
- Store an access token an agent or a device sends. What HQ does keep of a
  secret, and how, is in the [Production checklist](#production-checklist). The
  documentation index is metadata-only.
- Expose arbitrary commands, Django shell, raw SQL, SSH, deployments, receipt
  file contents, or runbook bodies through MCP.
