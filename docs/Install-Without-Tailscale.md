# Install without Tailscale

This takes a Linux server on a company or home network to an HQ you are signed
in to from your laptop, over HTTPS at a name of yours. A proxy on the server
answers for it, and only devices on the network you name can open it
([what that admits](Security.md#a-network-let-in)).

## What you need

- **The server and Docker Engine** that [Install](Install.md#what-you-need) asks for.
- **A name for HQ**, here `hq.example.com`, that your devices find the server by.
  Have the network's DNS answer it with the server's address. For your laptop
  alone, add both to its hosts file instead, as `10.0.0.5 hq.example.com`.
- **A certificate your devices trust** for that name: one
  [you made for this network](Lab-Template.md#1-make-the-labs-certificates), or one
  your company issued. For a laptop or two, the proxy makes its own.

## 1. Check HQ's signature and take its installer out

Paste the first block of the [latest release](https://github.com/joeseverino/severino-hq/releases/latest).
It prints the checks cosign made. Where the signature is wrong, nothing is copied.

## 2. Install

The release carries this block too, with its own digest in place of `DIGEST`:

```sh
sudo hq-host install --address https://hq.example.com ghcr.io/joeseverino/severino-hq@sha256:DIGEST
```

It names everything the machine lacks at once, each with what puts it right. Then
it asks which network to let in, which is your laptop's and may not be the
server's, and for the name and password you will sign in with:

```text
This machine: systemd 257, Docker 29.10.2, 41 GB free. Ready.
HQ's sign-in page opens to every device on the network you let in, and to no other. This server is on 10.0.0.0/24.
Network to let in: 10.0.0.0/24
Your name in HQ: ana
Password:
Password again:
```

It ends with `HQ is healthy`. Where it stops, run it again: it goes on from there.

## 3. Serve it

Install [Caddy's own package](https://caddyserver.com/docs/install#debian-ubuntu-raspbian).
Then give it HQ, in place of the sample page a new Caddy serves:

```sh
sudo tee /etc/caddy/Caddyfile >/dev/null <<'EOF'
hq.example.com {
	tls internal
	reverse_proxy 127.0.0.1:8000
}
EOF
sudo systemctl reload caddy
```

- **With a certificate your devices already trust**, write `tls /etc/caddy/hq.crt /etc/caddy/hq.key` for
  `tls internal`, put the two files there, readable by `caddy`, and go on to step 5.
- **With a name in public DNS**, Caddy's [DNS challenge](https://caddyserver.com/docs/automatic-https#dns-challenge)
  gets a certificate every device trusts, and opens no port.
- **With another proxy**, set `X-Forwarded-For` to the device's address, or every
  device counts as the server, and `X-Forwarded-Proto` to `https`.

## 4. Trust it

`tls internal` has Caddy sign with an authority of its own, which each device is
told to trust. Put its certificate in your home on the server:

```sh
sudo install -m 0644 /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt ~/hq-root.crt
```

Copy it to your laptop and trust it there, with one of:

| On | Run |
| :--- | :--- |
| a Mac | `sudo security add-trusted-cert -d -k /Library/Keychains/System.keychain hq-root.crt` |
| Windows, as administrator | `certutil -addstore Root hq-root.crt` |

Whoever holds the server could then vouch for any site to that laptop. A team
uses a certificate whose authority's key is not on the server.

## 5. Sign in

Open `https://hq.example.com` on your laptop. **Get started**, on the dashboard, lists
what a new HQ can do next, a [provider](Install.md#4-connect-a-provider) first.

## 6. Let others in

- **Another person** has an account of their own, which may do all yours may:
  `sudo docker exec -it severino-hq python manage.py createsuperuser`. For a team, or
  someone who should only look, set up [Single Sign-On](Single-Sign-On.md), which
  runs on Pocket ID.
- **Another network** is let in beside the first:

```sh
sudo hq-host install --network 10.0.1.0/24
```

## When it does not work

| What you see | What to do |
| :--- | :--- |
| `This device's network is not let in here` | let it in, as above |
| The browser finds no such site | the name does not lead to the server from this device |
| The browser does not trust the certificate | do step 4 on this device |
| Anything else | `sudo hq-host check`, then [Install's own list](Install.md#when-it-does-not-work) |
