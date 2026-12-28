# Lab Template

This puts HQ in a virtual machine template that many people copy, such as a VMware
Cloud Director vApp template. Each copy installs HQ at its first boot, with keys of
its own and no internet. Whoever starts a copy only opens HQ.

## What you need

- **A server for the template**, on the internet while you build it, with what
  [Install](Install.md#what-you-need) asks for but the tailnet, and
  [Caddy](https://caddyserver.com/docs/install#debian-ubuntu-raspbian). HQ was
  never installed on it. Give it no virtual TPM, which copies would share or lose.
- **A desktop** people open HQ from, on the same network. Its DNS or its hosts file
  names the server, as `10.0.0.5 hq.example.com`.
- **A computer of your own** with OpenSSL 3, which is in no template.

## 1. Make the lab's certificates

On your own computer, make an authority for the lab and a certificate for HQ. Put
your lab's domain in place of `example.com`: the authority can vouch for names in it alone.

```sh
openssl req -x509 -newkey rsa:3072 -noenc -days 3650 -subj "/CN=Lab CA" \
  -addext "keyUsage=critical,keyCertSign,cRLSign" \
  -addext "nameConstraints=critical,permitted;DNS:example.com" \
  -keyout lab-ca.key -out lab-ca.crt
openssl req -x509 -CA lab-ca.crt -CAkey lab-ca.key -newkey rsa:3072 -noenc -days 3650 \
  -subj "/CN=hq.example.com" -addext "subjectAltName=DNS:hq.example.com" \
  -addext "basicConstraints=critical,CA:FALSE" -addext "extendedKeyUsage=serverAuth" \
  -keyout hq.key -out hq.crt
```

Copy `hq.crt` and `hq.key` to the server and `lab-ca.crt` to the desktop. Keep
`lab-ca.key` in your password manager: it signs the lab's next certificate, and
no template needs it.

## 2. Trust the authority on the desktop

| On | Do |
| :--- | :--- |
| Windows, as administrator | `certutil -addstore Root lab-ca.crt` |
| Linux, for Firefox | put `lab-ca.crt` in `/etc/ssl`, and `{"policies": {"Certificates": {"Install": ["/etc/ssl/lab-ca.crt"]}}}` in `/etc/firefox/policies/policies.json` |

## 3. Serve HQ with its certificate

On the server, beside the two files:

```sh
sudo install -m 0644 hq.crt /etc/caddy/hq.crt
sudo install -m 0640 -g caddy hq.key /etc/caddy/hq.key && rm hq.key
sudo tee /etc/caddy/Caddyfile >/dev/null <<'EOF'
hq.example.com {
	tls /etc/caddy/hq.crt /etc/caddy/hq.key
	reverse_proxy 127.0.0.1:8000
}
EOF
sudo systemctl reload caddy
```

## 4. Say how a copy is reached and who signs in

```sh
sudo install -D -m 0600 /dev/null /etc/severino-hq/first-boot.json
```

Open it with `sudo nano /etc/severino-hq/first-boot.json`. `network` is the
desktop's. The password is the same in every copy, needs 12 characters or more, and
may not be a common one: HQ refuses it only once a copy installs.

```json
{"address": "https://hq.example.com", "network": "10.0.0.0/24", "name": "ana", "password": "PASSWORD"}
```

## 5. Prepare HQ

Paste the first block of the [latest release](https://github.com/joeseverino/severino-hq/releases/latest),
which checks HQ's signature and takes its installer out. Then, with that release's digest:

```sh
sudo hq-host prepare ghcr.io/joeseverino/severino-hq@sha256:DIGEST
```

## 6. Clean the server

This clears what copies may not share: the machine's ID, its SSH keys and its seeds. A
copy makes its own as it starts. The seed's unit stops first, or the shutdown writes
the seed again.

```sh
if command -v cloud-init >/dev/null; then sudo cloud-init clean --logs; fi
sudo install -d /etc/systemd/system/sshd-keygen.service.d
printf '[Unit]\nConditionFirstBoot=\n' | sudo tee /etc/systemd/system/sshd-keygen.service.d/missing.conf >/dev/null
sudo systemctl enable sshd-keygen.service
sudo systemctl stop systemd-random-seed.service
sudo rm -f /etc/ssh/ssh_host_* /var/lib/systemd/random-seed /var/lib/systemd/credential.secret
sudo truncate --size 0 /etc/machine-id
```

## 7. Shut down and capture

Run `sudo poweroff`, and capture the server and the desktop. In Cloud Director, choose
**Make identical copy**. Do not start the server again first: once cleaned it is a
copy, and installs HQ. Copies that keep one address each need a network of their own.

## What a copy does

At its first boot it installs HQ, which takes a few minutes, then removes
`first-boot.json` with the password in it. Start one copy before you share the
template: it worked once the desktop signs in at `https://hq.example.com`. If not, run
`sudo hq-host check` on the server, which says why and what goes on with it.
