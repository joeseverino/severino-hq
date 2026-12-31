# Caddy

## Connecting a Caddy server

1. Give its Caddy a Docker container named `caddy`, with two folders of the
   server mounted: `/opt/apps/caddy/conf` at `/etc/caddy`, and
   `/opt/apps/caddy/certs` where its `Caddyfile` loads `fullchain.pem` and
   `privkey.pem`, if HQ gives it a certificate. It need not have started yet.
   A Caddy that runs already [moves into it](#a-caddy-that-runs-already).
   A server that has none starts one so, here with HQ's own site. Caddy's
   authority, which `tls internal` signs with, is kept in the volume `caddy`.
   With the `admin` line, only root can change what Caddy serves. Without it,
   any program on the server can. The lines under it have Caddy's own certificates
   renewed at once when it starts after weeks off
   ([a fault in Caddy](https://github.com/caddyserver/caddy/issues/8533)):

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

   With either, `connection_ref` is the server's name in HQ and its
   [folder in git](#sites-from-git). HQ's own goes by its hostname where none is
   given. A Caddy whose sites have certificates of their own,
   `tls internal` among them, is done.
3. Under Infrastructure, add a **Certificate target** of the type Caddy that
   names the connection, the server and the certificate.
4. Edit the certificate and add the target to **Install it on**. A server is
   given a certificate only once it is there, and is given it as that change is
   saved.

Until Caddy starts, a deploy installs the pair and reloads nothing, and the
certificate's page names the server under "Not serving yet". Once it has
started, **Apply HQ's config** on that page checks it at once.

## A Caddy that runs already

It moves into the container HQ needs and keeps its authority, so every device
goes on trusting it. Its sites stop for the few seconds of step 4.

1. Copy what it keeps into the volume `caddy`, its authority among it. The
   authority's week-long signing certificate stays behind, so Caddy makes one that
   lasts the year the block above asks for. `DATA` is
   `/var/lib/caddy/.local/share` for Caddy's own package. For a container named
   `NAME` it is what the first command prints:

   ```sh
   sudo docker inspect --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{or .Name .Source}}{{end}}{{end}}' NAME
   ```

   ```sh
   sudo docker run --rm --volume DATA:/from:ro --volume caddy:/to caddy:2 \
     sh -c 'cp -a /from/. /to && rm -f /to/caddy/pki/authorities/*/intermediate.*'
   ```

2. Copy its `Caddyfile`, and each file that one names, to `/opt/apps/caddy/conf`,
   which the container sees as `/etc/caddy`. Open the copy: put the block
   above with `admin` at its top, in place of any it has, and add HQ's site.
3. On the server's own network, Caddy finds an app at `127.0.0.1` and its port, never
   by its container's name. For each site that says `reverse_proxy app:1411`, publish
   the port in that app's compose file, `ports: ["127.0.0.1:1411:1411"]`, run
   `sudo docker compose up -d` there, and write `127.0.0.1:1411` in the copy.
4. Stop the old one, `sudo systemctl disable --now caddy` or
   `sudo docker rm --force NAME`, and start the new one with the `docker run` above.
   Where a compose file started the old one, take it out of that file.

**Check:** a device opens each site as before, with no new warning.

## Installing the receiver

The receiver ships in the signed image, so HQ's server holds the one this HQ
was built with, root-owned: `/usr/local/lib/severino-hq/deploy/bin/hq-edge`.

For a server set up without HQ's tree, such as by an Ansible role, the same
program is a release of this repository, as `hq-edge-linux-amd64`. It is tagged
`hq-edge-v<n>` by the version the receiver prints, and appears when that version
moves on main
([`hq-edge.yml`](../.github/workflows/hq-edge.yml)). A change of the receiver's
code moves it (`lint:edge-version`). The release adds `hq-edge-darwin-arm64`,
which checks a folder on a Mac (`sites:check`), and `SHA256SUMS`. GitHub attests
that the workflow built each file from main, and the builds are reproducible:
`mise run edge:build` at the release's commit gives the same bytes. The values
of HQ's that such a role relies on (its account and port, the receiver's
folders, the events senders' key files) are in
[`deploy/contract.json`](../deploy/contract.json), whose keys are its contract:
renaming or removing one breaks what reads it.

On HQ's own server, [one command](#connecting-a-caddy-server) does these steps.
Another needs them in this order, whether a person or an Ansible role does them:

1. The program, copied on HQ's server:

   ```sh
   cp /usr/local/lib/severino-hq/deploy/bin/hq-edge hq-edge
   ```

2. A key for HQ alone, made beside it:

   ```sh
   ssh-keygen -q -t ed25519 -N '' -C hq-controller -f hq-controller
   ```

   Copy `hq-edge` and `hq-controller.pub` to the Caddy's server. The key itself
   stays on HQ's.
3. On the Caddy's server, the account HQ signs in as:

   ```sh
   sudo useradd --system --no-create-home --home-dir / --shell /bin/sh hq-controller
   ```

4. The program installed, then the sudo rule, once `visudo` has read it:

   ```sh
   sudo install -o root -g root -m 0755 hq-edge /usr/local/sbin/severino-hq-edge-controller &&
   echo 'hq-controller ALL=(root) NOPASSWD: /usr/local/sbin/severino-hq-edge-controller' >hq-edge.sudoers &&
   sudo visudo -cf hq-edge.sudoers &&
   sudo install -o root -g root -m 0440 hq-edge.sudoers /etc/sudoers.d/severino-hq-edge-controller
   ```

5. The key, held to the receiver, in a file only root writes, so the account
   cannot loosen it. The inner quotes keep the whole request one argument:

   ```sh
   sudo install -d -o root -g root -m 0755 /etc/ssh/authorized_keys &&
   printf '%s %s\n' 'restrict,command="/usr/bin/sudo -n /usr/local/sbin/severino-hq-edge-controller \"$SSH_ORIGINAL_COMMAND\""' "$(cat hq-controller.pub)" |
     sudo tee /etc/ssh/authorized_keys/hq-controller >/dev/null
   ```

6. That file as the account's only way in. `TrustedUserCAKeys none` keeps a
   certificate made for a person from opening it:

   ```sh
   printf '%s\n' 'Match User hq-controller' '  AuthorizedKeysFile /etc/ssh/authorized_keys/%u' '  TrustedUserCAKeys none' |
     sudo tee /etc/ssh/sshd_config.d/severino-hq-edge.conf >/dev/null &&
   sudo sshd -t && sudo systemctl reload ssh
   ```

HQ reads the receiver's version with the server's sites, and says on the
machine's page when it is older than HQ needs, which is version 9 where the
sites are in Forgejo. Until it is updated HQ offers no change of the server's
sites. Each install of HQ updates the one its command set up, and no other: for
those, do steps 1 and 4 again.

What the server trusts is its administrator and this repository's main, whose
signed image the files came in. The controller's key reaches only the
receiver's operations, so it cannot replace the receiver.

## Sites from git

A server can take its Caddy files from a repository. The repository keeps a
folder for each server, `reverse-proxy/<machine>/`, by the machine's name in HQ,
with two files:

- `Caddyfile`, the reviewed text: the snippets, any site that needs more than
  one, and the line `import sites.caddy`. A site's line can import a snippet
  that takes `{args[0]}`, its name, and `{args[1]}`, its port, and stands above
  that line: Caddy knows a snippet only below where it is defined.
- `sites.caddy`, a line for each site, `import app photos.example.com 2342`:
  a snippet, a hostname or a lone name of the home's own (`homelab`), and a
  port. A comment directly above a
  line is that site's note, and moves and goes with it. Nothing else is
  accepted (`edge.ReadSites`), and the repository's lint asks the same of a
  folder before it merges: `hq-edge sites:check reverse-proxy/<machine>`.

Servers whose `Caddyfile`s hold the same text can keep it once, in
`reverse-proxy/shared.caddy`, beside their folders. It is optional. A
`Caddyfile` takes it in with a line of its own, above `import sites.caddy`:

```caddyfile
import shared.caddy
import sites.caddy
```

HQ puts it beside that `Caddyfile` on the server, and treats a change of it as a
change of the `Caddyfile`: each server that imports it waits for approval. It
takes receiver version 12 or later.

HQ knows three snippets by name, those any site may use:

| Snippet | Who can open it | Its certificate |
| --- | --- | --- |
| `app` | anyone who can reach it | the pair HQ installs |
| `private_ca` | anyone who can reach it | one from a private authority, which the server keeps |
| `sso` | only people who sign in | the pair HQ installs |

For a new name HQ picks `app` where a certificate it manages covers the name,
else `private_ca` where the server has it. Any other snippet is made for the sites
whose lines have it, by hand first: it takes the same two arguments, its site
keeps it through every change, and no other site is offered it.

The form asks this as one box, Require SSO, ticked for a new site. Where the
sign-in is OAuth2 Proxy with a Pocket ID client, and its Compose file in git holds
`OAUTH2_PROXY_CLIENT_ID` as plain text, HQ keeps the client's callback URLs as
the list of the sites that ask for it, once the client holds the first site's
`https://<site>/oauth2/callback`. It replaces the whole list, so an address
added there by hand for any other name goes. The first site that needs it has the
Connections page name the permission HQ's manager client takes for this.

It is the only way HQ writes a server's Caddy. A server's first load, in order:

1. Commit the server's two files to its folder. Its `Caddyfile` is the one it
   runs, less each site that is a line of `sites.caddy` now.
2. Let HQ change the repository. On GitHub, name it on a project with
   dependency updates on, which puts it in HQ's update plan, and let the GitHub
   App merge there (below). On Forgejo, [connect it](Forgejo.md#3-connect-it-in-hq).
3. Install the receiver on the server (above) with `git`, and give it what it
   checks a commit by, in files only root may write. It loads a commit only
   when one of these keys signed it. Use the git host's own key, never a
   person's. It proves a commit was made on that host, not who made it: the host
   also signs edits made on its pages and through its API. HQ's commit is by its
   GitHub App, whoever merged it. Who may change the
   default branch is for the repository's own protection to say.

   | Commits signed with | The key's file | It holds | Also installed |
   | --- | --- | --- | --- |
   | OpenPGP, as GitHub signs | `/etc/severino-hq-edge.asc` | the armored public key, GitHub's being <https://github.com/web-flow.gpg> | `gnupg` |
   | SSH, as Forgejo can | `/etc/severino-hq-edge.allowed_signers` | a line `* namespaces="git" ssh-ed25519 …` | `openssh-client` |

   ```sh
   curl -fsS https://github.com/web-flow.gpg | sudo tee /etc/severino-hq-edge.asc >/dev/null
   ```

   Forgejo's [`setup.sh`](Forgejo.md#1-start-it) writes its key's file and the one
   below on the server it runs on. Elsewhere, name the repository's https address
   and the server's folder in it:

   ```sh
   echo '{"repository":"https://github.com/example/apps","folder":"reverse-proxy/example-edge"}' | sudo tee /etc/severino-hq-edge.json >/dev/null
   ```

   The server fetches from that address alone and follows no redirect: GitHub
   itself still answers git at the old address of a repository renamed there,
   and one that moves anywhere else is named again. It takes no commit that
   packs to over 64 MiB, and no Caddy file over 1 MiB. A repository whose
   certificate a private authority signed needs that authority among those the
   server trusts
   (`update-ca-certificates`).

4. HQ has the server load its folder by itself. Where the server's `Caddyfile`
   differs from git's, or a site it serves would change or go, it waits, and the dashboard asks for it. Where the
   commit changes the machines' setup too, that setup's **Apply** approves it.
   Otherwise press
   **Review**, which shows what changes in each file, or each whole where no
   commit ever held what the server has, then **Approve**. The server
   loads the files and asks each site.
5. Delete any file of `/opt/apps/caddy/conf` the new `Caddyfile` no
   longer imports.

From then on, HQ brings the server to each change of its folder by itself.

Without that file the server refuses `sites:apply` and answers everything else.

A change names the site as HQ showed it and as it is to be, note included.
HQ commits that line, merges it once the repository's check passes, and has the
server read the default branch for itself. Where git holds the site another way
by then, nothing is written and the run says so. One change of a name is made
at a time, and what a change leaves out (a snippet, a note) stays as git has it.
A change of a site's name is one change too: the new name takes the old one's
line and is given its DNS name, the old DNS record goes once the server serves
the new name, and pins of it follow. The names HQ and its sign-in are reached at
are never given up, by a removal or another name.

The server installs the files in `/opt/apps/caddy/conf`,
reloads Caddy and asks every name through it,
those of the `Caddyfile` as well. A name that stops answering, or the site the
change is of where it never does, puts the old files back, and HQ then takes the
change out of git by a merge that names the site that did not answer. Another
new line that is silent is told and undoes nothing. Caddy's own error may quote
a secret the server rendered, so the receiver tells only which command failed
and the line it names. A certificate from an authority the server does
not trust is told as such and puts nothing back.

A name follows its line. Once the server serves a site, HQ writes its DNS name
where it writes names in that domain, whichever way the line came to git. A
name that leads to another address now is said in the change before it is
approved, as is one HQ does not write, with where to point it. A removal takes
the line out first, and the name once the server serves the site no more. A
name HQ keeps a DNS record of that leads to a server with no site for it is
removed the same way, with no line to take, and so is the name of a line any
other commit took out, once the server has loaded that. Undo
puts the line back as it was, and gives a name the publish moved its former
address. Remove, and the Undo of a site that was new, ask first.

Each server says which files it holds, by their git blobs, and HQ compares them
with its folder in git, whoever changed either: a push, a hand edit, a rebuild.
HQ asks the server as a push, a load or a playbook run ends, and with each
sweep. It has one that is behind load its folder: at once when it never
did, the folder moved or a playbook changed the machine, and after a growing wait, up to a day,
where the last try failed. A change that is in git and that its server has yet
to apply is asked again whole, so its DNS name follows it. While one stays
behind, HQ raises one finding on its machine with the reason: its
files wait for approval, it refused the folder, the
last load failed before it ruled on it, or a line of `sites.caddy` is no site.
The same finding says that Caddy is not running, or that the receiver is older
than HQ needs. A server that does not answer raises its connection's finding
alone, and what it missed is asked again once it answers. A publish asked while
a playbook changes the machine starts as that run ends; a preview or a read
holds it up for nothing ([turns](Playbooks.md#its-turn)).

On GitHub such a merge needs a repository HQ's update plan names, and a ruleset
that lets the GitHub App, and each person who connected their account, merge a pull
request the App opened. Require a check that
judges the files (`hq-edge sites:check`) and runs on HQ's own site branches
(`hq/sites/<id>`) too, since GitHub counts a skipped check as passed. On Forgejo it
needs a branch HQ's account may merge into and not push to, as `setup.sh` makes. Where HQ
previews the repository's heads, have the ruleset require a pull request and refuse force
pushes too, since a pushed head waits for a person's **Preview**
([Applying each head](Playbooks.md#applying-each-head)). HQ
waits up to 60 seconds for a check. One that fails ends the publish by that
check's name, and a pull request HQ gives up on, for any reason, is closed.

What a merge adds loads by itself, and what it takes from a server waits for
approval (`edge.Loses`):

| The change | It |
| --- | --- |
| a new site, on a port no site has or one served by the same snippet | loads |
| a note | loads |
| a site that goes, or whose name, port or snippet changes | waits |
| a new site on a port that sites are served at by another snippet alone | waits |
| any change of the `Caddyfile`, or of the `shared.caddy` it imports | waits |

The files load together, so what loads waits with what waits. A change made
in HQ is approved there and does not wait again, unless something else would be
lost beside it. The server compares lines and ranks no snippet, so turning
sign-in on by hand waits too. A receiver before version 11 waits for a changed
`Caddyfile` alone.

A run that waits has not failed. One approval serves everything that waits on
the servers of that repository. It names each `Caddyfile`'s content, the `shared.caddy` it imports and the
lines lost (`edge.Approval`), so it holds whatever else is committed, and any
other loss asks again. One that names other files than those that wait is
refused for every server. While a setup from the same repository waits to be
applied, its **Apply** is that approval
([Applying each head](Playbooks.md#applying-each-head)), and its **Diff** shows
the files. Otherwise **Review** shows how the files of each server differ from
the ones it holds. Once a playbook that changes the machine ends, HQ asks
again with no approval, so a release that installs the same files ends the
wait. The reviewer looks for what the server does not check:

- **A name it adds.** A name that is new, or that did not answer before, is
  asked and told but puts nothing back.
- **What a snippet lets a line reach.** A line may name any port, never a
  socket. Caddy's admin endpoint belongs on a Unix socket, in a folder only
  Caddy's own user enters; on a loopback address it refuses a site forwarded
  to it, whose name is not that address. A snippet that forwards to a Unix
  address, one that rewrites `Host`, or an `admin` option that listens on every
  interface takes that away.
- **What a snippet admits.** The server asks its names from its own
  loopback, so a snippet that turns that address away fails every site HQ publishes.
- **The `Via` header.** An answer counts when it carries the one Caddy adds to
  what it forwards, so a snippet that removes it fails every site HQ publishes.
  A name that forwards to nothing answers with any status under 500.

## Forms from git

A repository HQ may change can offer a form: a workflow of its own, in
`.github/workflows/`, whose file's name ends `.hq.yml`. HQ holds no list of what
an app needs. The form's title is the workflow's `name`, and its fields are its
`workflow_dispatch` inputs, each with its description, default and choices. HQ
draws the types `string`, `choice`, `boolean` and `number`, and says which input
keeps it from drawing a form with any other. A form is started from
**Services**. The one named `remove-app.hq.yml` is offered on each app's own
page instead, its input `name` holding the app's folder. GitHub alone: HQ reads
no form from Forgejo.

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

HQ starts it on a new branch at the head of the default branch, so the workflow
checks what it is given, writes the files, and pushes one commit to the branch
it runs on. A run that fails says why on the form's page, and its branch is
deleted. Once a run passes, HQ opens a pull request of that commit, merges it
when its checks pass, and offers the **Apply** of the head that made. It refuses
a branch with more than the one commit, and a commit that changes a file under
`.github/` or more than 300 files. An agent may ask for a form, and each waits
for a person. The GitHub App needs Actions write there.
