# Caddy

HQ can manage the Caddy of a server: install its certificate, publish its sites
from a repository, and show what it serves. It works with a Caddy in a Docker
container named `caddy`, through a small program on the server, the receiver.

1. [Connect the server](#connecting-a-caddy-server).
2. To publish sites, [keep them in git](#sites-from-git), on GitHub or in a
   [Forgejo of your own](Forgejo.md).

## Connecting a Caddy server

1. Run its Caddy in a container named `caddy`, on the host's network, with two
   folders of the server mounted:

   | On the server | In the container | Holds |
   | --- | --- | --- |
   | `/opt/apps/caddy/conf` | `/etc/caddy` | the `Caddyfile` |
   | `/opt/apps/caddy/certs` | where the `Caddyfile` loads `fullchain.pem` and `privkey.pem` | the certificate, if HQ gives it one |

   A Caddy that runs already [moves into it](#a-caddy-that-runs-already).
   This starts a new one, here with HQ's own site:

   ```sh
   sudo install -d /opt/apps/caddy/conf /opt/apps/caddy/certs
   sudo tee /opt/apps/caddy/conf/Caddyfile >/dev/null <<'EOF'
   {
     admin unix//run/caddy-admin.sock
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
   sudo docker run --detach --name caddy --restart unless-stopped --network host \
     --volume /opt/apps/caddy/conf:/etc/caddy --volume /opt/apps/caddy/certs:/certs:ro \
     --volume caddy:/data caddy:2
   ```

   | Line | Why |
   | --- | --- |
   | `admin` | Only root can change what Caddy serves. Without it, any program on the server can |
   | `storage_clean_interval`, `pki` | Caddy's own certificates are renewed at once when it starts after weeks off ([a fault in Caddy](https://github.com/caddyserver/caddy/issues/8533)) |
   | `--volume caddy:/data` | Keeps Caddy's authority, which `tls internal` signs with |

2. Connect it. On HQ's own server, run this, and again if its address changes:

   ```sh
   sudo hq-host connect ssh role=caddy manages=yes
   ```

   For another, [install the receiver](#installing-the-receiver), then run this
   beside the key. `HOST` is its address, and `HOST_KEY` what
   `cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub` prints on it.

   ```sh
   sudo hq-host connect ssh connection_ref='SERVER' host='HOST' host_key='HOST_KEY' port='22' user='hq-controller' role='caddy' manages=yes < hq-controller && rm hq-controller
   ```

   `connection_ref` is the server's name in HQ and of its
   [folder in git](#sites-from-git). HQ's own goes by its hostname where none is
   given. A Caddy whose sites have certificates of their own, `tls internal`
   among them, is done.
3. Under Infrastructure, add a **Certificate target** of the type Caddy that
   names the connection, the server and the certificate.
4. Edit the certificate and add the target to **Install it on**. The server is
   given the certificate as that change is saved.

Until Caddy starts, HQ installs the pair and reloads nothing, and the
certificate's page names the server under "Not serving yet". Once it has
started, **Apply HQ's config** there checks it at once.

The certificate's key is root's alone. A Caddy that does not run as root reads
it once you give its group the folder: `sudo chgrp GROUP /opt/apps/caddy/certs`.
The next deploy gives the key that group. It does not where another account may
write to the folder, or where every account is in the group.

## A Caddy that runs already

It moves into the container HQ needs and keeps its authority, so every device
goes on trusting it. Its sites stop for the few seconds of step 4.

1. Copy what it keeps into the volume `caddy`. The authority's week-long signing
   certificate stays behind, so Caddy makes one that lasts the year the
   [`Caddyfile` above](#connecting-a-caddy-server) asks for.
   `DATA` is `/var/lib/caddy/.local/share` for Caddy's own package. For a
   container named `NAME` it is what the first command prints:

   ```sh
   sudo docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{or .Name .Source}}{{end}}{{end}}' NAME
   ```

   ```sh
   sudo docker run --rm --volume DATA:/from:ro --volume caddy:/to caddy:2 \
     sh -c 'cp -a /from/. /to && rm -f /to/caddy/pki/authorities/*/intermediate.*'
   ```

2. Copy its `Caddyfile`, and each file that one names, to `/opt/apps/caddy/conf`.
   In the copy, put the block with `admin` at the top, in place of any it has,
   and add HQ's site.
3. On the host's network, Caddy finds an app at `127.0.0.1` and its port, never
   by its container's name. For each site that says `reverse_proxy app:1411`, publish
   the port in that app's compose file, `ports: ["127.0.0.1:1411:1411"]`, run
   `sudo docker compose up -d` there, and write `127.0.0.1:1411` in the copy.
4. Stop the old one, `sudo systemctl disable --now caddy` or
   `sudo docker rm --force NAME`, and start the new one with the `docker run` above.
   Where a compose file started the old one, take it out of that file.

**Check:** a device opens each site as before, with no new warning.

## Installing the receiver

The receiver (`hq-edge`) runs as root, and takes only the operations on its list
([`controller/edge`](../controller/edge) says what it trusts). HQ's key can
start it and nothing else. On HQ's own server,
[one command](#connecting-a-caddy-server) does these steps. On any other, do
them in this order:

1. Copy the program on HQ's server:

   ```sh
   cp /usr/local/lib/severino-hq/deploy/bin/hq-edge hq-edge
   ```

2. Make a key for HQ alone, beside it:

   ```sh
   ssh-keygen -q -t ed25519 -N '' -C hq-controller -f hq-controller
   ```

   Copy `hq-edge` and `hq-controller.pub` to the Caddy's server. The key itself
   stays on HQ's.
3. On the Caddy's server, make the account HQ signs in as:

   ```sh
   sudo useradd --system --no-create-home --home-dir / --shell /bin/sh hq-controller
   ```

4. Install the program, then its sudo rule once `visudo` has read it:

   ```sh
   sudo install -o root -g root -m 0755 hq-edge /usr/local/sbin/severino-hq-edge-controller &&
   echo 'hq-controller ALL=(root) NOPASSWD: /usr/local/sbin/severino-hq-edge-controller' >hq-edge.sudoers &&
   sudo visudo -cf hq-edge.sudoers &&
   sudo install -o root -g root -m 0440 hq-edge.sudoers /etc/sudoers.d/severino-hq-edge-controller
   ```

5. Hold the key to the receiver, in a file only root writes. The inner quotes
   keep the whole request one argument:

   ```sh
   sudo install -d -o root -g root -m 0755 /etc/ssh/authorized_keys &&
   printf '%s %s\n' 'restrict,command="/usr/bin/sudo -n /usr/local/sbin/severino-hq-edge-controller \"$SSH_ORIGINAL_COMMAND\""' "$(cat hq-controller.pub)" |
     sudo tee /etc/ssh/authorized_keys/hq-controller >/dev/null
   ```

6. Make that file the account's only way in. `TrustedUserCAKeys none` keeps a
   certificate made for a person from opening it:

   ```sh
   printf '%s\n' 'Match User hq-controller' '  AuthorizedKeysFile /etc/ssh/authorized_keys/%u' '  TrustedUserCAKeys none' |
     sudo tee /etc/ssh/sshd_config.d/severino-hq-edge.conf >/dev/null &&
   sudo sshd -t && sudo systemctl reload ssh
   ```

**Updating it.** Each install of HQ updates the receiver its own command set up,
and no other: for those, do steps 1 and 4 again. A machine's page says when its
receiver is older than HQ needs, and HQ offers no change of that server's sites
until it is updated.

**Without HQ's files.** An Ansible role, for example, can take the same program
from this repository's `hq-edge-v<n>` releases
([`hq-edge.yml`](../.github/workflows/hq-edge.yml)), with its `SHA256SUMS` and
GitHub's attestation. `mise run edge:build` at the release's commit gives the
same bytes. The names and paths such a role relies on are in
[`deploy/contract.json`](../deploy/contract.json).

## Sites from git

A repository holds a folder for each server, `reverse-proxy/<machine>/`, by the
machine's name in HQ. Each change there is a commit, and HQ brings the server to
it. This is the only way HQ changes what a Caddy serves.

| File | Holds |
| --- | --- |
| `Caddyfile` | the text you review: the snippets, any site that needs more than one, and then the line `import sites.caddy` |
| `sites.caddy` | a line for each site HQ publishes, `import app photos.example.com 2342`: a snippet, a name and a port. A comment directly above a line is that site's note. Nothing else is accepted |
| `reverse-proxy/shared.caddy`, optional | text several servers share. A `Caddyfile` takes it in with `import shared.caddy`, above `import sites.caddy`. It needs receiver version 12 |

A site's line can use a snippet that takes `{args[0]}`, its name, and
`{args[1]}`, its port, and stands above `import sites.caddy`. HQ offers three by name:

| Snippet | Who can open it | Its certificate |
| --- | --- | --- |
| `app` | anyone who can reach it | the pair HQ installs |
| `private_ca` | anyone who can reach it | one from a private authority, which the server keeps |
| `sso` | only people who sign in | the pair HQ installs |

For a new name HQ picks `app` where a certificate it manages covers the name,
else `private_ca` where the server has it. **Require SSO**, ticked for a new site, picks
`sso`. Any other snippet is for the sites you gave it by hand. They keep it, and
no other site is offered it.

### Setting it up

1. Commit the server's two files to its folder. Its `Caddyfile` is the one it
   runs, less each site that is now a line of `sites.caddy`.
2. Let HQ change the repository:

   | On | Do |
   | --- | --- |
   | GitHub | Name it on a project with dependency updates on. Give it a ruleset that lets HQ's GitHub App, and each person who connected their account, merge a pull request the App opened. Require a check that runs `hq-edge sites:check reverse-proxy/<machine>`, on the branches `hq/sites/<id>` too, since GitHub counts a skipped check as passed |
   | Forgejo | [Connect it](Forgejo.md#3-connect-it-in-hq). HQ's account may merge into the branch and not push to it, as `setup.sh` makes it |

   Where HQ previews the repository's playbooks, have the ruleset require a pull
   request and refuse force pushes too ([Applying each head](Playbooks.md#applying-each-head)).
3. [Install the receiver](#installing-the-receiver) on the server, with `git`.
4. Give the server the key it checks commits by. It loads a commit only when one
   of these keys signed it. Use the git host's own key, never a person's:

   | Commits signed with | The key's file | It holds | Also install |
   | --- | --- | --- | --- |
   | OpenPGP, as GitHub signs | `/etc/severino-hq-edge.asc` | the armored public key | `gnupg` |
   | SSH, as Forgejo can | `/etc/severino-hq-edge.allowed_signers` | a line `* namespaces="git" ssh-ed25519 …` | `openssh-client` |

   ```sh
   curl -fsS https://github.com/web-flow.gpg | sudo tee /etc/severino-hq-edge.asc >/dev/null
   ```

   The key proves a commit was made on that host, not who made it. Who may
   change the default branch is for the repository's own protection to say.
5. Name the repository's https address and the server's folder in it. Without
   this file the server takes no sites and does the rest:

   ```sh
   echo '{"repository":"https://github.com/example/apps","folder":"reverse-proxy/example-edge"}' | sudo tee /etc/severino-hq-edge.json >/dev/null
   ```

   Forgejo's [`setup.sh`](Forgejo.md#1-start-it) writes this file and the key's
   on the server it runs on. The server follows no redirect, so a repository
   that moves is named here again. Where a private authority signed the
   repository's certificate, add it with `update-ca-certificates`. The server
   takes no commit over 64 MiB and no Caddy file over 1 MiB.
6. HQ has the server load its folder. Where the server's `Caddyfile` differs from
   git's, or a site it serves would change or go, the dashboard asks first: press
   **Review**, which shows what changes, then **Approve**.
7. Delete any file of `/opt/apps/caddy/conf` the new `Caddyfile` no longer
   imports.

### Publishing a site

HQ commits the site's line, merges it once the repository's check passes, and
has the server load it. It waits up to 60 seconds for the check. A pull request
HQ gives up on is closed.

- **Someone else's change stays.** Where git holds the site another way than HQ
  showed it, nothing is written, and the run says so.
- **A site that breaks is undone.** The server loads the files and asks every
  name through Caddy. Where one that answered stops, or the changed site never
  answers, it puts the old files back, and HQ takes the change out of git.
  Another new name that is silent is told and undoes nothing. So is a
  certificate from an authority the server does not trust.
- **Its DNS name follows.** Once the server serves the site, HQ writes its name
  where it writes names in that domain. The change says first when the name
  leads elsewhere now, and where to point one HQ does not write. A removal takes
  the line out first, then the name.
- **A rename is one change.** The new name takes the old one's line, DNS name
  and pins. One change of a name is made at a time.
- **HQ's own names stay.** HQ never gives up the names it and its sign-in are
  reached at.
- **Undo** puts the line back as it was, and the name where it led.

Where sign-in is OAuth2 Proxy with a Pocket ID client, HQ keeps that client's
callback URLs as the list of the sites that ask for it. This takes
`OAUTH2_PROXY_CLIENT_ID` as plain text in the proxy's Compose file in git, and
the first site's `https://<site>/oauth2/callback` already in the client. HQ
replaces the whole list, so an address added there by hand for another name goes.
The Connections page names the permission this takes.

### What waits for approval

What a merge adds loads by itself. What it takes from a server waits
(`edge.Loses`):

| The change | It |
| --- | --- |
| a new site, on a port no site has or one served by the same snippet | loads |
| a note | loads |
| a site that goes, or whose name, port or snippet changes | waits |
| a new site on a port that sites are served at by another snippet alone | waits |
| any change of the `Caddyfile`, or of the `shared.caddy` it imports | waits |

The files load together, so what loads waits with what waits. A change made in
HQ is approved there and does not wait again, unless something else would be lost
beside it. One approval covers everything that waits on the repository's
servers, and holds whatever else is committed. Any other loss asks again. A
receiver before version 11 waits for a changed `Caddyfile` alone. While
a setup from the same repository waits, its **Apply** is that approval
([Applying each head](Playbooks.md#applying-each-head)).

When you review, look for what the server does not check:

- **A name it adds.** A new name that does not answer puts nothing back.
- **What a snippet lets a line reach.** A line can name any port, never a socket,
  so keep Caddy's `admin` on a Unix socket. A snippet that forwards to a Unix
  address or rewrites `Host`, or an `admin` that listens on every interface,
  opens it to a site.
- **What a snippet admits.** The server asks each name from its own loopback, so a
  snippet that refuses that address fails every site HQ publishes.
- **The `Via` header.** The server knows an answer came through Caddy by it, so a
  snippet that removes it fails them too.

### When a server is behind

HQ compares each server's files with its folder as a push, a load or a playbook
run ends, and with each sweep. It has a server that is behind load its folder
again. Where a load failed it waits longer each time, up to a day.

While a server stays behind, one finding on its machine says why:

| It says | Do |
| --- | --- |
| Caddy files need approval | review them |
| Config not readable | fix the line it names |
| Config rejected | change the files in git, or put back what it names as missing |
| Not loaded | read what stopped the load. HQ tries again |
| Caddy is not running | start its container |
| Receiver out of date | [update the receiver](#installing-the-receiver) |

A server that does not answer raises its connection's finding alone, and HQ asks
it again once it does.

## Forms from git

A repository on GitHub that HQ may change can offer a form: a workflow of its
own, in `.github/workflows/`, whose file's name ends `.hq.yml`. The form's title
is the workflow's `name`, and its fields are its `workflow_dispatch` inputs, each
a `string`, `choice`, `boolean` or `number`. You start one from **Services**.
The one named `remove-app.hq.yml` is offered on each app's own page instead, its
input `name` holding the app's folder.

```yaml
name: New app
on:
  workflow_dispatch:
    inputs:
      name:
        description: The app's folder.
        required: true
permissions:
  contents: write
jobs:
  write:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7 # pin it to a commit
      - run: ./new-app.sh "$NAME"
        env:
          NAME: ${{ inputs.name }}
      - run: |
          git config user.name "github-actions[bot]"
          git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
          git add --all
          git commit --message "Add $NAME"
          git push
        env:
          NAME: ${{ inputs.name }}
```

HQ starts it on a new branch at the head of the default branch. The workflow
checks what it is given, writes the files and pushes one commit. Once the run
passes, HQ opens a pull request of that commit, merges it when its checks pass,
and offers the **Apply** of the head that made. A run that fails says why on the
form's page, and its branch is deleted. HQ refuses a branch with more than the
one commit, and a commit that changes a file under `.github/` or more than 300
files. An agent may ask for a form, and each waits for a person. HQ's GitHub App
needs Actions write.
