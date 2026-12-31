# Severino HQ

[![Deploy](https://github.com/joeseverino/severino-hq/actions/workflows/deploy.yml/badge.svg)](https://github.com/joeseverino/severino-hq/actions/workflows/deploy.yml)
&nbsp;[![Scorecard](https://github.com/joeseverino/severino-hq/actions/workflows/scorecard.yml/badge.svg)](https://github.com/joeseverino/severino-hq/actions/workflows/scorecard.yml)
&nbsp;![python](https://img.shields.io/badge/python-3.15-blue)

Severino HQ is a self-hosted web app for the servers, containers, domains and
services you run.

- **It shows what you run.** HQ reads each provider you connect
  ([which ones](#what-it-works-with)) and joins what they say into one picture,
  with a page for every machine, service and domain.
- **It says what needs doing:** a certificate about to expire, an update to
  approve, a container that stopped, each with what fixes it.
- **It makes changes** (a DNS record, a proxy route, a container update)
  through one path that checks who asks, can wait for approval and records
  what was done, the same for a person, a script or [an AI agent](docs/AI.md).
- **It keeps the rest beside it:** projects, assets, expenses, receipts and an
  index of your documentation, linked to each other.

Each person signs in as an operator, who can do everything, or a viewer, who
only reads. Everyone sees the same machines and services:
HQ is not built to keep tenants apart.

**See it.** The [demo](https://demo.jseverino.com/) is HQ's own pages filled
with an example homelab, saved as a static site
([how it is built](demo/README.md)).

**Try it on your laptop.** With Docker, and nothing to clone or set:

```sh
docker run --rm --platform linux/amd64 -p 127.0.0.1:8000:8000 ghcr.io/joeseverino/severino-hq hq-trial
```

It serves the demo's example homelab to this computer alone, needs no account
or credential, and prints an `Open:` link that signs you in. Ctrl-C ends it,
and nothing in it is kept. The image is built for amd64, which `--platform`
tells an Apple silicon Mac. To change HQ, start from
[Working on it](#working-on-it).

**Run it for real.** [Install](docs/Install.md) is two pasted blocks on a Linux
server: x86-64, with Docker and systemd 257 or later (Debian 13 or Ubuntu
26.04), on a [Tailscale](https://tailscale.com) network, which is where HQ
answers by default, or on [a network you name](docs/Install-Without-Tailscale.md).
It takes no fork and no other account.

![The Severino HQ dashboard on the demo's example homelab: a change an agent asked for waits for approval, above the infrastructure figures, the calendar and the projects](docs/images/dashboard.png)

Nothing a connection can report is typed in. A controller holds the
credentials and reads what each can see; HQ stores the readings, derives the
rest, and changes nothing through a connection you have not let make changes
([Derived Facts](docs/Derived-Facts.md)).

![What HQ derives: the controller reads what each credential sees, readings are joined into one relation graph that every surface reads, and every write passes the manages gate](docs/diagrams/derived-infrastructure.png)

<sup>Source: [`docs/diagrams/derived-infrastructure.mmd`](docs/diagrams/derived-infrastructure.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

An extension adds a whole domain to HQ (its pages, data and work) from its own
repository. This one names none of them: it holds the contract they meet at
([Plugins](docs/Plugins.md)).

## What it works with

<!-- Written by `mise run fix` from each adapter's WORKS_WITH. -->

| Provider | HQ reads | HQ changes |
| :--- | :--- | :--- |
| [Cloudflare API](docs/Connections.md#cloudflare-api) | Domains, DNS, visits, tunnels, Workers, and more | DNS, TLS, and more |
| [Portainer](docs/Connections.md#portainer) | Containers, images, networks, volumes, load | Start, stop, restart |
| [SSH](docs/Connections.md#ssh) | Caddy sites, open ports, logins, restarts due | Caddy sites, certificates |
| [Tailscale](docs/Connections.md#tailscale) | Devices, users, access policy, DNS, settings | Devices, access policy |
| [AdGuard Home](docs/Connections.md#adguard-home) | DNS records, devices, lookups, settings | DNS records |
| [GitHub App](docs/Connections.md#github-app) | Repositories, pull requests, workflows, and more | Pull requests, deploys, an account someone connected |
| [1Password](docs/Connections.md#1password) | Credentials kept there | Certificates |
| [ACME certificate authority](docs/Connections.md#acme-certificate-authority) | Nothing | Certificates |
| [Cloudflare R2 backups](docs/Connections.md#cloudflare-r2-backups) | The newest backup copy | Adds backup copies |
| [Events Worker](docs/Connections.md#events-worker) | Other providers' events | Nothing, only reads |
| [Forgejo](docs/Connections.md#forgejo) | Your servers' sites in git | Your servers' sites in git |
| Ansible | Playbooks and their runs | What a playbook changes |
| Calendar feeds | Events | Nothing, only reads |
| Pocket ID | Clients, settings | HQ's own API, sign-in addresses |
| HQ's own machine | Firewall, disk, restarts due, HQ's units | HQ's units |
| National Weather Service | Forecast and alerts | Nothing, only reads |
| Public registries | Domains, addresses, images, vulnerabilities | Nothing, only reads |

<!-- End of the written table. -->

Not yet:

- **A git host other than github.com for more than sites.** On Forgejo HQ keeps your sites, and no other file. It works with neither GitLab nor GitHub Enterprise Server.
- **Single sign-on other than through Pocket ID.** Without it, people sign in with a password, and no agent or API client connects.
- **A reverse proxy other than Caddy.** HQ neither reads nor changes its sites.
- **Containers with no Portainer in front of them**, or on Kubernetes.
- **DNS records outside Cloudflare and AdGuard Home.**

## Stack

| | |
| :--- | :--- |
| Application | [Django 6.1](https://www.djangoproject.com) on Python 3.15, served by Uvicorn over ASGI |
| Data | SQLite in WAL mode, migrations through the ORM |
| UI | server-rendered templates and plain CSS, no build step; scripts progressively enhance |
| Interfaces | web, the `/api/v2/` machine API (OpenAPI 3.2, derived), MCP over Streamable HTTP, a CLI, and `hq_sdk` for extensions |
| Controller | Go: `hq-controller` reads and changes providers, `hq-secrets` renders credentials, `hq-host` runs the host |
| Secrets | encrypted on the host by `systemd-creds`, or one 1Password vault read through Connect on loopback; rendered to a `noswap` tmpfs |
| Host | one Linux machine: systemd runs the container, the controller and the scheduled work |
| Toolchain | [mise](https://mise.jdx.dev) pins every tool by checksum and runs every gate as a task, the same on a laptop, in an agent's worktree and in CI; uv locks Python; Renovate moves the pins |
| Delivery | GitHub Actions: CI on the pull request, then Sign (Sigstore) and Deploy on a self-hosted runner after approval |
| Tests | Django's runner in parallel, Playwright on WebKit for layout and navigation, and on Chromium in CI, Go tests, shell suites, CodeQL, Scorecard, Trivy |

## Security

- Reached over your tailnet, or a private network you name. No public route,
  registration or Django admin. Every page but sign-in needs a session, and the
  API and MCP a token.
- One write path. Every mutation is a capability: authorized in the
  application layer, schema-validated, atomic, audited, and idempotent for
  machines. Agents can be held for approval or paused globally.
- Credentials stay out of the web process. The controller holds provider
  credentials in a separate, short-lived container; HQ's database and
  environment never enter it, and it reaches HQ only over a Unix socket that
  checks the peer's uid.
- A strict CSP with nonces and Trusted Types; no inline scripts or handlers.
- The deployed image is the one Sign signed: the host verifies the
  signature as root before running it, and the runner holds one sudo rule
  and no Docker access.

To report a flaw, see [`.github/SECURITY.md`](.github/SECURITY.md).

A service's page shows the path a request takes to it, each step read from
its source, with what breaks if that step fails.

![A service's page: its path from the device to the app, each step's state, what breaks if it fails, and where each was read](docs/images/service.png)

## Verify it yourself

```sh
mise run check
```

runs CI's lint, test, browser, build and scan gates, at the same pinned
versions.

- The host/extension boundary is tested in both directions:
  the extension check's Ruff `banned-api` rejects an extension importing
  anything of the host's but `hq_sdk`, and `hq/platform/application/tests/test_plugins.py` fails when a
  host file names an installed extension.
- Architecture rules (MCP reads no model, no view writes one) are import
  contracts in `pyproject.toml` and tests, listed in
  [New Domain](docs/New-Domain.md#rules).
- A composition's signature checks against the one identity `hq-host deploy`
  requires, the signer in `deploy/outcomes.json`; each live release's Deploy
  summary prints the `cosign verify` command for its image.
- [Scorecard](https://github.com/joeseverino/severino-hq/actions/workflows/scorecard.yml)
  and CI's scan job publish to code scanning; the ruleset holds a merge on an alert.

## How a change reaches production

```mermaid
flowchart LR
  pr["Pull request:<br/>build the image, test it"] --> sign["Merge:<br/>sign that image"]
  sign --> rehearse["Rehearse on a copy of<br/>production's data"]
  rehearse --> approve["A person<br/>approves"]
  approve --> deploy["Deploy, or roll back<br/>if unhealthy"]
```

A change is built and tested once, on its pull request. Merging signs that same
image, and the server tries it on a copy of its own data. Once a person approves,
the server checks the signature and the approval itself, then switches to it.
See [every deploy](https://github.com/joeseverino/severino-hq/actions/workflows/deploy.yml)
and [how it works](docs/Deployment.md).

## Working on it

```sh
git clone https://github.com/joeseverino/severino-hq.git && cd severino-hq
mise trust && mise install
mise run dev
```

It ends on an `Open:` link, and each start opens the data the last one left;
`--fresh` deletes it and begins anew.

`mise tasks` lists the tasks to start from; a task's `--help` says when to use it. People and
agents work to [`AGENTS.md`](AGENTS.md), the engineering contract.

## Documentation

| | |
| :--- | :--- |
| [Install](docs/Install.md) | HQ on a server of yours, in two pasted blocks |
| [AI and HQ](docs/AI.md) | what an AI agent can do in HQ, and how you hold it |
| [Install without Tailscale](docs/Install-Without-Tailscale.md) | the same on a private network, over HTTPS at a name of yours |
| [Forgejo](docs/Forgejo.md) | a private git host for HQ on your own server |
| [Single Sign-On](docs/Single-Sign-On.md) | signing in through Pocket ID, with passkeys |
| [Provider Events](docs/Provider-Events.md) | hearing from providers as things change |
| [Connections](docs/Connections.md) | what to create for each provider, and how to give it to HQ |
| [Settings](docs/Settings.md) | every setting HQ reads, yours first |
| [Caddy](docs/Caddy.md) | having HQ manage a server's Caddy, and its sites from git |
| [Glossary](docs/Glossary.md) | the words these docs use for HQ's own parts |
| [Architecture](docs/Architecture.md) | one application core, every interface, and the infrastructure control plane |
| [Playbooks](docs/Playbooks.md) | writing, adopting, running and applying Ansible playbooks |
| [Derived Facts](docs/Derived-Facts.md) | readings, joins, relationships, adoption |
| [API](docs/API.md) | the machine API: tokens, routes, errors, safe retries |
| [Plugins](docs/Plugins.md) | the extension contract, admission and composition |
| [New Domain](docs/New-Domain.md) | adding a host domain, and the tests that hold its rules |
| [Design](docs/Design.md) | the UI's rules that hold across parts |
| [Development](docs/Development.md) | setup, gates, browser checks, repository layout |
| [Dependencies](docs/Dependencies.md) | where every pin lives and how to move one |
| [Structural Gate](docs/Structural-Gate.md) | what the duplication gate fails, and asking the code graph |
| [Deployment](docs/Deployment.md) | how a change reaches production, and how the host is set up and checked |
| [Secrets](docs/Secrets.md) | where each credential is kept, and how to add, rotate and revoke one |
| [Security](docs/Security.md) | the security design and the production checklist |
| [Security checks](docs/Security-Checks.md) | the checks every HQ enforces, and those it can be held to |
| [Backup](docs/Backup.md) | the nightly backup and a restore |
| [Blueprint Setup](docs/Blueprint-Setup.md) | running images from your own copy, and every value it changes |

## License

MIT; see [`LICENSE`](LICENSE).
