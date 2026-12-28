# Install

Two pasted blocks take a Linux server to an HQ you are signed in to. HQ makes
its own keys and derives the rest from one answer, its address.

## What you need

- **A Linux server you have `sudo` on**, x86-64, with systemd 257 or later:
  Debian 13 or Ubuntu 26.04. HQ's image is built for amd64 alone, so a
  Raspberry Pi cannot run it.
- **Docker Engine** on it, from [Docker's own
  packages](https://docs.docker.com/engine/install/). A snap's Docker, rootless
  Docker and `userns-remap` do not work.
- **The server on your [tailnet](https://tailscale.com/kb/1017/install)**, with MagicDNS
  and HTTPS Certificates on in Tailscale's [DNS settings](https://login.tailscale.com/admin/dns).
  HQ then answers your tailnet and nothing else. On a private network,
  [install without Tailscale](Install-Without-Tailscale.md).

There is nothing to fork, and no other account: not GitHub, 1Password or
Cloudflare. To look around first, [try it on your laptop](../README.md).

## 1. Check HQ's signature and take its installer out

Each [release](https://github.com/joeseverino/severino-hq/releases/latest)
carries both blocks with its own digest in place of `DIGEST`: copy them there.

```sh
sudo docker run --rm ghcr.io/sigstore/cosign/cosign:v3.1.7@sha256:14c59b6bf8c81a92558aef3628978860e0ca4997797cff8d1bb363d61266134d verify \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/joeseverino/severino-hq/.github/workflows/compose.yml@refs/heads/main \
  --certificate-github-workflow-repository joeseverino/severino-hq \
  --certificate-github-workflow-ref refs/heads/main \
  ghcr.io/joeseverino/severino-hq@sha256:DIGEST >/dev/null &&
sudo docker run --rm --network none --user 0 --volume /usr/local/sbin:/out \
  ghcr.io/joeseverino/severino-hq@sha256:DIGEST install -m 0755 /app/deploy/bin/hq-host /out/
```

It prints the checks cosign made. Where the signature is wrong, nothing is
copied.

## 2. Install

```sh
sudo hq-host install ghcr.io/joeseverino/severino-hq@sha256:DIGEST
```

It first checks the machine and names everything it lacks at once, each with
what puts it right. Then it asks for HQ's address, where Enter takes the name
Tailscale gives this server, and for the name and password you will sign in
with, 12 characters or more. The rest takes a few minutes and asks nothing:

```text
This machine: systemd 257, Docker 29.10.2, 41 GB free, Tailscale up. Ready.
HQ's address [https://box.example.ts.net]:
Your name in HQ: ana
Password:
Password again:
```

It ends with `HQ is healthy` and the address to open. Where it stops, run it
again: it goes on from there, and on a finished install it changes nothing.

## 3. Sign in

Open the address from a device on your tailnet. The first time takes a few
seconds, while Tailscale fetches the certificate. **Get started**, on the
dashboard, lists what a new HQ can do next, and each step goes once it is done.

## 4. Connect a provider

HQ knows what its connections can read. For each provider, **Connections** says
which credential to make and which permissions to tick. Then give it to HQ on the
server, which asks for it without showing it, tries it and keeps it encrypted:

```sh
sudo hq-host connect tailscale
```

No page of HQ asks for a provider's credential. With no provider named, the
command lists what this server keeps ([Secrets](Secrets.md#kept-on-this-machine)).

## Is it well?

```sh
sudo hq-host check
```

One line for each thing it checks: HQ answers, its secrets were rendered, and
the server is set up as its release sets it up. `FAIL` marks a line that
needs attention, and the line says what to do.

## Updates

`sudo hq-host install` with a later release's digest updates HQ. It checks the
signature, tries the release on a copy of your data, switches to it, and goes
back where it does not become healthy. A release older than the one running is
refused.

## When you want more

| To | See |
| :--- | :--- |
| Back HQ up every night, and restore it | [Backup](Backup.md) |
| Sign in through Pocket ID, with passkeys | [Single Sign-On](Single-Sign-On.md) |
| Let an AI agent in | [AI and HQ](AI.md#let-an-agent-in) |
| See a provider's change in seconds, not at the next reading | [Provider Events](Provider-Events.md) |
| Read credentials from a 1Password vault | [Secrets](Secrets.md#setting-up-1password-connect) |
| Run images you built and signed from your own copy | [Blueprint Setup](Blueprint-Setup.md) |
| Add extensions, which takes your own copy | [Extensions](Plugins.md#composition) |
| Hold HQ to its advanced security checks | [Security checks](Security-Checks.md) |

## When it does not work

| What you see | What to do |
| :--- | :--- |
| `this machine is not ready for HQ` | each line under it says what is missing and what puts it right; nothing was changed |
| `is not signed by this repository's compose workflow` | copy the digest again from the release |
| `Host setup failed` | `sudo less /var/log/severino-hq/setup.log` names the task, also once the server is put back as it was; run the install again once it is put right |
| HQ answers 400 | open it at the name in `/etc/severino-hq/host.json`. To change that, edit a copy and `sudo hq-host install --config COPY` |
| `This server does not accept connections from this device's network` | the device's network is not let in: `sudo hq-host install --network NETWORK`, such as `10.0.0.0/24`, lets it in too, behind [a proxy of yours](Install-Without-Tailscale.md) |
| The browser says HQ redirects too often | your proxy does not set `X-Forwarded-Proto` |
| You forgot the password | `sudo docker exec -it severino-hq python manage.py changepassword NAME` |
| Anything else | `sudo hq-host check`, then [Deployment](Deployment.md#verifying) |
