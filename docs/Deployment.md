# Deployment

HQ runs on one Linux host, reached over your tailnet or a private network you
name. systemd runs all of it: the web container under
`severino-hq-web.service`, and the controller and the scheduled work beside it.
A merge to `main` reaches that host through one workflow run and one approval.
Nothing is built on the host or read there from a checkout.

| To | Read |
| :--- | :--- |
| approve, redeploy or roll back a release | [Releasing a deploy](#releasing-a-deploy) |
| read a failed run | [When a run fails](#when-a-run-fails) |
| set the pipeline's credentials | [HQ's GitHub App](#hqs-github-app) |
| change what the host holds | [The host](#the-host) |
| find what is wrong with a running HQ | [Verifying](#verifying) |
| set up a new host | [Install](Install.md) |
| release from a repository of your own | [Blueprint Setup](Blueprint-Setup.md) |

## The pipeline

| Workflow | Started by | Does |
| :--- | :--- | :--- |
| **CI** (`ci.yml`) | a pull request into `main`, `feature/` or `fix/`, a draft included | runs [every gate](Development.md#what-a-pull-request-runs), builds the images, installs them, signs them as the pull request's, then passes **Ready** when every job did |
| **Deploy** (`deploy.yml`) | a merge to `main`, or a person | signs the merge's images, rehearses the release, waits for approval, deploys it, then deploys the inbound-events Worker |
| **Sign** (`compose.yml`) | CI and Deploy, as a job of each | signs the release's three images. On `main` it also attests each one's SBOM, and tags the two a host may deploy with the commit |
| **Scan and caches** (`main.yml`) | a merge to `main` | scans the code a pull request's scan is compared with, and saves the caches its jobs restore |
| **Demo** (`demo.yml`) | a merge to `main`, and once a week | publishes the example homelab to GitHub Pages |
| **HQ Edge** (`hq-edge.yml`) | a merge to `main` that changes controller code | releases [the receiver](Caddy.md#installing-the-receiver) when its version moved |
| **Publish** (`publish.yml`) | a person | [offers a version to other people](#publishing-a-version) |

Only a merge to `main` makes a release. A merge in the extensions' repository
starts nothing here: it reaches production when a pull request here pins its
commit ([Composition](Plugins.md#composition)).

No pull request's run can deploy: the host takes only images signed on `main`,
in a run a person approved
([What a host installs](Security.md#what-a-host-installs)). The self-hosted
runner dials out to GitHub, and nothing inbound is opened.

### The images

`hq-host` deploys either of two images, each named by the repository's owner and
name in lower case ([`deploy/outcomes.json`](../deploy/outcomes.json)):

| Image | Holds |
| :--- | :--- |
| `ghcr.io/OWNER/REPO` | HQ with no extensions |
| `ghcr.io/OWNER/REPO/composition` | the same image with the extensions its tree pins |

Both pin a third by digest, `ghcr.io/OWNER/REPO/runner`, which the automation
worker and the host's setup run in. A deploy checks that image's signature too,
and refuses a release whose pin fails it.

Each image signed on `main` carries a signed CycloneDX SBOM of its Debian
packages, Python distributions and Go modules. To read one:

```sh
cosign verify-attestation --type cyclonedx \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/OWNER/REPO/.github/workflows/compose.yml@refs/heads/main \
  --certificate-github-workflow-repository OWNER/REPO --certificate-github-workflow-ref refs/heads/main \
  ghcr.io/OWNER/REPO@sha256:... | jq -r .payload | base64 -d | jq .predicate
```

### Checked once

A change is built and tested on its pull request, and the merge releases those
same images. Deploy's Sign job (`tools/pipeline/proven-on-pr.sh`) takes them only
when all three hold:

- **Ready** passed in the pull request's last CI run;
- the merge commit that run built has the same tree as the commit on `main`;
- `compose.yml` signed the host image, the worker image and the composition in
  that run.

Otherwise the job fails, and nothing of that commit is signed or deployed.
Re-run the job once. If it says the same, the change reaches production with the
next pull request merged current with `main`. The ruleset's **Require branches to
be up to date before merging** keeps a merge's tree the one its pull request
tested.

A pull request's signature names the pull request, so `hq-host deploy` refuses
it. On `main`, Sign signs the same bytes as `main`'s. A `pr-` tag says only that a pull request built the image, whether or
not it passed.

A fork's pull request reads no secret, so its images are not built. Push its
branch to this repository and merge a pull request from there.

The image names the pull request's head commit as its revision
(`SEVERINO_HQ_REVISION`), which is not the commit on `main`. Deploy records the
commit on `main` with the image's digest, and HQ tells which release it runs by
the digest.

### The Worker

Deploy's Events Worker job deploys the
[inbound-events Worker](Provider-Events.md) once the release is live, so the
Worker never serves a route HQ lacks, and a rollback takes the Worker back too.
It refuses any commit but the one production runs. To deploy the Worker alone,
re-run that job in the run that put the release live, which GitHub offers for 30
days.

### Publishing a version

Run **Publish** by hand to offer the public image production runs to other
people. Type the version as `YYYY.M.N`. It must be past the last version, and
production must run something newer than that version. Publish then:

1. checks the image's signature and commit as a host does;
2. installs it on a new Debian and a new Ubuntu by [Install](Install.md)'s own
   blocks, and on a new Ubuntu by those of
   [Install without Tailscale](Install-Without-Tailscale.md);
3. tags the image with the version, and moves `latest` to it;
4. makes the GitHub release, with Install's blocks naming the image's digest.

Each step can be repeated, so run it again when it fails. To withdraw a release,
delete it, leave its tag, and use a new version next time: GitHub takes no
release at
[a tag an immutable one had](https://docs.github.com/en/code-security/supply-chain-security/understanding-your-software-supply-chain/immutable-releases).

## Releasing a deploy

Deploy rehearses the release on a copy of production's data, then waits at the
`production` environment, whose required reviewer is you. The run's page links
what the release changes, and says what [the rehearsal](#a-rehearsal-before-approval)
found. Approve or reject it there, in GitHub or GitHub Mobile
([Reviewing deployments](https://docs.github.com/en/actions/managing-workflow-runs/reviewing-deployments)).
HQ shows the waiting run and links to it, and never answers GitHub for you.

- **A rehearsal that failed still asks**, since the installed `hq-host` may not
  know how to start a release that changes how it is started. Approving it is
  safe: the deploy rehearses it again with the release's own code
  ([step 6](#a-deploy)).
- **A newer release replaces one that waits.** The newer tree holds the older
  change, so nothing is lost.
- **Each attempt is approved on its own.** After a failed deploy, choose
  **Re-run all jobs**, or run Deploy again, and approve it. **Re-run failed
  jobs** skips the approval, so the host refuses it.

### Redeploying and rolling back

Run **Deploy** with the commit to put back, and approve it. A rollback to a
commit from before an extension was added would drop that extension, so it is
refused. Revert the change instead.

Without GitHub, a person at a terminal on the host deploys an image
[by hand](#a-deploy).

A rollback by hand keeps the schema the newer release left, since nothing
unapplies a migration. The older release must be able to run on it, or the
rollback starts from a [backup](Backup.md). It can while each migration keeps
these rules:

- It adds a table, or a column that is nullable or has a `db_default`
  (`lint:files` holds this).
- A column leaves in two releases. The first stops declaring it and leaves it
  nullable or with a `db_default`. The next drops it.
- A stored value of a closed shape gains no field, since the older release
  refuses it. A new fact gets a column of its own.

### Where a change stands

GitHub's own records say it:

| Record | Says |
| :--- | :--- |
| **Ready**, on the pull request | whether every job passed. Its summary names each one that did not. It is the one check the `main` ruleset requires |
| the deployment to `production`, on the commit | queued while it waits for approval, in progress once approved, then its outcome |
| **Severino HQ · Production**, on the extensions' commit `main` pins | whether production runs that commit. HQ's controller posts it when the [GitHub App connection](Connections.md#github-app) manages `github.delivery` |

### Deployment outcomes

[`deploy/outcomes.json`](../deploy/outcomes.json) declares each way a deploy can
end:

| Outcome | When | Production runs |
| :--- | :--- | :--- |
| *success* | the release went live | the release |
| *failure* | the release never went live, or its job failed before the deploy began | the previous image |
| *error* | it never went live, and putting the previous image back failed too | unknown until someone looks at the host |
| *inactive* | it was not approved, or was superseded or cancelled while it waited | the previous image |
| *error*, interrupted | the deploy began, then was cancelled or timed out, or its runner was lost | unknown until `hq-host verify` reads the host |

## When a run fails

`gh run view RUN_ID` prints each failed job's annotations, which GitHub also
shows on its check. In CI there is one for each gate that failed, with its
failed tests or last lines and the command that reruns it. A step shows ten, and
the last one names the rest. `mise run audit:ci-timings RUN_ID` prints where a
run's time went.

Every log is public, so the detail is kept apart:

| Where | Holds |
| :--- | :--- |
| the run's log and summary | the failed step and its error, the host's failing tests and counts. Nothing there names an extension. A job on the self-hosted runner prints the machine's name |
| `failure-logs-<check run id>`, from Check extensions and Production image | what the log withheld, such as the composed suite's output or a container's log, sealed to the operator and the controller |
| `failure-logs-fuzz` | each input the fuzzer failed on, public, at its path under `controller/` |
| `/var/log/severino-hq/` on the host | what a deploy ran, readable by root alone |

`mise run failure-logs RUN_ID` opens a run's sealed logs with the
[age](https://age-encryption.org) identity in `SEVERINO_FAILURE_LOG_IDENTITY`,
and fetches the fuzzer's inputs with them. A repository that names no extensions
has nothing to withhold, so its job's own log shows everything.

Two identities open a sealed log:

| Identity | Public half | To make or rotate it |
| :--- | :--- | :--- |
| the operator's | [`tools/pipeline/failure-log-recipients.txt`](../tools/pipeline/failure-log-recipients.txt) | run `age-keygen -pq`, store the identity and replace the recipient. A run sealed before then still needs the old identity |
| the controller's, which lets HQ show the last lines as the failing job's cause | the repository variable `FAILURE_LOG_CONTROLLER_RECIPIENT` | run the command below |

The controller's identity is the `failure_log_identity` field of the
[GitHub App connection](Connections.md#github-app). This makes the pair, puts the
identity in the connection's 1Password item and sets the variable:

```sh
key=$(age-keygen -pq 2>/dev/null | grep '^AGE-SECRET-KEY') && op item edit '<GitHub App connection item>' --vault '<its vault>' "failure_log_identity[concealed]=$key" >/dev/null && printf '%s\n' "$key" | age-keygen -y | gh variable set FAILURE_LOG_CONTROLLER_RECIPIENT && unset key
```

Make both pairs with `-pq`, since age refuses to seal to a mix of the two kinds
of key. A run that cannot seal to the controller's seals for the operator alone,
and warns.

## HQ's GitHub App

HQ uses one GitHub App, registered with the permissions in
[`deploy/github-apps.json`](../deploy/github-apps.json). Its webhook is the
inbound-events Worker's ([Provider Events](Provider-Events.md)). Install it on
the host repository, each extension's, and each repository a
[grant](#tokens-on-the-host) names. Each use mints an hour-long token for only
what it does:

| Who | Holds the key as | Asks for |
| :--- | :--- | :--- |
| the controller | an SSH Key item in the vault | what each read or report needs, and Contents and Pull requests write on one repository to merge a pull request you approved |
| Deploy, Publish, HQ Edge and Renovate | `HQ_APP_KEY` and `HQ_APP_CLIENT_ID` on the `hq-app` environment, `main` only | Deployments write to say where a release stands, Contents write to make one, Workflows write to tag one for Publish, and what an update's pull request takes |
| Deploy's Approve | the same two on `production`, `main` only | Deployments write |

The key is never a repository secret, since any branch's workflow can read one.
A pull request holds no key of the app: it reads the extensions with a deploy key
that can only read their repository.

`mise run wire-github-app` reads the key from 1Password and sets those secrets.
It makes the `hq-app` environment, and refuses one that is not limited to `main`.
With `--extensions OWNER/REPO` it also puts a new read-only deploy key on that
repository, removes the one it put there before, and sets
`EXTENSIONS_DEPLOY_KEY` and `EXTENSIONS_REPOSITORY`.

For the controller, keep the key as an SSH Key item beside the
[connection item](Connections.md#github-app), whose `signing_key` names it. Leave
`manages` off until HQ shows each extension's pinned and running commit as GitHub
has them. Then set it and adopt the `github.delivery` record.

To rotate the key:

1. Generate a second key on the app.
2. Replace the SSH Key item's key, and run `mise run wire-github-app` again.
3. Wait for the connection's page to show the new fingerprint.
4. Delete the old key on GitHub.

### Tokens on the host

A program on the host that needs to reach GitHub, such as a timer that clones a
private repository, gets a token of HQ's app through a grant. Add each to
`grants` in `/etc/severino-hq/host.json`: the repositories, all under one owner,
the permissions, and the file the token goes to.

```json
"grants": [{"name": "example-pull", "repositories": ["example/notes"], "permissions": {"contents": "read", "metadata": "read"}, "path": "/run/example-pull/github_token"}]
```

The automation worker's playbooks come from the repository the `automation` entry
names, an Ansible project at its root. A private one also names the grant that
fetches it, which must read that repository's contents and may do nothing but
read:

```json
"grants": [{"name": "automation-projects", "repositories": ["example/playbooks"], "permissions": {"contents": "read", "metadata": "read"}, "path": "/run/severino-hq-automation/github_token"}],
"automation": {"repository": "example/playbooks", "grant": "automation-projects"}
```

Install the file with `hq-host install --config FILE`, which also starts the
worker. The next controller pass mints each new grant's token. Install the app on
each repository a grant names. Until then, the app's connection reports
`github.grant:<name>`, "the GitHub App is not installed on
<owner>/<repository>".

What a program reading the file can rely on:

- The file holds the token alone, with no newline. It is root's, mode 0400, in a
  directory only root enters.
- It is replaced whole, so a reader sees the old token or the new one.
- A token lives an hour, and a pass replaces it once it is half an hour old. A
  pass runs at least every 15 minutes, so the token always has about 15 minutes
  left. A program that runs longer reads the file again.

What holds a grant to what it names (`controller/host/grant.go`):

- Only root's `host.json` declares a host's grant, so HQ's web cannot add or
  widen one.
- `path` is a file in a directory of its own under `/run`, which is never on
  disk, and outside HQ's own directories. No two grants share a name or a path.
- The controller's container is told which grants are due, never where a token
  goes. Root writes the file, and only from a hand-off that covers exactly the
  declared repositories and expires within the hour.
- GitHub refuses a token with more than the app is registered for. The token is
  in no record, log line or error.

HQ's dependency update run has a grant of its own, which needs no entry.

## The host

These are the paths an operator meets.
[`deploy/tmpfiles/severino-hq.conf`](../deploy/tmpfiles/severino-hq.conf) makes
the others, and says beside each who may enter it and why.

| Path | Holds | Written by |
| :--- | :--- | :--- |
| `/etc/severino-hq/host.json` | the host's own values ([`deploy/host.example.json`](../deploy/host.example.json)) | you, through `hq-host install --config` |
| `/etc/severino-hq/secrets/` | the connections this machine keeps, encrypted, where `host.json` names no `connect` ([Secrets](Secrets.md#kept-on-this-machine)) | `hq-host connect` |
| `/etc/severino-hq/backup.env` | who the backups are encrypted to, and how long they are kept | `hq-host backup --key` |
| `/etc/credstore.encrypted/` | the Connect token, as an encrypted systemd credential ([Secrets](Secrets.md)) | you |
| `/etc/systemd/system/` | HQ's units and drop-ins | the host's setup |
| `/etc/sudoers.d/severino-hq-deploy` | the runner's one rule: `hq-host deploy *` and `hq-host rehearse *` | the host's setup |
| `/usr/local/lib/severino-hq/` | the release's tree: `hq/config/` and `deploy/`, with `bin/hq-host` and `bin/hq-secrets` | `hq-host sync`, from the image |
| `/usr/local/lib/severino-hq-verifier/cosign` | root's own copy of cosign, outside the tree a deploy replaces | `hq-host install` |
| `/usr/local/lib/severino-hq-workerd/workerd` | the events Worker's runtime | the host's setup |
| `/opt/apps/severino-hq/secrets/` | the controller's ACME state, and its sealing seed in `seal/` ([Secrets](Secrets.md#sealing-to-the-controller)) | the controller and `hq-host` |
| `/srv/severino-hq/backups/` | the encrypted archives ([Backup](Backup.md)) | `hq-host backup` |
| `/var/lib/severino-hq/release` | the digest-pinned image the web unit runs | a deploy |
| `/var/lib/severino-hq/sign/` | each client's signing key, wrapped by the TPM ([TPM](Security.md#tpm)) | `hq-host sign` |
| `/run/severino-hq-secrets/` | rendered credentials, in memory that never swaps, root's alone | `hq-secrets` |
| `/run/severino-hq/` | the doorbells HQ rings to start a controller, dashboard or automation run | HQ |
| docker volumes `severino-hq_severino_{data,media,exports}` | the database, uploads and exports | HQ |
| docker volumes `severino-hq_severino_{bridge,automation_bridge,events_bridge}` | the sockets the controller, the automation worker and the event readers reach HQ on ([The controller](Architecture.md#the-controller)) | HQ |

`/var/log/severino-hq/` holds the output a deploy keeps off the public log, for
root alone:

| Log | Holds |
| :--- | :--- |
| `setup.log`, `put-back.log` | the last setup, and the last one that put the host back after a failure |
| `rehearsal.log`, `sandbox.log` | each step of the last rehearsal, and the deploy's own sandbox check |
| `extensions.log` | which extensions a refused deploy would have dropped |
| `renovate.log` | every dependency update run |

### hq-host

`hq-host` is the host's side of HQ. It runs as root from the release's tree, and
every unit and the deploy call it. Run with no argument, it prints its commands.

| Command | Does |
| :--- | :--- |
| `run-web` | runs the web container: waits for the rendered environment, hands HQ its port once it is healthy, and tells systemd. With Docker's `"live-restore": true`, a restart of Docker leaves HQ running |
| `controller`, `controller --apply`, `controller --glance`, `controller --events` | one controller pass. Alone it asks every connection whether it answers. `--apply` claims and applies queued work, `--glance` reads the dashboard panels HQ waits on, and `--events` holds the inbound-events Worker's socket until stopped |
| `renovate` | runs a due dependency update, once for each owner, in a container that reaches public IPv4 addresses and nothing else. A run that cannot load its egress table never starts |
| `automation` | runs the automation worker until no run is queued, where `host.json` has an `automation` entry ([The automation worker on the host](Playbooks.md#on-the-host)) |
| `deploy IMAGE` | deploys IMAGE ([A deploy](#a-deploy)) |
| `rehearse IMAGE` | rehearses IMAGE on a copy of production's data, and changes nothing live ([A rehearsal before approval](#a-rehearsal-before-approval)) |
| `release --stage DIR IMAGE`, `release --forward --stage DIR IMAGE` | a deploy's second half, in the new image's own `hq-host`. `--forward` refuses an image built before the running one |
| `replace IMAGE` | switches HQ to an image the host holds, or rolls back, verifying and rehearsing nothing. For the boot drill |
| `install IMAGE`, `install --address ADDRESS IMAGE`, `install --address ADDRESS --network NETWORK IMAGE`, `install --restore ARCHIVE IMAGE` | makes this a host that runs IMAGE ([Install](Install.md)). `--address` names where your own proxy serves HQ, and `--network` whose devices it answers ([Install without Tailscale](Install-Without-Tailscale.md)). `--restore` starts it from a decrypted archive ([Backup](Backup.md#restore)). With no terminal it reads the operator's name and password from stdin, a line each. Run again it changes nothing |
| `install`, `install --config FILE`, `install --network NETWORK`, `install --check` | applies the [host's setup](#host-setup), and ends with HQ serving on what `host.json` says. `--config` first makes FILE `host.json`, `--network` adds a private network HQ answers, and `--check` prints what an apply would change. A failed run puts every file back, and the same command finishes one that was cut off |
| `setup RUNNER`, `setup --vars`, `setup --tls` | the setup alone, in a runner image the host holds. `--vars` prints its variables, and `--tls` renews the events Worker's certificate |
| `connect PROVIDER [NAME=VALUE...]`, `connect` | has HQ use a provider's credential, where `host.json` names no `connect`: asks for it with no echo or reads it from stdin, has the provider try it, and keeps it encrypted. Alone it prints what the host keeps |
| `disconnect NAME` | removes a connection the host keeps. Its credential works at the provider until you revoke it there |
| `sync IMAGE` | replaces the tree with the image's |
| `verify` | reports where the host differs from its release: the tree, each file the setup would change, and the runner's sudo rules |
| `backup` | archives HQ's volumes ([Backup](Backup.md)) |
| `backup --key` | sets the nightly backup up, and prints the key that opens its archives once ([Backup](Backup.md#enabling-it)) |
| `restore ARCHIVE` | puts HQ back as a decrypted archive holds it, or changes nothing and says why ([Backup](Backup.md#restore)) |
| `unit --serve` | answers one of the controller's requests to stop, start or restart a unit ([A container its unit runs](Architecture.md#a-container-its-unit-runs), [HQ's own units](Architecture.md#hqs-own-units)) |
| `check` | says whether HQ here is well, from any account, changing nothing ([Verifying](#verifying)) |
| `events` | tells HQ of each container change and each unit that fails ([Security](Security.md#the-worker-on-hqs-host)) |
| `sign --provision CLIENT`, `sign --renew CLIENT`, `sign --serve CLIENT`, `sign --probe CLIENT` | makes, replaces and serves a client's key in the host's TPM, and proves the TPM still signs ([TPM](Security.md#tpm)) |
| `rehearse-units IMAGE` | starts each program IMAGE's units run once in its sandbox, for CI |
| `dry-run` | reads what a pass reads of the host, for that check |
| `verified DIR` | prints the units install verifies, for `lint:units` |
| `drill --name NAME --data VOLUME --run-dir DIR --app-env FILE web IMAGE`, `drill --name NAME --data VOLUME --run-dir DIR --app-env FILE release IMAGE [COMMAND...]` | prints the docker arguments of the web or its release phase on a copy, for CI |

### Host setup

The host's setup is one Ansible playbook the release carries,
[`deploy/ansible/host.yml`](../deploy/ansible/host.yml). A deploy and
`hq-host install` run it in the runner image the release pins, once they have
checked that image's signature. It:

- makes HQ's accounts, directories and signing key;
- installs the units, and removes each one the release no longer ships;
- renders the drop-ins and the runner's sudo rule that `host.json` decides;
- installs the events Worker's runtime, keys and certificate;
- starts everything, and runs a controller pass as a preflight.

An apply runs in a privileged container with no network, and its output is
`/var/log/severino-hq/setup.log`. It writes only what differs. A check
(`hq-host install --check`) names each file an apply would change, in a container
with no privilege and the host's directories read-only.
[`controller/host/setup.go`](../controller/host/setup.go) states the setup's
security properties. CI applies each release's playbook to a new host and to one
the running release set up (`mise run image:verify:playbook`).

To change `host.json`, install the new file:

```sh
sudo hq-host install --config FILE
```

The release on the host reads FILE before it replaces the live one, so a setting
only a later release knows is refused until that release is deployed.

### Units

The setup installs every unit and drop-in under `deploy/systemd`, then enables
and starts them. To add a unit, add its file.

- **A drop-in of your own** beside one of HQ's is kept, and `verify` does not
  compare it. One in a directory named for a prefix of HQ's units, such as
  `severino-hq-.service.d`, is removed.
- **A running service is restarted** when its definition changes, or a file it
  reads as it starts. A unit that depends on another file names it in
  `X-Restart-Triggers=` (`controller/host/restart.go`).
- **A unit that fails** reaches HQ with no wiring of its own.

| Unit | Runs |
| :--- | :--- |
| `severino-hq-web.socket` | HQ's port, held from boot to shutdown. A request starts a stopped HQ, so to keep HQ stopped, stop this unit |
| `severino-hq-web.service` | the web container. One that turns unhealthy, or stops answering its watchdog, is restarted |
| `severino-hq-secrets.service` / `.timer` | `hq-secrets`, hourly ([Secrets](Secrets.md)) |
| `severino-hq-connect-api.service`, `severino-hq-connect-sync.service` | 1Password Connect, where HQ runs it ([Secrets](Secrets.md#setting-up-1password-connect)) |
| `severino-hq-controller.service` / `.timer` | `hq-host controller --apply`, when HQ queues work, and 15 minutes after each run ends. With nothing due, it starts no container |
| `severino-hq-glance.service` | `hq-host controller --glance`, when a dashboard panel is due or refreshed |
| `severino-hq-listener.service` | `hq-host controller --events`: holds the inbound-events Worker's socket open, outbound. With no events connection it idles |
| `severino-hq-events.service` | `hq-host events`: reads Docker's and systemd's events and hands HQ the ones it reads again for |
| `severino-hq-renovate.service` / `.path` | `hq-host renovate`, when a dependency update is due |
| `severino-hq-automation.service` / `.timer` | `hq-host automation`, when HQ queues a run, and 15 minutes after each worker ends |
| `severino-hq-ring@.path` | starts the controller, glance or automation service when HQ rings its doorbell |
| `var-lib-severino\x2dhq-automation.mount` | the automation worker's journal, mounted so nothing in it can run |
| `severino-hq-backup.service` / `.timer` | `hq-host backup`, nightly once it is set up ([Backup](Backup.md)) |
| `severino-hq-script-drift.service` / `.timer` | `hq-host verify`, daily and after each deploy |
| `severino-hq-workerd.socket` / `.service` | the inbound-events Worker for the senders on this host ([The Worker on HQ's host](Security.md#the-worker-on-hqs-host)) |
| `severino-hq-workerd-tls.service` / `.timer` | `hq-host setup --tls`, daily: renews the senders' certificate with three of its nine days left |
| `severino-hq-unit.socket` / `severino-hq-unit@.service` | `hq-host unit --serve`, one for each of the controller's requests |
| `severino-hq-sign-web.socket`, `severino-hq-sign-controller.socket` and their `@.service` | `hq-host sign --serve`, as that client's own account ([TPM](Security.md#tpm)) |
| `severino-hq-sign-probe@.service` / `.path` | `hq-host sign --probe`, at boot, on each install and when a key changes. It fails naming the fix |

Every service runs in one sandbox,
`deploy/systemd/severino-hq-.service.d/20-sandbox.conf`: no capability and no way
to gain one, a read-only system, no network, Unix sockets only and a system call
allow list. A unit that needs more widens it in its own `30-sandbox.conf`, which
says why. `lint:units` verifies the units and fails a service whose exposure
scores above the bar.

### Reading one dashboard refresh

A glance logs how long each stage and each provider call took. To find what made
a refresh slow:

```sh
journalctl -u severino-hq-glance.service -o short-precise --since -10min
```

| Event | Says |
| :--- | :--- |
| `controller.glance.stage` | `duration_ms` of a `step`: the whole `glance`, a panel, a machine or a Portainer environment |
| `controller.glance.call` | `duration_ms` of one provider call |
| `controller.glance.failed` | the `panel` that could not be read. HQ keeps its last good reading |

A stage or call that failed also names its `failure`.

## A deploy

The Deploy job runs `sudo hq-host deploy IMAGE`. That and `hq-host rehearse
IMAGE` are all the runner may run as root. Root trusts nothing the runner says,
and checks the approval itself
([`controller/host/approval.go`](../controller/host/approval.go)):

- The runner brings a token GitHub signed for this image, naming `deploy.yml` on
  this repository's `main`.
- Root reads GitHub's
  [record of who approved that run](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run),
  and deploys only where a person approved it for `production` and nobody
  rejected it.

The host must reach `token.actions.githubusercontent.com` and `api.github.com`.
It holds no GitHub credential for this, so the repository must be public. Where
the statement, the approval or GitHub's answer is missing, the deploy is refused
in one line that says why.

A person deploys by hand with `sudo hq-host deploy IMAGE`, from any account but
the runner's, which `runner.user` in `host.json` names. Where it names none, an
unattended deploy is taken for the runner's.

`hq-host deploy` then:

1. Refuses anything but a digest-pinned reference to one of the repository's two
   images, signed by `compose.yml` on `main`.
2. Reads which extensions the running release carries.
3. Removes HQ's own old images, checks free space and pulls. It never removes
   another app's images, so a disk they fill refuses the deploy. It refuses an
   image that drops an extension not declared retired
   ([Composition](Plugins.md#composition)), and, where no person named the
   image, one built before the running one.
4. Hands over to the new image's own `hq-host`, so every later step is the new
   release's code.
5. Checks and pulls the runner image, and makes the accounts and directories the
   release adds. These stay after a refusal or a rollback.
6. Checks that the release reads `host.json`, and starts each program its units
   run once, in that unit's sandbox. It first runs the whole rehearsal again where
   the last one did not pass this very image, is over a day old, or is older than
   the last release to go live. A failure here refuses the release, and
   production is not touched.
7. Stops HQ's timers and paths, and waits up to three minutes for a controller
   run or secret render already in flight.
8. Replaces the tree and the web's units, records the image and restarts the web.
   A request that comes meanwhile waits on the port. The release phase migrates
   the database, and the restart returns once HQ is healthy.
9. Applies the whole [setup](#host-setup), which starts what step 7 stopped.
10. Starts `hq-host verify` as a unit of its own. Drift it finds fails that unit,
    which HQ reports, and never the deploy.

### The release phase

Each start of the web unit first runs `manage.py release` in a one-shot
container with no network. It copies the database where it has anything to
migrate, and migrates it within three minutes. Only then does the web start. Its
output is in the unit's journal.

An app's old migrations are squashed in time. A database that applied only some
of them is refused, and must first run the last release that ships them.

### When a deploy fails

A failure from step 7 on puts back the previous image, tree, units and setup, and
the database as it was before the migration.

- A release that never became healthy answered nobody, so what it wrote is
  dropped.
- One that became healthy, and whose setup then failed, may hold what a person
  wrote. Its database is kept beside the live one, under a name with its date.
  Each deploy names the ones there until the nightly backup removes them, at the
  age it removes an archive.

A rollback that fails ends the deploy with a status of its own, and the
deployment says production's state is unknown.

### A rehearsal before approval

`hq-host rehearse IMAGE` tries a release on a copy of production's database. It
changes nothing live, lends the release no provider's credential, and starts none
of its programs outside a container with no network
([`controller/host/rehearse.go`](../controller/host/rehearse.go) states what holds
that). It has ten minutes, and the least share of the CPU while HQ is busy.

| Check | Passes when |
| :--- | :--- |
| `env` | `host.json` reads |
| `copy` | the database was copied, with room for it on the disk |
| `migrate` | the release phase migrated the copy within three minutes. It says `<state>,<seconds>` |
| `ready`, `socket` | the web boots on the copy and serves its bridge |
| `integrity` | the copy is whole |
| `stored` | every stored value loads through its declared shape. `<n>-refused` counts those that do not, and the log names each one's table, row and field |
| `jobs`, `memory` | scheduled work ran, and nothing was killed for memory |
| `pages` | every page in the menu answers the first operator. `<n>-failed` counts those that do not, `unread` means none were read, and `no-operator`, which passes, that the copy has nobody to sign in as |
| `live` | the live HQ did not restart meanwhile |

The run's page lists these as they are. HQ words each on its page for the deploy.
Each step's output is in `/var/log/severino-hq/rehearsal.log`, and the record, with
what each page cost, in `/var/lib/severino-hq/rehearsal-pages.json`, which HQ shows
on the release's page. No release is refused for what a page costs.

One rehearsal runs at a time, and never beside a deploy. One that was killed
leaves containers and a copy of the database, which the next rehearsal or deploy
removes.

Before a merge, CI runs a smaller version on example data
(`mise run image:verify:upgrade`): the release production runs makes a database,
and the new one must migrate it, load every value in it and serve. The running
release must then load what the new one stores, which a rollback by hand needs.
`UPGRADE_FROM` names another image to upgrade from.

### After a release

HQ keeps each release and what it measured of itself, and shows them at
`/hq/releases/`: how each deploy ended, what each page cost and the errors raised
while it was live.

## Configuration

HQ's settings, the ones you may set first: [Settings](Settings.md).

## Network exposure

HQ answers on `127.0.0.1:8000` alone. systemd holds that port from boot to
shutdown (`severino-hq-web.socket`), so no other process can take it, and a
request that comes during a restart waits. The container is on the host's network,
since HQ reaches its identity provider as the host does and knows its machine by
the host's addresses.

Tailscale Serve, or a reverse proxy of yours on the host, terminates TLS and
forwards everything to it: the pages, `/api/mcp/` for agents, and `/.well-known/`.

- The proxy's address is the only entry in `SEVERINO_TRUSTED_PROXIES`, the one
  source whose forwarded address and scheme HQ believes.
- On a tailnet, let the host answer 443 on its Tailscale interface and loopback
  alone.
- Forward HQ from no router.

With a Caddy on a tailnet, HQ's site imports a snippet that refuses everything
outside Tailscale's two ranges and the server itself:

```caddyfile
(tailnet) {
	@outside not remote_ip 100.64.0.0/10 fd7a:115c:a1e0::/48 127.0.0.0/8 ::1
	respond @outside 403
}
```

HQ reads whom the route lets in from the configuration Caddy runs. One that
refuses nobody reads "Every address allowed", one that lets in more than those
ranges "Other sources allowed", and one HQ cannot read "Not read". The whole
checklist is in [Security](Security.md#production-checklist).

## Remote targets

The controller deploys certificates and sites to two kinds of receiver. An
administrator installs each, it refuses every operation it does not list, and a
deploy cannot change what it allows.

| Target | Receiver |
| :--- | :--- |
| a server whose Caddy HQ manages | `hq-edge`, root's, at `/usr/local/sbin/severino-hq-edge-controller`. The controller's key there runs it and nothing else, and its account may sudo nothing else ([`controller/edge`](../controller/edge) states what it trusts) |
| a cPanel account | [`deploy/targets/severino-hq-cpanel-controller`](../deploy/targets/severino-hq-cpanel-controller), installed as that account, with the controller's key forced to the script |

### Installing the receiver

The program HQ manages a server's Caddy through: [Installing the receiver](Caddy.md#installing-the-receiver).

### Connecting a Caddy server

Having HQ manage a server's Caddy: [Connecting a Caddy server](Caddy.md#connecting-a-caddy-server).

### Sites from git

Keeping a server's sites in a repository: [Sites from git](Caddy.md#sites-from-git).

## Verifying

On the host:

```sh
sudo hq-host check
```

It says whether HQ answers, its secrets rendered, it reaches Pocket ID where it
signs people in, the signers sign, the disk has room, and the host is what its
release set up. It exits 0 when HQ is well, 1 for a fault, and 3 where something
could not be verified, which it names. `mise run check:release` runs the same
check over SSH on `SEVERINO_HQ_DEPLOY_HOST`, in the code about to be released.

From a device HQ lets in, a page redirects to `/accounts/login/` until you sign
in.

| Symptom | Cause |
| :--- | :--- |
| the proxy times out (504) | HQ is not serving, and requests wait on its port: `journalctl -u severino-hq-web.service` |
| 502 from the proxy | nothing holds `127.0.0.1:8000`: `systemctl status severino-hq-web.socket` |
| the web unit stays `activating` | the environment has not rendered: `journalctl -u severino-hq-secrets.service` |
| CSRF errors on sign-in | `address` in `host.json` is not the address in the browser, or the proxy's address is not in `SEVERINO_TRUSTED_PROXIES` |
| CI fails in "Fetch the pinned extensions" | the commit `composition/extensions.json` pins was never pushed to the extensions' repository, or `EXTENSIONS_DEPLOY_KEY` is not set |
| an extension merged and nothing deployed | `main` does not pin its commit: run `mise run extensions:pin` in a pull request here |
| the Deploy step failed | the deployment's description says what production runs, and `/var/log/severino-hq/` on the host has the detail |
| a deploy refuses an image that drops an extension | name the extension in `retired.json` in the extensions' repository and pin that commit, or restore it |
| a push says `permission_denied: write_package` | the package does not give this repository write: in its settings, under Manage Actions access, give it the Write role |
| minting HQ's token says `Bad credentials` or `could not create installation access token` | the key or client ID in the secrets is not the app's: run `mise run wire-github-app` |
| a step as HQ's app says `Resource not accessible by integration` | the installation lacks a permission: compare it with `deploy/github-apps.json` and accept the change |
