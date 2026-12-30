# Install without Tailscale

This takes a Linux server on a private network to an HQ you are signed
in to from your laptop, over HTTPS at a name of yours. A proxy on the server
answers for it, and only devices on the network you name can open it
([what that admits](Security.md#a-network-let-in)).

## What you need

- **The server and Docker Engine** that [Install](Install.md#what-you-need) asks for.
- **A name for HQ**, here `hq.example.com`, that your devices find the server by.
  Have the network's DNS answer it with the server's address. For your laptop
  alone, add both to its hosts file instead, as `10.0.0.5 hq.example.com`. With no DNS
  server of your own, [run one here](#dns-on-the-same-server).
- **A certificate your devices trust** for that name: one your own authority issued,
  or one [you make](#7-use-a-certificate-of-your-own). For a laptop or two, the proxy
  makes its own.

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
This server is ready: systemd 257, Docker 29.10.2, 41 GB free.
Only devices on the network you choose can open HQ's sign-in page. This server is on 10.0.0.0/24.
Network to let in: 10.0.0.0/24
Your name in HQ: ana
Password:
Password again:
```

It ends with `HQ is healthy`. Where it stops, run it again: it goes on from there.

## 3. Serve it

Install [Caddy's own package](https://caddyserver.com/docs/install#debian-ubuntu-raspbian).
Then give it HQ, in place of the sample page a new Caddy serves. With the
`admin` line, only root and Caddy's own account can change what Caddy serves. Without
it, any program on the server can. The lines under it have Caddy's own certificates
renewed at once when it starts after weeks off
([a fault in Caddy](https://github.com/caddyserver/caddy/issues/8533)).

```sh
sudo tee /etc/caddy/Caddyfile >/dev/null <<'EOF'
{
	admin unix//var/lib/caddy/admin.sock
	storage_clean_interval off
	pki {
		ca {
			intermediate_lifetime 365d
		}
	}
}

hq.example.com {
	tls internal
	reverse_proxy 127.0.0.1:8000
}
EOF
sudo systemctl restart caddy
```

- **With a certificate your own authority issued**, or one you make,
  [have Caddy use it](#7-use-a-certificate-of-your-own), and go on to step 5.
- **With a name in public DNS**, Caddy's [DNS challenge](https://caddyserver.com/docs/automatic-https#dns-challenge)
  gets a certificate every device trusts, and opens no port.
- **With Caddy in a container** on the host's network, add that site to the
  `Caddyfile` it reads and run `sudo docker exec caddy caddy reload --config /etc/caddy/Caddyfile`.
  HQ publishes sites only through such a Caddy. If you want that, start
  [one set up for HQ](Deployment.md#connecting-a-caddy-server) here instead of the package.
- **With another proxy**, set `X-Forwarded-For` to the device's address, or every
  device counts as the server, and `X-Forwarded-Proto` to `https`.

## 4. Trust it

`tls internal` has Caddy sign with an authority of its own, which each device is
told to trust. Put its certificate in your home on the server, and have the server trust
it too, since HQ reads your Forgejo and Pocket ID through Caddy:

```sh
sudo install -m 0644 /var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt ~/hq-root.crt
sudo install -m 0644 ~/hq-root.crt /usr/local/share/ca-certificates/ && sudo update-ca-certificates
```

From a Caddy in a container, the first line is `sudo docker exec caddy cat /data/caddy/pki/authorities/local/root.crt > ~/hq-root.crt`.

Copy it to your laptop and trust it there, with one of:

| On | Run |
| :--- | :--- |
| a Mac | `sudo security add-trusted-cert -d -k /Library/Keychains/System.keychain hq-root.crt` |
| Windows, as administrator | `certutil -addstore Root hq-root.crt` |
| Linux, in Chrome | open `chrome://settings/certificates` and import `hq-root.crt` as trusted |

Whoever holds the server could then vouch for any site to that laptop.

## 5. Sign in

Open `https://hq.example.com` on your laptop. **Get started**, on the dashboard, lists
what a new HQ can do next, a [provider](Install.md#4-connect-a-provider) first.

## 6. Let others in

- **Another person** has an account of their own, which may do all yours may:
  `sudo docker exec -it severino-hq python manage.py createsuperuser`. For a team, or
  someone who should only look, set up [Single Sign-On](Single-Sign-On.md), which
  runs on Pocket ID.
- **An AI agent** signs in through Pocket ID too: [Let an agent in](AI.md#let-an-agent-in).
- **Another network** is let in beside the first:

```sh
sudo hq-host install --network 10.0.1.0/24
```

## 7. Use a certificate of your own

On your own computer, with OpenSSL 3 or later, make an authority and a certificate
for HQ. Put your domain in place of `example.com`: the authority can vouch for names
in it alone. Skip this where your own authority issued `hq.crt` and `hq.key`.

```sh
openssl req -x509 -newkey rsa:3072 -noenc -days 3650 -subj "/CN=HQ CA" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -addext "nameConstraints=critical,permitted;DNS:example.com" \
  -keyout hq-ca.key -out hq-ca.crt
openssl req -x509 -CA hq-ca.crt -CAkey hq-ca.key -newkey rsa:3072 -noenc -days 825 \
  -subj "/CN=hq.example.com" -addext "subjectAltName=DNS:hq.example.com" \
  -addext "basicConstraints=critical,CA:FALSE" -addext "extendedKeyUsage=serverAuth" \
  -keyout hq.key -out hq.crt
```

Keep `hq-ca.key` in your password manager and off the server: the second command
makes HQ's next certificate with it. A certificate lasts 825 days, the longest
[Apple's devices accept](https://support.apple.com/en-us/103769).

Copy `hq.crt` and `hq.key` to the server and, beside them there, give them to Caddy:

```sh
sudo install -m 0644 hq.crt /etc/caddy/hq.crt
sudo install -m 0640 -g caddy hq.key /etc/caddy/hq.key && rm hq.key
sudo sed -i 's|tls internal|tls /etc/caddy/hq.crt /etc/caddy/hq.key|' /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

Trust `hq-ca.crt` on the server and each device as step 4 trusts `hq-root.crt`. For Firefox on Linux,
put it in `/etc/ssl`, and `{"policies": {"Certificates": {"Install": ["/etc/ssl/hq-ca.crt"]}}}`
in `/etc/firefox/policies/policies.json`.

## DNS on the same server

AdGuard Home answers your network's names, and once connected HQ writes them as
it publishes sites. Ubuntu's own resolver holds port 53 at `127.0.0.53`, so give AdGuard the server's
address and leave that one as it is:

```sh
sudo docker run -d --name adguard --restart unless-stopped \
  --publish 10.0.0.5:53:53/tcp --publish 10.0.0.5:53:53/udp \
  --publish 10.0.0.5:3000:3000 --publish 127.0.0.1:3080:80 \
  --volume adguard-work:/opt/adguardhome/work --volume adguard-conf:/opt/adguardhome/conf \
  adguard/adguardhome
```

1. Open `http://10.0.0.5:3000` and go through its steps with the ports as they
   are. Press the last button, **Open dashboard**, which saves them. The page it opens
   does not load, since its settings are now at `127.0.0.1:3080`, for the server alone.
2. Connect it to HQ, which asks for its password. `manages=yes` is what lets HQ write names:

   ```sh
   sudo hq-host connect adguard url=http://127.0.0.1:3080 username=ana manages=yes
   ```

3. In HQ, open **Infrastructure**, **All records**, press **Add a record**, and add an internal
   DNS record for each name the server serves already, HQ's own among them. HQ writes the
   record of each site you publish from here on.
4. Have your router hand out `10.0.0.5` as the network's DNS server, and the server itself
   ask it for your domain. The last line prints `10.0.0.5`:

   ```sh
   sudo install -d /etc/systemd/resolved.conf.d
   printf '[Resolve]\nDNS=10.0.0.5\nDomains=~example.com\n' | sudo tee /etc/systemd/resolved.conf.d/hq.conf
   sudo systemctl restart systemd-resolved
   getent hosts hq.example.com
   ```

Where the server's address changes, start the container again and repeat step 4 with the new one.

## Containers

HQ reads containers, images, networks and volumes through [Portainer](https://docs.portainer.io), and
shows none without it. This one answers the server alone:

```sh
sudo docker run -d --name portainer --restart unless-stopped --publish 127.0.0.1:9000:9000 \
  --volume /var/run/docker.sock:/var/run/docker.sock --volume portainer:/data \
  portainer/portainer-ce:lts --http-enabled --host unix:///var/run/docker.sock
```

1. On your laptop, run `ssh -L 9000:127.0.0.1:9000 ana@10.0.0.5` and open `http://localhost:9000`. Make its
   administrator with the last setup token `sudo docker logs portainer` shows. After five
   minutes it takes none: run `sudo docker restart portainer` and use the new one.
2. Under **My account**, **Access tokens**, add one. It has to be the administrator's, since Portainer
   hides from anyone else the containers it did not start.
3. Give it to HQ, which only reads with it. To have HQ start and stop containers too, add `manages=yes`:

   ```sh
   sudo hq-host connect portainer url=http://127.0.0.1:9000
   ```

When something does not work, run `sudo hq-host check`, then see [Install's list](Install.md#when-it-does-not-work).
