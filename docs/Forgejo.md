# A git host of your own

HQ keeps the files your server's Caddy runs in git, where each change is a
commit you can read and take back ([Sites from git](Deployment.md#sites-from-git)).
This puts that git on your own server: [Forgejo](https://forgejo.org), in one
container, with no account anywhere else. HQ does not install, run or update it.

## What you need

- **HQ installed** on the server ([Install](Install.md)), with Docker Compose.
- **A Caddy in Docker**, in a container named `caddy` on the host's network
  (`network_mode: host`), [set up for HQ](Deployment.md#connecting-a-caddy-server)
  and connected under the server's name, here `box`. The server has `git` and
  `openssh-client`, which read the repository and check its signatures.
- **A name for it**, `git.` and your domain, that the server and your devices find
  the server by.

## 1. Start it

HQ's image carries the files. Copy them out:

```sh
sudo docker cp severino-hq:/app/deploy/forgejo /opt/forgejo && cd /opt/forgejo
```

Then have it start Forgejo and set it up. Name the server as HQ does, your domain,
and every site your Caddy serves with the port it listens on, here Pocket ID. It adds
HQ and Forgejo by itself:

```sh
sudo ./setup.sh box example.com id.example.com=1411
```

It says what it made and what it found there already, then what to give HQ. Where
it stops, run it again: it goes on from there.

| It makes | What it is |
| :--- | :--- |
| `operator`, your account | Forgejo's one administrator |
| `hq`, HQ's account | reads and writes the one repository, with a token for each |
| `operator/servers`, a private repository | its `main` changes only by a pull request, squashed, which you or HQ merge |
| `reverse-proxy/box` in it | the server's `Caddyfile`, with those sites, and the list of sites HQ changes, `sites.caddy`, empty at first |
| `/etc/severino-hq-edge.json` and `/etc/severino-hq-edge.allowed_signers` | what tells the [receiver](Deployment.md#installing-the-receiver) on this server to take its files from there, and whose signature to ask for |

Forgejo signs each commit it makes with a key it alone holds. The passwords and
tokens are files in `/opt/forgejo/secrets`, which only root may read. Move your
password to your password manager and delete its file.

## 2. Serve it

It answers only on the server itself, at `127.0.0.1:3000`. Give it to your Caddy:

```caddyfile
git.example.com {
	tls internal
	reverse_proxy 127.0.0.1:3000
}
```

```sh
sudo docker exec caddy caddy reload --config /etc/caddy/Caddyfile
```

`tls internal` needs [this server and your devices to trust it](Install-Without-Tailscale.md#4-trust-it).
With a certificate of your own, name it there and in the new `Caddyfile`.

The new `Caddyfile` starts with an `admin` line, so only root can change what Caddy
serves. A Caddy started without that line cannot load the file. If yours was, put this
at the top of the `Caddyfile` it runs now, then run `sudo docker restart caddy` once:

```caddyfile
{
	admin unix//run/caddy-admin.sock
}
```

Sign in at `https://git.example.com` as `operator`. Once connected, the server runs
the new `Caddyfile` in place of its own, so read it first. Where a site of yours is
missing, add it with a pull request, a line each: `import private_ca id.example.com 1411`.
One that needs more than a name and a port is written there whole, as your Caddy has it.

## 3. Connect it in HQ

```sh
sudo hq-host connect forgejo repository='operator/servers' url='https://git.example.com' manages=yes
```

It asks for the read token, then the write token: `setup.sh` said where each is.
It keeps them once Forgejo has answered to both. Then delete both files.

HQ then asks for the new `Caddyfile` to be approved. A pull request you merge in
Forgejo waits for HQ's next reading: press **Refresh** beside Forgejo, under
**Connections**, to have it read now.

## 4. Publish a site

Where AdGuard Home is connected, HQ writes the site's DNS record. Otherwise have the
network's DNS answer the name with the server's address first. Then, under Infrastructure, open **Services** and press **Publish a site**: its name,
**Another app**, and the port the app listens on, on the server. HQ merges the
line in Forgejo, the server loads it, and each site is asked whether it still
answers.

The site's own page changes it with **Edit**, and takes it away with **Remove**
in its menu.

## Update it

Each release of HQ carries the Forgejo it was tried with. After you update HQ:

```sh
sudo docker cp severino-hq:/app/deploy/forgejo/. /opt/forgejo && cd /opt/forgejo
sudo docker compose up -d
```

Your data, passwords and tokens stay as they are. Back it up first.

## Back it up

Everything is in the volume `forgejo`: the repository, the accounts and the
signing key. Stop Forgejo while you copy it, and keep the copy as safe as a password:

```sh
cd /opt/forgejo && sudo docker compose stop
sudo sh -c 'umask 077 && docker cp -a forgejo:/var/lib/gitea/. - >/root/forgejo.tar'
sudo docker compose start
```

To restore it, on this server or a new one with `/opt/forgejo` copied to it:

```sh
cd /opt/forgejo && sudo docker compose down --volumes && sudo docker compose create
sudo sh -c 'docker cp -a - forgejo:/var/lib/gitea </root/forgejo.tar'
sudo docker compose start
```

## Replace the tokens

This ends both tokens of HQ's and writes new ones. Then
[connect it](#3-connect-it-in-hq) again with them:

```sh
sudo ./setup.sh --new-tokens box example.com
```
