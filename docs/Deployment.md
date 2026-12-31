# Deployment

HQ runs on one Linux host, reachable only over a tailnet. systemd runs it: the
web container under `severino-hq-web.service`, the controller and the scheduled
work as oneshot units beside it. A merge to `main` reaches that host through
two workflow runs and one approval. Nothing on the host is built there or read
from a checkout.

![How changes reach HQ: a pull request, whose tree pins the extensions' commit, is checked and composed; its merge promotes the signed composition; Deploy rehearses it on a copy of production's data, waits for approval, and the self-hosted runner hands it to hq-host on the host](diagrams/changes-reach-hq.png)

<sup>Source: [`docs/diagrams/changes-reach-hq.mmd`](diagrams/changes-reach-hq.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

## The pipeline

CI starts Deploy, naming the commit, so nothing waits on a schedule. Only a push
to `main` makes a release, and one merge makes one: a merge in the extensions'
repository starts nothing here.

| Workflow | Started by | Does |
| :--- | :--- | :--- |
| **CI** (`ci.yml`) | every pull request, a draft included, and push to `main` ([What a pull request runs](Development.md#what-a-pull-request-runs)) | Lint, Test, Browser, Scan and Build (build and publish the host image and the automation worker's image it pins, signing neither), each running the task of its name, and Build verify, which checks the images Build published. On a pull request, the composition runs beside them, then **Ready**, which passes only when every job did. On `main`, **Release** composes HQ and signs its images once they passed, and **Start Deploy** hands Deploy the commit |
| **Compose** (`compose.yml`) | CI, as a job of its run: on a pull request, and on `main` as Release | the host image plus every extension its tree pins, verified as one application, then every image of the run signed: the worker's, the host image and the composition, as the pull request's, which no deploy accepts, or as `main`'s, each with its SBOM attested and then tagged ([Composition](Plugins.md#composition)) |
| **Deploy** (`deploy.yml`) | CI's Start Deploy; a person, to redeploy or roll back | rehearses the release on the self-hosted runner ([A rehearsal before approval](#a-rehearsal-before-approval)), waits for approval in the `production` environment, then deploys it there |
| **Deploy Worker** (`deploy-worker.yml`) | Deploy, once a release or a rollback is live; a person | deploys the inbound-events Worker from the commit production runs, in the `inbound-worker` environment, or nothing when the Worker Cloudflare serves came from a commit with the same Worker files |

The Worker follows the release rather than the merge, so it never serves a
route production HQ lacks, and a rollback takes it back with HQ:
`worker:deploy` refuses any commit but the one production runs, as GitHub's
deployments record it (`tools/pipeline/production.py`), a manual run included.

Each CI job is named for the `mise` task it runs, so the gates are declared
once, as tasks in their job's file under [`mise-tasks/`](../mise-tasks) ([Development](Development.md)).

A release is two images, each named by the repository's owner and name in
lower case, and `hq-host` deploys either (`images` in
[`deploy/outcomes.json`](../deploy/outcomes.json)):

- the public image, `ghcr.io/OWNER/REPO`, which is the composition of no
  extensions: an empty lock, an empty retired list and admission on;
- the composition, `ghcr.io/OWNER/REPO/composition`, which is that image with
  the extensions.

On `main`, once every gate passed, Compose's Sign job signs them, attests
their SBOMs, and only then tags each with its full commit.

Publish (`publish.yml`), run by hand when a version is worth offering to other
people, makes a GitHub release of the public image production runs:

1. It checks the image's signature and commit as a host does.
2. A new Debian and a new Ubuntu server install it by [Install](Install.md)'s own
   blocks, and a new Ubuntu by those of
   [Install without Tailscale](Install-Without-Tailscale.md), opened from a laptop
   on the network let in and refused from another (`mise-tasks/image/walk`).
3. It makes the GitHub release, whose text is Install's blocks with the image's
   digest. Its name, `YYYY.M.N`, follows the month's highest tag.
4. It gives the image that name in the registry, and moves `latest` to it last.

It offers nothing where production runs the last release already, a commit older
than it, or one with no public image. Where a run failed, start a new one, which
finishes a release already made. An old one run again is refused once a later
version is released.

To withdraw a release, delete it and leave its tag: GitHub takes no release at
[a tag an immutable one had](https://docs.github.com/en/code-security/supply-chain-security/understanding-your-software-supply-chain/immutable-releases),
and the next version is counted past it.

The `sha-` tags name what a run built, which says nothing of
whether it passed. How Compose fetches, checks and assembles the extensions is in
[Extensions](Plugins.md#composition). It stamps the released commit into the image
(`SEVERINO_HQ_REVISION`), so production reports the commit it runs.

Each release also pins the automation worker's image, the Dockerfile's
`runner` stage (`ghcr.io/OWNER/REPO/runner`). Build builds and pushes it first
and writes the digest the push reported to `/app/deploy/automation/image`, the
host image's last layer, which the composition inherits. Compose scans the
worker's image with `mise run image:trivy`, and signs it first, so no signed
image pins an unsigned one. The release's `hq-host release` checks that
signature before it pulls the worker image, and refuses a pin that is not the source's signed runner image by
digest (`release --stage DIR IMAGE`, below).

Each image signed on `main` also carries a signed CycloneDX SBOM, Trivy's
list of its Debian packages, Python distributions (the composition's include
the extensions) and Go binaries' modules. The SBOM is attested by the same
workflow identity and stored beside the image. To read one, of either name or
the worker's:

```sh
cosign verify-attestation --type cyclonedx \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/OWNER/REPO/.github/workflows/compose.yml@refs/heads/main \
  --certificate-github-workflow-repository OWNER/REPO --certificate-github-workflow-ref refs/heads/main \
  ghcr.io/OWNER/REPO@sha256:... | jq -r .payload | base64 -d | jq .predicate
```

A pull request never starts Deploy, so no pull request's code reaches the
self-hosted runner. The runner dials out to GitHub; nothing inbound is opened.
To redeploy or roll back, run **Deploy** with the commit to put back, whose
composition is in the registry: a commit names one, since its tree pins the
extensions. A rollback to one from before an extension was added drops it, so
Deploy refuses it. Revert the change instead, which composes the tree that
leaves. Going back needs the run's approval, or a person at a terminal on the
host ([What a host installs](Security.md#what-a-host-installs)).

A newer push to `main` cancels the run of the one before it, a composition under
way included. That loses nothing: the newer tree holds the older one's change,
and its release carries both. The older commit then has no composition and no
deployment. GitHub marks its run *cancelled*, and HQ shows the newer one's,
never a failure. Once composed, a release that waits for approval is not
cancelled by a merge but by the newer release's own wait
([Releasing a deploy](#releasing-a-deploy)).

Migrations run in a release phase, as Heroku's release phase and an init
container run them. Every start of the web unit (a deploy's restart, a boot,
the first start on an empty volume) runs `manage.py release` in a one-shot
container of the release's image on the web's own mounts, with no network,
within three minutes (`ReleaseBound`), its output in the unit's journal. Only
once it exits 0 does the web container start, so the web serves only a schema
its release phase migrated, and never loads a migration itself. A release phase still
running at its bound prints every process's stacks (`PYTHONFAULTHANDLER`)
before it is removed, and fails the start.

An app's older migrations are squashed into one that makes its tables, which
names them in Django's `replaces` while their files are deleted. A new
database runs that one. A database that had applied them all records it and
changes nothing. One that had applied only some is refused, since the rest are
no longer shipped: it first runs the last release that ships them.

A release that fails is undone whole. One that migrates anything keeps a copy of
the database first (`SEVERINO_SCHEMA_SNAPSHOT`, at the path
`hq-host run-web` names). The rollback stops HQ, puts that copy back and starts
the previous image on the schema it was built with. A release that never became
healthy answered nobody, so what it wrote goes with it. One that did, and whose
setup then failed, may hold what a person wrote, so its database is set aside:
moved to a name with its date, beside the live one. So is a copy that a killed
deploy or a failed rollback left. Every deploy names the ones there until the nightly
backup removes them, at the age it removes an archive. A rollback by hand, to a
release that already stood, keeps the schema the newer release left: nothing unapplies a migration. So a
migration is one the release before it can run on (add a table, or a column
that is nullable or has a `db_default`, which `lint:ast-grep` holds, and remove
one only in a later release),
or that rollback starts from a backup ([Backup](Backup.md)). A column leaves in
two releases, since Django's every query names each column a model declares:
undeclared in one, the table keeping it nullable or with a `db_default`, and
dropped in the next. A closed shape a value is stored in gains no field either,
since the release before refuses it: the new fact is stored in a column of its
own, and `image:verify:upgrade` has that release load what this one stores. A
record of a kind the older release lacks is left out of what it reads
(`DeclaredRecords`), and its first sweep forgets it.
A release older
than connected GitHub accounts drops each one at its person's next sign-in and
does not end it at GitHub, so people disconnect before the rollback, or connect
again once HQ is forward. A release that
draws its own copy of what a newer one searches in place (the audit log,
events) finds almost nothing of them after such a rollback, since the newer one
removed the copies, until `manage.py rebuild_search_index` has run on it. The
way forward again removes that copy by itself.
`tools/pipeline/host-boot-drill.sh` switches to a release that serves and to one
that cannot, and proves the previous one serves again on its own schema.

A release's migrations meet data before it merges, as GitLab's migration
pipeline runs them on a production-like clone. `image:verify:upgrade`, one of
the checks `mise run build` runs (CI's Build verify job), pulls the
host image of the commit production runs (`tools/pipeline/production.py
running`). That release migrates a new volume and seeds it with the bench's
synthetic records at the bench tests' small scale (`manage.py seed scale
--scale`, `hq/platform/core/bench.py`). The candidate's release phase then
migrates it, its web must come up healthy, and every stored value must load
through its shapes (`manage.py stored_json`). How long a migration takes is
the rehearsal's to say, on a copy of production's own data
([A rehearsal before approval](#a-rehearsal-before-approval)). `UPGRADE_FROM`
names another image to upgrade from. With no release live, there is nothing to
drill.

### Checked once

When a pull request merges, the push to `main` asks
`tools/pipeline/proven-on-pr.sh` whether the pull request already proved it.
That takes three things: its last CI run passed; the merge commit that run
built has the pushed commit's tree; and Compose signed its host image, worker
image and composition at that commit, as each signature's certificate says. An
image an earlier run of the pull request signed names another commit, and is
not promoted. With all three, Build puts
the first two under the commit's `sha-` tag by digest, Release promotes the
public image and the composition, and Lint, Test and Browser are skipped. A leg
that run left out is one its change cannot reach ([What a pull request
runs](Development.md#what-a-pull-request-runs)). Short of all three, every gate
runs again, the extensions' checks among them, and HQ is composed in full.

The tree names everything a composition is made of, the extensions' commit
among it, so the proof of the tree is the proof of the composition. The pull
request pushed it as `composition:pr-<head>` once its suite, boot and scan
passed, and signed it once the extensions' checks had too, as the pull
request's (`compose.yml@refs/pull/<number>/merge`, which `hq-host deploy`
refuses). Release signs and attests that manifest as main's, and puts it, byte
for byte, under `composition:<commit>`, as it does the public image: no build,
suite, boot or scan. This follows promotion by digest as SLSA frames it: the
artifact verified is the one released, its provenance checked before it is
promoted, as GitHub's merge queue holds a merge to the tree it tested.

The promoted image names the pull request's head as its
`org.opencontainers.image.revision`. Deploy records the commit on main it
releases, with the image's digest in the deployment's payload, and HQ judges
whether it runs that release by the digest.

### Where a change stands

GitHub's own records say it:

- **Ready** on a pull request is the one check the `main` ruleset requires,
  expected from GitHub Actions. It fails when a job it needs did not pass, and
  its summary names each job that did not.
- A **deployment** to the `production` environment, on the commit Deploy was
  handed: *queued* while it waits for approval, *in progress* once approved,
  then its outcome ([Deployment outcomes](#deployment-outcomes)). GitHub shows
  it on the commit, the merged pull request and the environment's page.
- **Severino HQ · Production** on the extensions' commit `main` pins: opened and
  moved on by HQ's controller, through HQ's GitHub App, until production runs it, when its connection manages `github.delivery`. That is
  HQ reporting on what it runs, not a CI verdict.

### Deployment outcomes

A deployment's outcome is the one `deploy/outcomes.json` declares for
`hq-host deploy`'s exit status, each with its state, description and what
production runs after it. hq-host's statuses are generated from that file and
Report reads it, so it is the one place an outcome changes.

| Outcome | When | Production runs |
| --- | --- | --- |
| *success* | the release went live | the release |
| *failure* | the release never went live | the previous image |
| *error* | the release never went live and putting the previous image back failed too | unknown until someone looks at the host |

A deploy hq-host never answered is told apart by whether GitHub's record of
the run shows the deploy step began:

| Outcome | When | Production runs |
| --- | --- | --- |
| *inactive* or *failure* | the step never began: not approved, superseded, or cancelled while it waited | the previous image |
| *error*, interrupted | the step began, then a person or the job's timeout cancelled it, or its runner was lost; or the record was not read | unknown until `hq-host verify` reads the host |

The run's page says what a person needs before approving, in this order: what
the release changes in what production runs, by the pull requests it brings or
takes back, with the comparison; and whether it passed its rehearsal, with each
failed check. The rest is folded. Resolve and Verdict
write it (`tools/pipeline/production.py`), and each check's words are the ones
HQ's Rehearsal step shows (`hq/platform/application/rehearsal_words.py`).

Once a release is live the page also gives the `cosign verify` command for the
image it deployed.

Resolve records the deployment itself: the environment's job sets
`deployment: false`, since the deployment GitHub would record names the
commit `main` was at when the run started and succeeds once approved.

### Releasing a deploy

Approve waits on the `production` environment, whose required reviewer is
you. Rehearse ran first, and its verdict is on the run's page, beside the
button. A failed one still asks: the installed `hq-host` may not know how to
start a release that changes how it is started. Approving it then rehearses it
again in the release's own code, which refuses a real failure and leaves production as
it was. Approve or reject it on the run's page, in GitHub or GitHub Mobile, which
notifies you ([Reviewing deployments](https://docs.github.com/en/actions/managing-workflow-runs/reviewing-deployments)).
HQ shows a waiting run as the deploy's Approval step and the `github-waiting`
finding (`deploy_flow`), read-only, its link the run's page, and never
answers GitHub. A rehearsal that failed before the approval is said on its step
and is no failed deploy. A release you reject, or a newer one supersedes, leaves
production as it was, and HQ raises nothing about it.

Each attempt of a run is approved on its own: GitHub's record of a run's
approvals starts empty when it is re-run, and root reads that record. After a
deploy that failed, choose **Re-run all jobs** or run Deploy again, and approve
it. **Re-run failed jobs** skips Approve, so root refuses it.

### When a run fails

`gh run view RUN_ID` prints the annotations of each failed job, which GitHub
also shows on its check: one for each gate that failed in CI, with the command
that reruns it and its failed tests or last lines
(`tools/gate/verdict.py`). They
appear as soon as the step ends, before its log can be read. A step shows ten,
so past that the last one names the rest. `mise run audit:ci-timings RUN_ID` prints where a run's
time went: each job's and step's seconds, the jobs on its critical path, and
under each test job the CPU it drew and the share the host's other guests
took (steal), so a slow run reads as a slower machine, a contended one or more
work.

Every log is public, so each failure is reported at two levels:

| Where | Says | Holds |
| :--- | :--- | :--- |
| the run's log and summary | the failed step and its error, failing host test ids, counts | nothing that names an extension or the host |
| the sealed `failure-logs` artifacts, one per failed job | what the log withheld: the composed suite's output, an extension's check against the host, a refused composition's reason, a container's log | readable only with the operator's identity, or the controller's, which shows each log's last lines as the failing job's cause |
| Fuzz's `failure-logs-fuzz` artifact | each input that failed, at its path under `controller/` | public, as the inputs are |
| the host, `/var/log/severino-hq/` | the pull, sync, install and failed-health output, root-only | the host's own detail |

Compose writes what it withholds to `WITHHELD_DIR`;
`tools/pipeline/seal-failure-logs.sh` encrypts it with [age](https://age-encryption.org)
to `FAILURE_LOG_RECIPIENT` in [`tools/pipeline/toolchain.env`](../tools/pipeline/toolchain.env),
and to the repository variable `FAILURE_LOG_CONTROLLER_RECIPIENT` where it is
set. A repository that names no extensions has nothing private to withhold, so its
job's own log shows it instead. `mise run failure-logs RUN_ID` opens a sealed
one with the identity in
`SEVERINO_FAILURE_LOG_IDENTITY`, and fetches Fuzz's inputs beside it as they
are. To rotate, generate a pair with
`age-keygen -pq`, store the identity, and replace the recipient; runs sealed
before then need the old identity.

The controller opens a failed job's artifact, `failure-logs-<check run id>`,
with the `failure_log_identity` field of the GitHub App connection
([Connections](Connections.md#github-app)), whose public half is
`FAILURE_LOG_CONTROLLER_RECIPIENT`, made with `age-keygen -pq` as the
operator's is: age refuses to seal to a classic key beside a post-quantum one,
so a run whose controller recipient it refuses is sealed for the operator
alone, with a warning. That identity opens only these artifacts,
which the operator's identity opens too, and lives only in the controller's
connections on the host. The artifact is read with the repository's read
token, opened in memory, and only each log's last lines are kept, which may
name extensions: this is the operator's own HQ, so its pages show them.

To make or rotate the controller's pair in one step, the identity goes
straight into the connection item as its key line alone, since a connection
field holds one line, and its public half becomes the variable:

```sh
key=$(age-keygen -pq 2>/dev/null | grep '^AGE-SECRET-KEY') && op item edit '<GitHub App connection item>' --vault '<its vault>' "failure_log_identity[concealed]=$key" >/dev/null && printf '%s\n' "$key" | age-keygen -y | gh variable set FAILURE_LOG_CONTROLLER_RECIPIENT && unset key
```

Extension values never pass through a step's `env:` block, which the log
prints: they move between steps as files. The two secrets that do name the
extensions' repository are masked as every secret is.

### HQ's GitHub App

One app, registered with the permissions in
[`deploy/github-apps.json`](../deploy/github-apps.json) (a test holds them to
what HQ asks for), its webhook the inbound-events Worker's
([Provider Events](Provider-Events.md)), installed on the
host repository, every extension and each repository a host grant names
([Tokens on the host](#tokens-on-the-host)). Each use mints an hour-long token
for only what it does:

| Who | Holds the key as | Asks for |
| :--- | :--- | :--- |
| the controller | an SSH Key item in the vault, rendered for openssl only | what each read or report needs; Contents and Pull requests write on one repository to merge a pull request you approved |
| CI's Start Deploy; Deploy's Resolve and Report; Release; HQ Edge; Renovate | `HQ_APP_KEY` and `HQ_APP_CLIENT_ID` on the `hq-app` environment, `main` only | Actions write to start Deploy; Deployments write to say where a release stands; Contents write to make a release, and for Release Workflows write, which GitHub asks of a tag on a commit whose workflows are not main's; what an update's pull request takes |
| Deploy's Approve | the same two on `production`, `main` only, once it is approved | Deployments write |

Every use under one installation shares its hourly allowance. The controller
leaves at least 1,000 requests of it to the pipeline and the dependency update
run, and reads a repository in full only when it changed or its hourly full
read is due ([Architecture](Architecture.md#providers)). So a deploy's report
does not wait on the readings.

Any branch's workflow can read a repository secret, so the key is none: GitHub
hands an environment's secrets only to a job of a branch the environment names.
Each of those jobs sets `deployment: false`, which keeps that rule and records
no deployment of its own. A pull request holds no key of the app. It reads the
extensions with a deploy key that can only read their repository.

`mise run wire-github-app` reads the key from 1Password, makes `hq-app`, refuses
an environment not limited to `main`, and sets those
secrets through standard input. With `--extensions OWNER/REPO` it also puts a new
read-only deploy key on that repository, sets `EXTENSIONS_DEPLOY_KEY` and
`EXTENSIONS_REPOSITORY`, and removes the key it put there before. The client ID is a secret too: a variable is state
outside the repository that changes what a build does.

For the controller, keep the key as an SSH Key item beside the connection
item [Connections](Connections.md#github-app) lays out, whose `signing_key`
names the SSH Key item. Leave `manages` off
until the sweep's view of each extension's pinned and running commit
matches GitHub, then set it and adopt the `github.delivery` record.

To rotate: generate a second key on the app, replace the SSH Key item's key,
run the script again, wait for the connection probe to show the new
fingerprint, then delete the old key on GitHub.

### Tokens on the host

A program on the host that needs to reach GitHub, such as a timer that clones
a private repository, is given an installation token of HQ's app by a grant
(`Grant` in `controller/host/grant.go`). A grant names the repositories, all
under one account, the permissions, and the file the token goes to. HQ has one
grant of its own, the dependency update run's (`DependencyUpdates`). HQ's plan
names that grant's repositories and says when a run is due, and root spools its
hand-off for `severino-hq-renovate.service`. A host adds its own grants to
`grants` in `/etc/severino-hq/host.json`, one entry each:

```json
"grants": [{"name": "example-pull", "repositories": ["example/notes"], "permissions": {"contents": "read", "metadata": "read"}, "path": "/run/example-pull/github_token"}]
```

The automation worker's procedures come from the repository the host's
`automation` entry names, an Ansible project at its root, and, for a
private one, the grant whose token fetches it, which must read that
repository's contents and may do nothing but read:

```json
"grants": [{"name": "automation-projects", "repositories": ["example/playbooks"], "permissions": {"contents": "read", "metadata": "read"}, "path": "/run/severino-hq-automation/github_token"}],
"automation": {"repository": "example/playbooks", "grant": "automation-projects"}
```

`hq-host install --config` with the entry added starts the worker, which takes
whatever was queued before the host had one.

`hq-host controller` reads the grants on every pass, so a grant added there
takes effect on the next pass with no other step. Install the app on each
repository a grant names. Until then, each applying pass reports
`github.grant:<name>` on the app's connection as work it could not finish:
"the GitHub App is not installed on <owner>/<repository>".

What a program reading a grant's file can rely on:

- The file holds the token alone, with no newline. It is root's, mode 0400, in
  a directory only root enters (made 0700 if absent, and set to 0700 if it
  is not). It lies under `/run`, which systemd mounts as tmpfs, so a token
  never reaches a disk.
- It is replaced whole, by a rename: a reader sees the old token or the new
  one, never part of one.
- A token lives an hour, and a pass mints a new one once the file is half an
  hour old. A pass runs at least every 15 minutes, so the token in the file
  always has at least about 15 minutes left. A program that runs longer than
  that reads the file again rather than keeping the token.

The security properties:

- The controller's container writes only to its own out directory. It is told
  which grants are due (their names, repositories and permissions), never
  where a grant's token goes.
- Root reads `<name>.json` from the out directory only for a grant its own
  copy declares. It opens the file without following a link, refuses one with
  a second name or one larger than a hand-off can be, and holds it to the
  exact hand-off shape. It takes a token only if it expires within the hour,
  and for a host's grant only one token covering exactly the declared
  repositories. Anything else in the directory is logged as refused, naming
  no token, and removed.
- A grant's path must be a file in a directory of its own under `/run`,
  outside HQ's own directories (`/run/severino-hq`, its secrets, the
  dependency run's spool, the unit socket's directory), and no two grants
  share a name or a path. `hq-host` refuses a configuration that breaks this.
- The token reaches exactly the declared repositories with exactly the
  declared permissions, which cannot exceed what the app is registered with
  (`deploy/github-apps.json`): GitHub refuses a token that asks for more. It
  is written to that file only, never to a record, a log line or an error.
- HQ's web, which plans the dependency run, cannot add or widen a host's
  grant: only root's configuration declares those.

## The host

| Path | Holds | Written by |
| :--- | :--- | :--- |
| `/usr/local/lib/severino-hq/` | the root-owned tree: `hq/config/`, `deploy/` (units, `bin/hq-host`, `bin/hq-secrets`) | `hq-host sync`, from the image |
| `/usr/local/lib/severino-hq-verifier/cosign` | root's pinned cosign, outside the tree a deploy replaces | `hq-host install` |
| `/usr/local/lib/severino-hq-workerd/workerd` | the runtime of the events Worker on this host, the runner image's copy, outside the tree since every check reads that whole | the host's setup |
| `/etc/severino-hq/host.json` | the host's own values ([`deploy/host.example.json`](../deploy/host.example.json)) | the operator |
| `/etc/systemd/system/` | every unit and drop-in under `deploy/systemd`, plus the drop-ins rendered from `host.json` | the host's setup ([Host setup](#host-setup)) |
| `/etc/sudoers.d/severino-hq-deploy` | the runner's one rule: `hq-host deploy *` and `hq-host rehearse *`. sudo-rs matches no pattern inside an argument, so root checks the image: exactly one argument, a digest-pinned composition of this repository, signed by its compose workflow | the host's setup |
| `/etc/credstore.encrypted/` | the Connect token, as an encrypted systemd credential | the operator ([Secrets](Secrets.md)) |
| `/var/lib/severino-hq/release` | the digest-pinned image the web unit runs | a deploy |
| `/run/severino-hq-secrets/` | rendered credentials, on a root-only `noswap` tmpfs (`run-severino\x2dhq\x2dsecrets.mount`) | `hq-secrets` |
| `/run/severino-hq/` | the doorbells HQ rings: `controller-doorbell` when it queues controller work, `glance-doorbell` when someone asks for a dashboard reading, `automation-doorbell` when it queues a procedure's run, which a controller pass rings too as it places a grant's first token | `deploy/tmpfiles/severino-hq.conf` |
| `/run/severino-hq-unit/` | the unit socket, in a directory only the controller's account and root may enter, mounted into the controller's container alone | `deploy/tmpfiles/severino-hq.conf`, `severino-hq-unit.socket` |
| `/run/severino-hq-sign/web/`, `/run/severino-hq-sign/controller/` | each client's signer socket, root's, mode 0750, entered only by that client's group (`severino-hq-sign-web`, `severino-hq-sign-controller`), which only that client's container is given, mounted into it alone, read-only | `deploy/tmpfiles/severino-hq.conf`, `deploy/sysusers/severino-hq.conf`, the sockets |
| `/var/lib/severino-hq/sign/web/`, `/var/lib/severino-hq/sign/controller/` | each client's key as the TPM wrapped it, its signer account's alone, mode 0700 | `deploy/tmpfiles/severino-hq.conf`, `hq-host sign --provision` and `--renew` |
| each grant's `path` under `/run` | a host grant's installation token, root's, mode 0400 ([Tokens on the host](#tokens-on-the-host)) | `hq-host controller` |
| `/run/severino-hq-runs/` | root's, mode 0711: one empty file per hq-host run in flight that starts containers (a pass, a deploy, a worker, a dependency run), named by the nonce its containers carry as `severino-hq.run`, mounted read-only into a pass, which leaves those containers out of what it finds (`controller/host/runs.go`) | `deploy/tmpfiles/severino-hq.conf`, each such run |
| `/run/severino-hq-deploy/web.lock` | root-only, mounted nowhere: held exclusively while a rollback puts HQ's database back, and taken shared as the web unit starts, so a request waiting on the port starts no web on a database being replaced | `deploy/tmpfiles/severino-hq.conf` |
| `/run/severino-hq-handoff/` | root's alone: `web`, HQ's account's, which the web container is given at `/run/hq-web`: its probe's socket, and the one it is handed HQ's port on. A web that left anything but a socket at either path keeps every later one from starting there, until root removes it or the host boots | `deploy/tmpfiles/severino-hq.conf` |
| `/run/severino-hq-deploy/deploy.lock` | root-only, mounted nowhere: held exclusively by a deploy while it replaces the release, shared by the unit socket while it acts on a unit the release ships | `deploy/tmpfiles/severino-hq.conf` |
| `/run/severino-hq-renovate/` | root-only: a validated dependency handoff waiting to run, and each run's environment files, removed when it ends | `deploy/tmpfiles/severino-hq.conf`, `hq-host controller`, `hq-host renovate` |
| `/run/severino-hq-secrets/automation.*/` | one automation worker's lent connections, identities and token, the web account's, removed when it ends | `hq-host automation` |
| `/var/lib/severino-hq/automation/` | the automation worker's journal, the web account's alone, mode 0700, a `noexec` mount of its own | `deploy/tmpfiles/severino-hq.conf`, `var-lib-severino\x2dhq-automation.mount`, the worker |
| `/var/lib/severino-hq/renovate/dependency-run.json` | the last dependency run's outcome, given read-only to the next controller pass | `hq-host renovate` |
| `/opt/apps/severino-hq/secrets/` | made by `deploy/tmpfiles/severino-hq.conf`: the controller's ACME state, and in `seal/` the controller's sealing seed, its account's, mode 0400, lent to a pass read-only ([Secrets](Secrets.md#sealing-to-the-controller)) | the controller, `hq-host controller` and `hq-host release` |
| `/srv/severino-hq/backups/` | the encrypted archives, root's, mode 0700; each archive mode 0640 with the web group, the newest lent read-only to an applying pass for its off-site copy ([Backup](Backup.md#the-off-site-copy)) | `deploy/tmpfiles/severino-hq.conf`, `hq-host backup` |
| `/var/lib/severino-hq/seal/public.key` | root's copy of the sealing key's public half, bound read-only into the web container | `hq-host controller` and `hq-host release` |
| docker volumes `severino-hq_severino_{data,media,exports,bridge}` | the database, uploads, exports and the bridge socket | HQ |
| `/var/log/severino-hq/` | output a deploy keeps off the public log, `setup.log` and `put-back.log`: the last setup, and the last one that put a host back after it failed, `extensions.log`: which extensions a refused deploy would have dropped, and `renovate.log`: every dependency run's own output | `hq-host` |

### hq-host

`hq-host` (`controller/cmd/hq-host`) is the host's side of HQ. It runs as root,
from the tree, and every unit and the deploy call it. Its commands are declared
in one table there, which its usage and argument checks are read from; run with
no argument, it prints them. A test holds the first column here to it.

| Command | Does |
| :--- | :--- |
| `run-web` | runs the web container (`severino-hq-web.service`); waits for the rendered environment, hands the container HQ's port once it is healthy, and then notifies systemd. On a Docker with `"live-restore": true`, a restart of Docker leaves HQ running: the unit wants `docker.service` rather than requiring it, and `run-web` follows the container again. A request body or an upload spools to the container's own `/spool` volume (its `TMPDIR`), which is removed with the container and backed up by nothing |
| `controller`, `controller --apply`, `controller --glance`, `controller --events` | one controller pass: ask every connection whether it answers, claim and apply queued work (`--apply`), or (`--glance`) read only the dashboard panels HQ is waiting on, or (`--events`) hold the inbound-events Worker's socket until stopped. The listener's container is given what a glance's is, but of the connections only the `cloudflare_events` one; with none configured it starts nothing. A glance's container is given the Portainer and SSH connections from the connections document and their identities, the host's roots, the bridge and the registry of runs, and nothing else a controller pass is given. It gets no certificate state, unit socket, host reading or out directory. A pass is told which of the host's grants are due, and an applying pass may leave a hand-off for each, and for a due dependency run, in its own out directory. Root opens each one without following links and validates it against its grant (each owner's repositories by GitHub's naming rules, a token that expires within the hour, no other key). It moves a dependency run's hand-off to `/run/severino-hq-renovate/` and writes a host grant's token to the grant's path ([Tokens on the host](#tokens-on-the-host)), or logs and drops the hand-off |
| `renovate` | runs the spooled handoff: Renovate once per owner, in a container with no capability, a read-only root, caps on its memory and processes, no host path to read but `deploy/renovate/config.json`, and the token in an environment file; it first pulls the pinned image where the host lacks it, and records each owner's outcome for the next pass. The container reaches public IPv4 addresses and nothing else: not the host, the LAN, the tailnet, link-local, multicast or another container. It runs on its own bridge, `severino-hq-renovate` (10.231.0.0/24, interface `hq-renovate0`, no IPv6), made if absent and refused unless it is exactly that, with public resolvers. Before each run root loads the nftables table `inet severino_hq_renovate` (`controller/host/egress.go`) in one transaction. The table drops everything the bridge sends to a private, reserved or IPv6 destination and everything it sends to the host itself. A run that cannot load the table never starts |
| `automation` | runs the automation worker until no run is queued, when `host.json` has an `automation` entry, and otherwise says so and exits 0. It runs only the image the release pins (`AutomationImage` in `controller/host/layout.go`), which the deploy verified and pulled, with `--pull never`, and refuses when the host does not hold it. It copies into a run directory on the renderer's tmpfs the runner-role SSH connections whose host is an IPv4 address, with their identities and pinned host keys. The grant's token goes beside them, kept current while the worker runs. It names each runner connection it leaves out. It lends the worker its own bridge socket's volume, never the controller's, and refuses to start it unless the journal is a `noexec` mount. Root loads the egress table `inet severino_hq_automation` (`controller/host/egress.go`) before the container starts, and removes the container at `AutomationBound`. What the container is given, and why: [The automation worker on the host](Architecture.md#the-automation-worker-on-the-host) |
| `deploy IMAGE` | refuses the runner without GitHub's word that an approved run asks ([A deploy](#a-deploy)), verifies the signature, pulls, refuses an image that drops an extension production runs or that nobody named and is older than the one running ([What a host installs](Security.md#what-a-host-installs)), and hands over to the image's own `hq-host release` |
| `rehearse IMAGE` | verifies the signature and pulls as `deploy` does, with the worker image the release pins, then rehearses the release and changes nothing live ([A rehearsal before approval](#a-rehearsal-before-approval)). Its verdict is all of its standard output |
| `release --stage DIR IMAGE`, `release --forward --stage DIR IMAGE` | with `--forward`, which `deploy` passes where no person named the image, first refuses one built before the release running then. It verifies the worker image the release pins against the compose workflow's identity and pulls it, before anything live is held. A pin that is not the source's signed runner image refuses the release. Then it syncs the tree, applies the setup's `web` tag (the web unit, the credential mount, the renderer and every drop-in), restarts HQ on the image ([A deploy](#a-deploy), step 8) and applies the whole setup. Any failure rolls back, the database too when the release migrated it. Once the release stands it starts `severino-hq-script-drift.service` and does not wait for it. Drift is the host's, so it fails that unit and not the deploy: HQ raises it as any failed unit, and `journalctl -u severino-hq-script-drift.service` there names it |
| `replace IMAGE` | release's second half, from step 7: switches HQ to IMAGE, a digest-pinned image the host already holds, or rolls back, verifying and rehearsing nothing. The boot drill's; the runner's sudo rule does not reach it |
| `install IMAGE`, `install --address ADDRESS IMAGE`, `install --address ADDRESS --network NETWORK IMAGE`, `install --restore ARCHIVE IMAGE` | makes this a host that runs IMAGE ([Install](Install.md)): checks everything HQ needs of the machine and names all it lacks together, verifies and pulls IMAGE, writes `host.json` with HQ's address, makes HQ's keys, records the release and installs it, then has Tailscale serve HQ to the tailnet and asks for HQ's first operator. `--address` names where a proxy of your own on this host serves HQ, and leaves Tailscale's serve alone, and `--network` whose devices HQ answers there, which it asks for where it is left out ([Without Tailscale](Install-Without-Tailscale.md)). With no terminal it reads the operator's name and password from stdin, a line each. `--restore` gives a new server HQ as a decrypted archive holds it, in place of a first operator ([Backup](Backup.md#restore)). Run again it changes nothing. On a host that runs another release it is `deploy IMAGE`, refused where IMAGE was built before that release ([`controller/host/newhost.go`](../controller/host/newhost.go)) |
| `install`, `install --config FILE`, `install --network NETWORK`, `install --check` | installs root's verifier, verifies and pulls the runner image the tree pins, and applies the host's setup in it ([Host setup](#host-setup)); it ends with HQ serving on what `host.json` says, restarted where it was started on something else, and a failed run puts every unit file back, and `host.json`; one that was cut off is finished by the same command. `--config` first makes `FILE` `host.json`, once this release reads it ([A new host](#a-new-host)), and refuses a setting the 1Password item gives HQ already. `--network` adds NETWORK to `SEVERINO_TRUSTED_NETWORKS` there, beside the networks HQ answers already, and refuses one with an address that is not private. `--check` prints what an apply would change and changes nothing |
| `setup RUNNER`, `setup --vars`, `setup --tls` | install's second half: applies the tree's setup in RUNNER, a digest-pinned image the host already holds, verifying nothing. The runner's sudo rule does not reach it. `setup --vars` prints the variables it applies the playbook with, which the playbook's Molecule scenarios apply it with. `setup --tls` applies only the playbook's `tls` tag, in the runner the tree pins, and restarts the events Worker on a certificate it issues (`severino-hq-workerd-tls.timer`) |
| `connect PROVIDER [NAME=VALUE...]`, `connect` | on a host with no `connect` in host.json, has HQ use a credential of PROVIDER's: asks for it with no echo, or reads it from stdin, has the provider try it, and keeps it encrypted in `/etc/severino-hq/secrets`. `connect` alone prints what the host keeps and fails naming a file that does not open |
| `disconnect NAME` | removes the connection NAME the host keeps. Its credential works at the provider until it is revoked there |
| `sync IMAGE` | replaces the tree with the image's, refusing a unit that names a path the tree lacks |
| `verify` | reports where the host differs from its release: the tree, each file the setup would change (a check run of it), and the Actions runner's sudo rules. It holds them to one runner unit, run as the account `host.json` names, with its NOPASSWD rule for `hq-host deploy *` and `hq-host rehearse *`, no unrestricted rule, and no command `sudo -l` lists that HQ does not render. A failure names the command and the grep that finds its file. Root alone can list another account's rules, so the rules are checked here (`severino-hq-script-drift.timer`, daily) |
| `backup` | snapshots and archives HQ's volumes, where docker says they are, with no network; the next applying controller pass copies the archive off-site ([Backup](Backup.md)) |
| `backup --key` | sets the nightly backup up: makes the key that opens its archives, prints it once, names its recipient to the unit and makes the first archive ([Backup](Backup.md#enabling-it)) |
| `restore ARCHIVE` | puts HQ back as a decrypted archive, or the directory it was extracted to, holds it, or changes nothing and says why ([Backup](Backup.md#restore)) |
| `unit --serve` | answers one request on the unit socket: stops, starts or restarts the systemd unit a container names in its `severino-hq.unit` label, once that unit's own start commands are found to run the container ([Architecture](Architecture.md#a-container-its-unit-runs)); or starts, restarts, clears or enables a unit the installed release ships, unless a deploy holds the deploy lock ([Architecture](Architecture.md#hqs-own-units)) |
| `check` | says whether HQ here is well, as any account and read-only: it answers its health check, the renderer's last run did not fail, HQ reaches Pocket ID where it signs people in, and the host is its release. It is also the host's half of `mise run check --release`. It runs `verify`, and with it the runner's sudo rules (or, where sudo asks for a password, the drift unit's run since the release was installed). It checks free disk, and that the program a sudo rule names is root's alone. Where sudo lets it read nftables, it checks that a loaded Renovate egress table is the one `hq-host` renders (an absent one waits for the next run, which loads it). `mise run check:host`, which `check --release` runs, builds it from HEAD for the host's platform and runs it from a temporary directory over SSH on `SEVERINO_HQ_DEPLOY_HOST`, so the release being checked is the one checking. Exits 0 ready, 1 a fault, 3 unverified |
| `events` | tells HQ of each container change and each start job systemd ends on the host (`severino-hq-events.service`, [Security](Security.md#the-worker-on-hqs-host)) |
| `sign --provision CLIENT`, `sign --renew CLIENT`, `sign --serve CLIENT`, `sign --probe CLIENT` | makes (`--provision`), replaces (`--renew`) and serves (`--serve`) a client's key in the host's TPM, and proves the TPM still signs (`--probe`) ([TPM](Security.md#tpm)) |
| `rehearse-units IMAGE` | a release's accounts and directories made, then each program a unit of IMAGE runs started once in that unit's sandbox, a deploy's step 5 and its `sandbox` check alone; CI runs it on a host first set up and on an upgraded one |
| `dry-run` | reads what a pass reads of the host, as the rehearsal runs it in each unit's sandbox |
| `verified DIR` | prints each unit path install verifies for DIR, the list `lint:units` checks |
| `drill --name NAME --data VOLUME --run-dir DIR --app-env FILE web IMAGE`, `drill --name NAME --data VOLUME --run-dir DIR --app-env FILE release IMAGE [COMMAND...]` | prints the docker arguments of the web or its release phase on a copy, which the image check and the upgrade drill run an image through |

### Host setup

The host's setup is one Ansible playbook the tree carries,
[`deploy/ansible/host.yml`](../deploy/ansible/host.yml), run by the
`ansible-playbook` of the runner image the release pins
(`AutomationImage`, which the image build writes), which a deploy and `hq-host install` verify
against the compose workflow's identity before they pull it. It installs the
release's units and tmpfiles rule and the events Worker's runtime and keys, makes HQ's signing key where the host has none, renders the drop-ins and the
runner's sudo rule `host.json` decides, none of either on a host that names
no Connect and has no runner (the rule passes the host's `visudo` first), makes the
signer's accounts and groups (`deploy/sysusers/severino-hq.conf`, read in
place) and the directories the units write, starts the renderer and HQ, preflights the
controller, issues the events Worker's certificate for its senders (`tls.yml`, the `tls` tag),
and enables and starts every unit that
installs. `controller/host/setup.go` states its security properties.

- **An apply** runs in a privileged container with the host's PID namespace,
  no network and a read-only root. Each module reaches the host through
  `community.docker.nsenter` and runs on the host's own `python3`,
  `systemctl` and `visudo`. The events Worker's runtime alone is copied by the
  container itself, into the directory it is lent to write. Its output goes to
  `/var/log/severino-hq/setup.log`, or `put-back.log` where it puts the host
  back after one that failed, since a drop-in names the vault, and ends with the seconds each task took, slowest first (`ansible.posix.profile_tasks`).
- **What is in place already is never copied.** One read of the tree's units and
  the host's (`ansible.builtin.find`, with each file's checksum, owner and mode)
  says which directory, file or rendered drop-in differs, and only those are
  written, each named on its own, in an apply and in a check alike.
- **A check** (`SetupDrift`, which `hq-host install --check` and verify read)
  runs with no capability, no network and a read-only root, lent only the tree
  and the directories the playbook writes, read-only at their own paths. It
  reports each file an apply would change: drift on a host the playbook set
  up. Check mode cannot rehearse an apply, since a task conditioned on what an
  earlier one did is skipped or fails, so no deploy step checks a release's
  setup before applying it.
- **host.json** is validated by `hq-host` and reaches the playbook in a file of
  root's, read through a lookup: Ansible never renders a template in a
  lookup's text, so a value is written as it is.

Its Molecule scenario (`deploy/ansible/molecule`, run by
`image:verify:playbook` on CI's own systemd) proves each release's playbook
before it can deploy, since Deploy takes only a release whose CI passed. It
runs on two hosts: one that never ran HQ, whose `host.json` holds its address
alone, and, while a release is live, one
first set up with the release production runs, through that release's own
`hq-host setup`, with a template unit, an instance of it, a path and a timer
that release shipped and this one does not. On each it stages the release
(its image, `hq-host`, tree and `host.json`); on the upgraded host it
requires `install --check` to name each drop-in directory the host lacks. It
sets the host up as a deploy does (`hq-host setup` through the runner image
and nsenter), applies the playbook again and requires that to change nothing
(Molecule's idempotence step), then requires its units running, its deploy
rule installed, every unit an earlier release shipped and this one does not
stopped, disabled and removed, and verify to name a unit edited after it and
no other change the setup would make. The events Worker's runtime, changed
alone, must restart the Worker. The upgraded host's `host.json` names a senders'
address, where a sender trusting the published CA alone is answered over
HTTPS, plain HTTP is not, and a certificate a day from its end is issued
again by the renewal unit and served. An upgrade keeps the Worker's keys, and
the host then goes back to the release before, by that release's own `hq-host`,
and its Worker answers a sender.

### Units

The setup installs every unit and drop-in under `deploy/systemd`, found by
walking the directory (`controller/host/units.go`), and enables and starts
every timer, path and unit with an `[Install]` section, and each instance a
shipped drop-in wants. What starts a
controller pass (a timer or path whose unit is the controller's) starts last,
once the rest is up, since a pass reads every unit's state. Adding a unit is
adding its file. A unit a release no longer ships is stopped, disabled and removed. A
drop-in the host adds beside a shipped one is the host's, and `verify` does not
compare it. A drop-in directory named for a prefix of HQ's unit names
(`severino-hq-.service.d` and the like) reaches every unit with that prefix, so
it is the release's alone: a drop-in there the release does not ship is
removed, and so is such a directory it ships nothing in.

A service reads its definition and its files once, when it starts, so every
whole setup and every renewal end by restarting each running service of the
release whose start changed (`controller/host/restart.go`): its installed unit
and drop-ins, each file its `LoadCredential=` and `EnvironmentFile=` name, and
each path its `X-Restart-Triggers=` names, in `[Unit]` as NixOS's restart
triggers are. The
digest of what each was last started on is kept under
`/var/lib/severino-hq/started`. A oneshot reads what it needs at each run, and
every release moves the web to its own definition, so neither is restarted there. A unit
that reads a file of the tree at its start, or runs a program the setup
replaces, names it as its trigger.

| Unit | Runs |
| :--- | :--- |
| `severino-hq-web.socket` | HQ's port, held from boot to shutdown and handed to the web unit. A request that comes while HQ is stopped starts it, so to keep HQ stopped, stop this unit, which stops the web unit too |
| `severino-hq-web.service` | the web container; the only thing that starts it. Once HQ is ready, a health poll that reads unhealthy stops it and fails the unit, which restarts it, and a supervisor or health read that hangs for 90 seconds misses the watchdog (`WatchdogSec=`), which does the same |
| `severino-hq-secrets.service` / `.timer` | `hq-secrets`, hourly ([Secrets](Secrets.md)) |
| `severino-hq-connect-api.service`, `severino-hq-connect-sync.service` | 1Password Connect's two containers, started by the renderer alone, where `host.json` has HQ run it ([Secrets](Secrets.md#setting-up-1password-connect)) |
| `severino-hq-controller.service` / `.timer` | `hq-host controller --apply`, when HQ rings the doorbell (work queued or a pass due), else 15 minutes after each run ends. It starts the pass's container only when a grant's token is due or `hq-controller pass-due` in the web container says a pass is (`cadence.pass_due`), or when HQ cannot say; that ask counts as the controller arriving. A pass under way hears a ring through the doorbell's directory, lent read-only, claims the work at once beside its sweep, and starts no more of the clock's reads; the ring still stands when it ends, so the path unit starts the next pass, which reads what was asked for |
| `severino-hq-glance.service` | `hq-host controller --glance`, the only pass that reads a dashboard panel, beside any controller pass, when HQ creates the glance doorbell (a Refresh press, or a page opening on a due reading). The pass removes the doorbell before it reads; one created while it reads still stands when it ends, and the path unit starts it again. It reads while HQ is still waiting on a panel, up to three times, and never counts as the controller arriving |
| `severino-hq-listener.service` | `hq-host controller --events`, which runs `hq-controller listen`, resident: it holds the inbound-events Worker's socket open, outbound, and posts what it hears to the events bridge. It stops and starts with the web unit (`PartOf=`) and restarts where that goes over to another release, so it runs the image HQ runs, and is started again five seconds after it fails. With no events connection it idles until stopped, holding nothing. The secrets render restarts it when it puts a changed connections document in place ([Secrets](Secrets.md)) |
| `severino-hq-events.service` | `hq-host events`, resident: it reads Docker's event stream for a container on this machine that dies, starts, changes health, runs out of memory or is removed, and systemd's `JobRemoved` for a job of any unit that ended (done, failed, timed out or canceled) and its `StartupFinished` once the machine has started, and hands each burst to `hq-controller events` in the web container, which makes the container or unit readings due, and after a start whether a restart still waits. A unit's job is told only where it went wrong, once however often it repeats, or where one that went wrong ends done, which counts a unit that had failed as the reading began (`ListUnitsByPatterns`) or failed or was cleared with no job of its own (its `PropertiesChanged`), and each done job of a timer, path, socket or mount HQ ships, which works only while active. A unit HQ ships that was up while a controller pass ran, which HQ may hold running, is told once as it ends, whether a job ended it, and only once no pass is under way, since that pass read the units before the end; a dependency run and a key's probe are told each time. A job of a unit HQ does not ship that was canceled, or that ended done with nothing wrong before it, is not told: a login session's and another program's timed run are such. A job of HQ's own pass or run (the controller, the glance and the automation worker) is told only when it did not end done, as its own event, which HQ stores and asks no read for: the read would ring the controller, and a pass that failed would ask the next. Each time it begins reading it tells HQ it reconnected, so HQ reads again all its events make due, a start of the machine it began after included. It restarts with the web unit (`PartOf=`) and where that goes over to another release, so it runs the release's `hq-host` |
| `severino-hq-renovate.service` / `.path` | `hq-host renovate`, when a handoff reaches the spool |
| `severino-hq-ring@.path` | starts `severino-hq-<name>.service` when HQ creates `/run/severino-hq/<name>-doorbell`, one instance for each service HQ rings (the controller, the glance and the automation worker), which `paths.target.d/severino-hq-ring.conf` wants, so systemd starts each at boot and an install starts each |
| `severino-hq-automation.service` / `.timer` | `hq-host automation`, when HQ creates the automation doorbell (a run or a scan queued), at each setup on a host with an `automation` entry, else 15 minutes after each worker ends. The worker removes the doorbell before it claims; one created while it works still stands when it ends, and the path unit starts it again. It first asks `hq-controller waiting` in the web container which profiles HQ holds a queued run or scan for, and starts only those profiles' containers, none when nothing is queued, or every one when HQ cannot say |
| `var-lib-severino\x2dhq-automation.mount` | the worker's journal over itself, `noexec`, `nosuid`, `nodev`, from the machine's start with its other local filesystems, before any pass reads the units; the worker's unit requires it (`RequiresMountsFor`) |
| `severino-hq-backup.service` / `.timer` | `hq-host backup`, nightly once it is set up ([Backup](Backup.md)) |
| `severino-hq-script-drift.service` / `.timer` | `hq-host verify`, daily |
| `severino-hq-workerd.socket` / `.service` | the inbound-events Worker in workerd for the senders on this host, on the sockets systemd binds: the listener's, and the senders' HTTPS ([The Worker on HQ's host](Security.md#the-worker-on-hqs-host)) |
| `severino-hq-workerd-tls.service` / `.timer` | `hq-host setup --tls`, daily: issues the senders' certificate again with three of its nine days left, and the Worker is restarted on it |
| `severino-hq-unit.socket` / `severino-hq-unit@.service` | `hq-host unit --serve`, one instance per connection from the controller |
| `severino-hq-sign-web.socket` / `severino-hq-sign-controller.socket` and their `@.service` | `hq-host sign --serve web` or `controller`, as that client's signer account, one instance per request from that client's container, whose group alone may connect ([TPM](Security.md#tpm)) |
| `severino-hq-sign-probe@.service` | `hq-host sign --probe web` or `controller`, as that client's signer account, at boot and on each install, which `multi-user.target.d/severino-hq-sign-probe.conf` wants: where a signer is named, it proves the TPM still signs and loads that client's key without making or changing one, and fails, naming the fix, when the host has no TPM, the account may not open it, the key directory is out of its reach, or the key is not provisioned (exit 4, which an install names as its next step and does not fail on); it tells a host with a TPM whose keys are in files so (exit 3, a success). It leaves one line as its status, which `hq-host check` prints, and the check fails on a run that failed or none since the release was installed |
| `severino-hq-sign-probe@.path` | starts that client's probe when its key directory changes, so a `--provision` or `--renew` is proved at once; `paths.target.d/severino-hq-sign-probe.conf` wants one for each client |

A unit that fails is reported to HQ by `severino-hq-events.service`, with no
wiring of its own: systemd's `JobRemoved` names every unit's job that ended,
and one that keeps failing is told once,
so a unit added to the directory is heard once installed.

Every service runs in one sandbox,
`deploy/systemd/severino-hq-.service.d/20-sandbox.conf`, which reaches each by
the same name rule. It is root with no capability and no way to gain one, a
read-only system, a private network namespace, Unix sockets only and a system
call allow list. A unit that needs more widens it in its own
`30-sandbox.conf`, which says why:

| Unit | Widened to |
| :--- | :--- |
| controller | host network and netlink for its nftables reading (`CAP_NET_ADMIN`); the web account's files (`CAP_CHOWN`, `CAP_DAC_OVERRIDE`) |
| glance | the same files, with no network |
| listener | host network and netlink to load its container's egress table (`CAP_NET_ADMIN`); the same files |
| renovate | host network and netlink to load the egress table (`CAP_NET_ADMIN`) |
| automation | host network and netlink to load the egress table (`CAP_NET_ADMIN`); the run directory and the doorbell, the web account's (`CAP_CHOWN`, `CAP_DAC_OVERRIDE`) |
| backup | the volumes (`CAP_DAC_OVERRIDE`) and the archive's group (`CAP_CHOWN`) |
| secrets | IPv4 loopback for Connect (`CAP_CHOWN`, `CAP_FOWNER`, `CAP_DAC_OVERRIDE`) |
| script-drift | sudo-rs, with no-new-privileges off |
| workerd | memory V8 writes and then runs, and the connections it accepts on the sockets systemd bound, still with no network of its own |
| each signer (`severino-hq-sign-.service.d/30-tpm.conf`) | the TPM's resource manager, `/dev/tpmrm0`, as its signer account, with no capability |

`lint:units` runs `systemd-analyze verify` over the units an install verifies
(`hq-host verified`), beside the runner's own systemd units, and scores each
service with `systemd-analyze security --offline` over this directory,
failing one above the bar `mise-tasks/lint/units` gives it. An install and a deploy put every drop-in in place with the first unit
they install.

### Reading one dashboard refresh

A glance pass logs a line for each stage it reads (the whole glance, each
panel, each machine and each Portainer environment) and each provider call,
with how long it took:

| Event | Fields |
| :--- | :--- |
| `controller.glance.stage` | `step` (`glance`, `infrastructure`, `weather`, `machine KEY`, `environment NAME`), `duration_ms`, and `failure`, the error's type, when it failed |
| `controller.glance.call` | `step` (the provider call: `host reading`, `environment list`, each container sample), `duration_ms`, `failure` |
| `controller.glance.failed` | `panel`; a panel whose reading failed, which HQ shows as a note and keeps its last good reading for |

One refresh's timeline is one run of the glance unit, oldest line first:

```sh
journalctl -u severino-hq-glance.service -o short-precise --since -10min
```

A run's lines sit between systemd's `Starting` and `Finished` (or `Failed`)
lines for the unit; `grep controller.glance.stage` keeps the stages, and the
`step=glance` stage is the whole reading.

## A deploy

The Deploy job pipes the registry token and GitHub's statement of which run it
is to `sudo /usr/local/lib/severino-hq/deploy/bin/hq-host deploy IMAGE`. That
and `hq-host rehearse IMAGE` are all the runner may run as root. The runner
checks nothing itself and keeps no checkout or credential: root does not trust
it, so a check there would protect nothing.

Any branch's workflow can name the runner, so root holds the approval too
(`controller/host/approval.go`). Before anything else, a deploy the runner
asks for must bring an OIDC token that GitHub signed, in its time, for this
image's full reference, naming `deploy.yml` on this repository's `main`. Root
then reads GitHub's record of who approved the run that token names
([Get the review history for a workflow run](https://docs.github.com/en/rest/actions/workflow-runs#get-the-review-history-for-a-workflow-run)),
and deploys only where a person (a GitHub `User`, never an app or a workflow's
token) approved it for `production` and nobody rejected it. So a `deploy.yml`
that lost its Approve job deploys nothing. Both reads are of
`token.actions.githubusercontent.com` and `api.github.com`, which the host must
reach, and need no token while the repository is public; GitHub answers 60 such
reads an hour for an address. Without the statement or the approval, or where
GitHub does not answer, the deploy is refused in one line that says why, and
production is not touched.

A person deploys by hand with `sudo hq-host deploy IMAGE`, and brings no statement:
root, or `sudo` from any account but the runner's. That is `runner.user` in
`host.json`. Where it names none, a person at a terminal may be any account but
the one systemd runs an Actions runner as, and nobody where systemd gives that
account no name. Anything unattended is then taken for the runner.

`hq-host deploy` then:

1. Refuses anything but a digest-pinned reference to one of the source's two
   images, and verifies its signature as root, against the Compose workflow on `main` and
   the run that called it (`Source.Signed` in `controller/host/deploy.go`, the
   one copy of that identity). The certificate of a reusable workflow names the
   file and the ref it was called at, whoever called it, so root also asks for
   this repository's own run of `main`.
2. Reads the extensions the running release carries, from the lock in its
   image (pulled again by digest if the host no longer has it).
3. Removes HQ's own old images: of the release, the automation worker and
   Renovate, each one no container uses, except the image being deployed with the
   worker's it pins, and those the running release pins, so a deploy that fails later leaves them to
   run on. What a rehearsal or a failed deploy pulled goes here too. Another
   app's images are never removed, so on a disk they fill the deploy is refused
   until some are. Then it checks free space, pulls, and refuses the image if
   it drops an extension the running release carries that its composition does
   not declare retired ([Extensions](Plugins.md#composition)). The public log
   says how many; `/var/log/severino-hq/extensions.log` says which. Where no
   person named the image, it also refuses one built before the running one.
4. Copies the image's own `hq-host` out, so every step after the pull is the
   new release's code.
5. Makes the accounts and groups the release's sysusers rule declares, and
   each path of its tmpfiles rule the host does not have yet, from the
   image's tree staged under `/run`, as a package's pre-install step makes
   its users before its files (`preinstall` in `controller/host/preinstall.go`).
   Both only add: an account that exists is kept as it is, and so is every
   path the live release holds, mode and owner included, until step 9's
   setup. They stay after a refusal or a rollback, unused by the release
   that runs.
6. Goes on from [the rehearsal before the approval](#a-rehearsal-before-approval),
   and checks only what needs the release's own code on the host (`confirm` in
   `controller/host/rehearse.go`):
   - `env`: the release reads `host.json`; `host-config` is one it does not,
     such as one naming a field it no longer knows.
   - `sandbox`: each service that runs a program of the image's tree (`hq-host`,
     `hq-secrets`) starts that program once with `dry-run`, through
     `systemd-run --wait`, in the sandbox the image's own unit and drop-ins
     give it, as its own account where it names one, and a template once as
     each instance the release's units want. A dry run makes the program's reads of the host (the mount
     table, the renderer's tmpfs, the port floor under `/proc/sys` and, as
     root, a unit from systemd on the system bus) and
     nothing else, so a path or a bus the sandbox hides, a system call it filters or a
     setting this systemd refuses fails the release here. The Molecule upgrade
     scenario runs steps 5 and this check alone (`hq-host rehearse-units`) on the
     host the release production runs set up.

   It first runs the whole rehearsal again, and says why, where root's record of
   the last one is not a pass of this very digest, is over a day old, or is
   older than the last release to go live. A check that fails refuses the
   release as not deployed, before anything below runs. The connections are
   asked by step 9's preflight.
7. Stops every active timer and path the tree ships and waits up to three
   minutes for a controller run or secret render already in flight.
8. Replaces the tree with the image's, applies the setup's `web` tag (the web
   unit, the credential mount, the renderer and every drop-in) and records the
   image. Then `severino-hq-web.service` is restarted: the old HQ stops, the
   release phase keeps the database and migrates it, and the web starts. A
   request that comes meanwhile waits on the socket systemd holds
   and is refused nowhere. The socket is itself restarted, and refuses for
   that moment, only by a release that changes its unit.

   The restart returns once HQ is healthy on the image, and fails where its release
   phase fails or runs out of time. The old HQ cuts a request or stream still
   open at its graceful bound (`GRACEFUL_SHUTDOWN_SECONDS` in
   `hq/config/serve.py`).
9. Applies the whole setup, which starts what step 7 stopped among every
   unit, and what starts a controller pass last: the controller preflight is
   the release's first pass against the new bridge.

A failure from step 7 on puts back the previous image, tree and unit files,
and HQ on them, restarted on the database the release phase found
([The pipeline](#the-pipeline)). It then applies the previous
tree's whole setup: it enables and starts every unit that release ships, those
the failed setup disabled and those stopped with HQ (`PartOf=`) among them,
retires each unit the failed release added, and starts what starts a controller
pass last. When HQ does
not come back, only what step 7 stopped is started again. A failure of that
rollback ends the deploy with a status of its own, so its deployment says
production's state is unknown.

### A rehearsal before approval

`hq-host rehearse IMAGE` verifies and pulls the release as a deploy does, and
the runner image it pins, then rehearses it on a copy of production's data,
driven by the installed program (`Rehearsal` in `controller/host/rehearse.go`,
which states its security properties). Nothing live is held or changed, no
program of the release starts on the host, and no provider's credential is
lent. Each check is in its verdict by name:

- `env`: `host.json` reads.
- `copy`: the database is copied read-only, as HQ's account, in the idle IO
  class, into a scratch volume. Too little free space for it refuses the release.
- `migrate`: the image's release phase migrates the copy, as the live start runs
  it (`Web` in `controller/host/web.go`, with the rehearsal's differences as its
  `Copy`), within the same three minutes. It says `<state>,<seconds>`: `ok`,
  `failed`, or `timeout` with the stacks in the private log.
- `ready`, `socket`, `integrity`, `jobs`, `memory`: the image's web process boots
  on the migrated copy, has its bridge socket, finds the copy whole, runs
  scheduled work over the socket and is not killed for memory.
- `stored`: every stored value loads through the shape its column declares
  (`manage.py stored_json`, over each `StoredJSONField`), within two minutes:
  `<n>-refused`, or `failed` where it cannot say. The private log names each
  one's table, row, field and the shape's errors, never the value.
- `pages`: every page the navigation and the header list, drawn as the first
  operator on the copy (`manage.py page_costs`) within three minutes, answers
  200 or a redirect: `<n>-failed`, `unread` where the walk read none, or
  `no-operator`, which passes, on a copy with nobody to sign in as.
- `live`: the live web unit and container did not restart meanwhile.

A check that fails ends those that need it. Every container it runs (a `docker
exec` into one runs in its cgroup), and each setup's, takes Docker's least CPU
share, and each dry run and the runner's own unit `CPUWeight=1` and
`IOSchedulingClass=idle`, against the live container's default weight of 100
(`background` in `controller/host/deploy.go`): an idle host rehearses on whole
cores, and a busy live app keeps nearly all of them.

- **What the release's code reaches:** production's data volume, read-only,
  to make the copy; then the copy and the application environment. Each
  container has no network and a read-only root. All run as HQ's account with
  no capability but the one that gives that account the new volume.
- **Its output:** standard output is the verdict line, then the checks that
  failed, which the Deploy run's page words. Progress and a refusal
  before the rehearsal go to standard error. It exits 0 for a pass, and
  otherwise as [`deploy/outcomes.json`](../deploy/outcomes.json) says of a
  refused signature or a release not deployed.
- **Its record** is `/var/lib/severino-hq/rehearsal-pages.json`, root's alone:
  the release's commit and image, its result (`running` from its start, then
  `pass` or `fail`), each check, each page's status, queries, records and HTML
  bytes, and the web's memory once its first visits end. The deploy adds what
  step 6 checks. The verdict line is printed from it, and the next controller
  pass is given a copy, the `host.rehearsal` reading the deploy's Rehearsal step
  and the release's page show. A page that something kept from settling has no
  queries kept. No release is judged by the costs, since production's data moves
  between two: a page's cost is judged before its change merges, on fixed data
  (`mise run perf`, the page budgets). The running release's record stays beside
  it, so a release never approved costs it none of the figures HQ has yet to read.
- **Its log**, each step's output, is `/var/log/severino-hq/rehearsal.log`, and
  step 6's is `sandbox.log` there.
- **One at a time:** beside a deploy, or another rehearsal, it is refused. A
  deploy waits for the one under way.
- **Killed half way,** it leaves the web container on its copy (at the least
  CPU share), the copy's volumes and, under `/run`, its scratch directory and
  its registry credential, which GitHub ends with the job. The next rehearsal
  or deploy removes the containers, the volumes and the scratch directory, and
  a boot what is under `/run`. Killed or not, the image it pulled stays until
  the next deploy, which runs it or removes it.

### After a release

HQ keeps each release itself. `/hq/releases/` opens with DORA's delivery
measures over the last thirty days (`releases.delivery`), derived on read from
production's deployments: the releases that went live, the change fail rate
(the share of approved deploys whose check failed) and the median time from a
failed deploy to the next clean one. Change lead time waits on a commit time in
the deployment's payload. A strip of charts per testbed follows, then each
release by its commit's subject, with what moved since the release production
ran before it (units failing or recovered, server errors while it was live),
and whether it redeployed or retried a commit, and how its deploy ended: Live
for the one production runs, Replaced once a later deploy settled production.

A release's page opens with how it ended, when it deployed and what moved since
the release before; then its findings, its measures beside the previous
release's with the change between them, grouped by testbed, and the charts of
each testbed it was measured on, this release marked; then what each page cost
in its rehearsal, folded, or why its pages were not read; each server error
raised while it was live, once, with how often and since when and the release
that went live after it was last raised; and its commit, pull request, Deploy
run and extensions. Each error's page and row name the release production ran
when it failed. The server errors since a release went live are a finding. The rehearsal's verdict line in the
Deploy job's log says whether each check passed.

#### What a release keeps

Each of its deployments that ended, as GitHub's reading last held it: its
outcome, Deploy run, approver, image and pull request, one that never went
live included. The sweep that reads GitHub keeps it, and writes only what
changed, so a release's page and the delivery measures say the same once
GitHub's reading no longer holds the deployment.

Beside them, a snapshot of what HQ read of itself: a header (when its release
went live, its failed units, the extensions composed,
why no page was read) and a flat list of measurements, each `{measure,
subject, value, unit, testbed}`, the shape continuous-benchmarking stores keep
(Bencher's, github-action-benchmark's), so the history outlives the releases
GitHub's reading holds. Every measure is declared once in
`release_measures.MEASURES`, named as OpenTelemetry's semantic conventions
name it where they have one (`container.memory.usage`) and under `hq.` where
they do not, with its unit in UCUM. A testbed is where a figure was taken, and
two testbeds never meet on one axis or in one verdict:

| Testbed | Its measures, read from |
| --- | --- |
| `rehearsal` | each page's queries, repeated queries, rows, HTML and row HTML, from the walk (`page_costs`); the pages walked; the container's anonymous memory and file cache once its first visits end, and its peak after the walk, from its cgroup's `memory.stat` and `memory.peak` by `docker exec`; its time to ready, from `State.StartedAt` to its first ready answer, asked every quarter second, and the CPU it had used by then, from `cpu.stat`, which tells a start that does more from a busy host |
| `production` | its container's memory and CPU since it started, from the runtime reading; the CPU of each background pass and how many ran in the last hour, as HQ counted them (`passes`); its peak, from HQ's own cgroup's `memory.peak`; each timed unit's last run, from the `host.unit` reading; for a release before HQ measured its own that went live, what the Mac's report read of production |
| `mac-showcase` | the Mac's report of a release before HQ measured its own, on the showcase seed |

A release's rehearsal is that of the image production runs, kept by the first
sweep that holds its ended record, whether or not HQ's container can be read,
so a commit deployed again keeps its newest deployment's. Its production
figures are taken by the first sweep after its container has run an hour
(`release_measures.SETTLE`): a peak and CPU since start grow with uptime, so
every release's are taken at the same one.

The cgroup files are the kernel's (Documentation/admin-guide/cgroup-v2.rst):
the daemon runs each container in its own cgroup namespace
(`default-cgroupns-mode` is `private`), so `/sys/fs/cgroup` inside it is
the container's cgroup, and Docker's stats carry no peak on cgroup v2. The
peak includes the page cache the container touched and the
walk's own process, which draws every page; the migrations ran in the release
phase's container before it.

Only a `judged` measure raises a finding or moves a verdict, and only between
two releases HQ rehearsed. Queries are exact and compared so. Bytes are held
to 10%: a page's bytes on a fixed seed repeat within a quarter of a percent,
but the rehearsal draws production's data, which grows between releases.
Memory, CPU and time move with load, so they are shown and never judged. A
change is worked from the two figures as the page writes them, and is empty
where they read alike.

#### The trend

Each chart's steps are the releases that kept its measure, named by commit, in
the order they went live, and a rule marks each change in the pages walked,
since the totals step with the page set rather than the code. A measure of a
page is drawn as every page summed.

### The bridge

The controller reaches HQ over a Unix socket the web container serves
(`/run/hq-bridge/bridge.sock`, in the `severino_bridge` volume), and the
automation worker over one of its own
(`/run/hq-automation-bridge/bridge.sock`, in the `severino_automation_bridge`
volume), which serves its claim, renewal and report alone, and the host's
ask of which profiles have queued work (`hq-controller waiting`). The listener and
`hq-controller events` reach it over a third
(`/run/hq-events-bridge/bridge.sock`, in the `severino_events_bridge`
volume), which takes events and names the last one HQ took. Each socket
exists once the web process starts and is gone while the container is
replaced; a pass in that gap fails with the reason and the next one runs. Each
volume takes its owner and mode from the image, and HQ refuses to start if a
directory is not its account's alone. The design is in
[Architecture](Architecture.md#infrastructure-control-plane).

## A new host

[Install](Install.md) brings up a new host.
The playbook's Molecule scenario does the setup past its signature checks,
and `tools/pipeline/host-boot-drill.sh` the web unit's part, and a controller
pass's reading of the host's units, on the host it set up, on every image CI
builds.

Every later change arrives through Deploy, which sets the host up again from
`host.json`. A change to it between releases is installed with
`hq-host install --config FILE`, which the release on the host reads before
it replaces the live file, as `visudo` does: every reader of `host.json`
(each sign-in's signer, a controller pass, the web's start) is that
release's `hq-host`, so a field only a later release knows is refused there
and written once that release is deployed.

## Configuration

Every setting is a value in [`hq/config/settings.py`](../hq/config/settings.py).
The environment carries only what differs per installation or is secret, and
these are all the variables HQ reads. An installer sets the *installer* rows
under `settings` in `host.json`, each value text, in a copy that
`sudo hq-host install --config FILE` checks, installs and restarts HQ on:

```json
{
  "address": "https://hq.example.com",
  "settings": {"SEVERINO_SITE_NAME": "Example HQ"}
}
```

A name outside those rows is refused, and no secret is among them. The image, the composition and `hq-host run-web` set the *platform* rows; the
*development* rows are for a checkout, its gates and CI. A secret marked `_FILE` may instead be read from the file
that variable names. `test_settings_env.py` holds this table to the code.

| Variable | Set by | Does |
| :--- | :--- | :--- |
| `SEVERINO_ADDRESS` | platform | where HQ is reached, from `address` in `host.json`: the hosts it answers, the origin it trusts, its name on pages, exports and MCP, and with https the secure cookies and the redirect of a request that did not arrive over HTTPS; unset, HQ answers its own machine alone |
| `DJANGO_SECRET_KEY`, `DJANGO_SECRET_KEY_FILE` | platform | signs sessions; HQ will not start without it. `hq-host` makes it on the host and names its file ([Security](Security.md#signing-key)), and a file named wins over a value |
| `DJANGO_DEBUG` | development | `1` turns on development's defaults |
| `DJANGO_TIME_ZONE` | installer | the time zone dates are shown in, such as `America/New_York`; the install writes the machine's own |
| `SEVERINO_SITE_NAME` | installer | the name in page titles and the header |
| `SEVERINO_TRUSTED_NETWORKS` | installer | who may reach HQ at all beside its own machine, as private CIDR ranges; Tailscale's by default. `hq-host install --network NETWORK` adds one |
| `SEVERINO_TRUSTED_PROXIES` | installer | the proxy's exact address, the only source whose `X-Forwarded-For` and `X-Forwarded-Proto` HQ believes; loopback by default |
| `SEVERINO_SEAL_PUBLIC_KEY`, `SEVERINO_SEAL_PUBLIC_KEY_FILE` | platform | the controller's public sealing key, which `hq-host run-web` binds from root's file ([Secrets](Secrets.md#sealing-to-the-controller)); seals the secrets an operator hands HQ; unset, HQ holds none |
| `SEVERINO_POSTURE` | installer | `advanced` lists each unmet security check in Notifications ([Security checks](Security-Checks.md)) |
| `SEVERINO_OIDC_ENABLED` | installer | `1` signs in through the identity provider and closes the password form |
| `SEVERINO_OIDC_ISSUER` | installer | the identity provider's issuer URL |
| `SEVERINO_OIDC_CLIENT_ID` | installer | HQ's client at the identity provider |
| `SEVERINO_OIDC_ROLE_GROUPS` | installer | the identity provider's groups whose members may sign in, each with the role it gives, comma-separated: `admins=operator,family=viewer`; a person in several holds the highest ([Security](Security.md#roles)) |
| `SEVERINO_CLIENT_KEY` | platform | what holds the key HQ's client signs in to the identity provider with ([Security](Security.md#sign-in-key)), which `hq-host run-web` sets from `signer` in `host.json` on every start: `file`, a key in HQ's own state, or `tpm:` and the host signer's socket; unset is `file` on a development server or in a sandboxed run, and anywhere else HQ does not start (`hq.E114`) |
| `SEVERINO_PASSWORD_LOGIN_ENABLED` | installer | break-glass: `1` reopens the password form beside SSO; follows `SEVERINO_OIDC_ENABLED` when unset |
| `SEVERINO_API_RESOURCE` | installer | the identity provider's API audience; empty disables the machine API and MCP |
| `SEVERINO_MCP_ALLOWED_NETWORKS` | installer | the networks MCP answers, to keep agents to fewer than people; those of `SEVERINO_TRUSTED_NETWORKS` by default |
| `SEVERINO_MCP_ALLOWED_ORIGINS` | installer | browser origins MCP accepts; none by default |
| `SEVERINO_FINDINGS_AUTO_REMEDY` | installer | `1` lets HQ queue a repair for a finding with nobody asking; the controller still claims and runs it |
| `SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS` | installer | `1` lets public DNS declarations reconcile |
| `HQ_CONTROLLER_ID` | installer | the installation a sweep files its findings under; the machine's name when unset |
| `CLOUDFLARE_D1_DATABASE_NAME` | installer | which D1 database is the contact inbox, when more than one holds the contact table |
| `SEVERINO_APP_ENV_PATH` | platform | the rendered application environment, which settings load into every process |
| `SEVERINO_DATABASE_PATH` | platform | the SQLite database; HQ will not start without it |
| `SEVERINO_MEDIA_ROOT` | platform | where uploads are kept |
| `SEVERINO_EXPORTS_ROOT` | platform | where exports are written |
| `DJANGO_STATIC_ROOT` | platform | the collected static tree, built into the image |
| `SEVERINO_DESIGN_GALLERY` | platform | the Design page and its page of each part's states, which the image build writes and names; a named file that is absent shows no gallery; unset, as in a checkout, the server draws each page from the catalog it runs on each request |
| `SEVERINO_HQ_SOURCE` | platform | the repository this build came from |
| `SEVERINO_HQ_REVISION` | platform | the commit this build is |
| `SEVERINO_HQ_PLUGINS` | platform | the installed extensions' manifests, as `package.module:PluginManifest` entries |
| `SEVERINO_HQ_PLUGIN_LOCK` | platform | the composition's signed lock of admitted extensions |
| `SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION` | platform | whether extensions must be admitted; on unless `DJANGO_DEBUG` when unset |
| `SEVERINO_BRIDGE_SOCKET` | platform | the Unix socket the controller bridge is served on; unset serves none |
| `SEVERINO_AUTOMATION_BRIDGE_SOCKET` | platform | the Unix socket the automation worker's bridge is served on, its claim, renewal and report alone; unset serves none |
| `SEVERINO_EVENTS_BRIDGE_SOCKET` | platform | the Unix socket the event readers' bridge is served on, the `events` action alone; unset serves none |
| `SEVERINO_TAILSCALED_SOCKET` | platform | tailscaled's local API socket, which places each agent call on the tailnet device that sent it. Set by `hq-host run-web` to `/var/run/tailscale/tailscaled.sock` on a host where tailscaled is enabled, which binds `/var/run/tailscale` read-only at the same path; a socket missing or unanswering there makes a call wait (503). Empty, the default, is a deployment with no tailnet: a call is placed on no device and the client is the finest unit |
| `SEVERINO_CONTROLLER_DOORBELL` | platform | the file HQ touches when it queues controller work |
| `SEVERINO_HANDED_LISTENER` | platform | the Unix socket the image's server waits on for the listener it serves HQ on, which only root may send and which must be a listening TCP socket; unset, the server binds `127.0.0.1:8000` itself. Either way it answers its HEALTHCHECK on `/run/hq-web/ready.sock` from the start |
| `SEVERINO_SCHEMA_SNAPSHOT` | platform | where the release phase (`manage.py release`) keeps a copy of the database before migrating it |
| `SEVERINO_LOG_LEVEL` | development | a standard Python log level; `INFO` by default. What the host program waits to read (`severino.host`) is said at any |
| `DJANGO_TEMPLATE_CACHE` | development | whether rendered templates are cached; on unless `DJANGO_DEBUG` |
| `DJANGO_WHITENOISE_AUTOREFRESH` | development | serves static files from the source trees, uncached; refused with `DJANGO_DEBUG` off in a deployment check |
| `HQ_DEV_PROFILE` | development | the development server's profile, `secure` for `dev:live` or `scratch` for `dev`; set by mise.toml |
| `HQ_DEV_ACCOUNT` | development | the scratch server's throwaway account, which its sign-in link signs in; set by mise.toml |
| `UVICORN_HOST` | platform | the address the server listens on, which places HQ's own machine; set by the image's server before it serves, and for a development server by its task; the scratch sign-in link is routed only on loopback |
| `UVICORN_PORT` | platform | the port the server listens on, which HQ's own path and the scratch sign-in link name; set by the image's server before it serves, and by `tools/dev/serve.py` once it has bound it |
| `HQ_DEV_SEED` | development | the data set the scratch database was seeded with; any but `empty` marks each page as example data; set by `hq/config/trial.py` |
| `HQ_WATCH_URL` | development | the HQ address `mise run watch` signs in to and streams from ([Watching a resource](Development.md#watching-a-resource)) |
| `HQ_WATCH_CLIENT` | development | the identity provider client `mise run watch` signs in as, a person's own device |
| `XDG_STATE_HOME` | development | where `mise run watch` keeps the device's tokens, under `hq-watch`; `~/.local/state` when unset |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | development | the OTLP/HTTP collector spans are sent to ([Tracing](Development.md#tracing)); unset, as in every image, nothing is traced |
| `SEVERINO_TEST_RUN` | development | a test run's own temporary directory, which it names to every process it starts as `TMPDIR` and removes when it ends; set by the process that starts the run, and a process started with it joins that run |
| `SEVERINO_SANDBOX` | development | `1` with no `SEVERINO_DATABASE_PATH`: a process makes a run folder of its own as a test run does, with a new empty database in it, named to every process it starts and removed when it ends; set by mise.toml's gate templates |
| `SEVERINO_TEST_DATABASE_PATH` | development | the suite's database file; in the run's own temporary directory by default |
| `MISE_TASK_NAME` | development | the task a browser run keeps its failure shots under, in `var/browser-failures/`, and a test run's ranking of its slowest classes is headed by; `test` when unset; set by mise |
| `GITHUB_STEP_SUMMARY` | development | the file a CI test run adds its ranking of its slowest classes to, as a table on the job's summary; set by GitHub Actions |
| `SEVERINO_TEST_MARKERS` | development | the directory a test run keeps the controller's doorbells in |
| `SEVERINO_TEST_BUILDS` | development | the directory a test run builds programs into |
| `SEVERINO_TEST_LEAK_LEDGER` | development | the file parallel test workers record leaked resources in |
| `HQ_TEST_STALL_SECONDS` | development | seconds a test process may go without progress before it prints what it is running, every stack and the browser's log, and fails that test; 300 when unset, `0` turns it off |
| `HQ_BROWSER_ENGINE` | development | the engine a run of browser tests draws in, installed as the run starts: `webkit` by default, or `chromium` |
| `HQ_BROWSER_FINDINGS` | development | the folder a share of CI's browser run writes its findings to, which the Browser verdict job reads; unset, the run fails on its own findings; set by CI |
| `HYPOTHESIS_PROFILE` | development | the Hypothesis profile every property runs under: `dev` by default, `ci` where Hypothesis detects CI, `search` for new examples each run, which the weekly Fuzz workflow sets |
| `HQ_HEAVY` | development | `github` leaves the longest test runs to GitHub; set in `mise.local.toml` on a small machine, and unset they run |
| `HQ_RUN_HEAVY` | development | `1` runs the longest tests even where `HQ_HEAVY` is `github`; set by `test --yes` and by `check` |
| `HQ_TEST_REPORTS` | development | the folder a gate names for a test run to write each failed test into, with its exception and traceback; set by `tools/gate/verdict.py` |
| `HQ_TEST_PROFILES` | development | the folder each test process writes one profile per test class into, for the report `mise run test --profile` prints; set by the test runner |

## Network exposure

systemd binds `127.0.0.1:8000` (`severino-hq-web.socket`) from boot to
shutdown, so port 8000 answers only loopback and no other process on the host
can bind it, a restart included. It hands the listening socket to `hq-host
run-web`, which accepts nothing on it: once the container is healthy, which it
asks as soon as the web's log says it serves (`serve.ready`), `run-web`
sends the socket to HQ's server through a directory that container alone is
given, and the server takes it only from root (`controller/host/port.go`). While
no web serves, a request waits in the kernel's queue for the next one. The
container is on the host's network: HQ reaches its identity provider as the
host does, and knows its machine by the host's addresses. A co-located reverse
proxy terminates TLS and forwards everything to it, the browser UI, `/api/mcp/` and
`/.well-known/oauth-protected-resource/api` alike. Its address is the only entry
in `SEVERINO_TRUSTED_PROXIES`, the one source whose forwarded address and
scheme HQ believes, so `/api/mcp/` sees the tailnet caller the proxy saw. MCP
clients connect to `/api/mcp/` at HQ's address. Limit host ingress for 443 to the tailnet interface and
loopback, and forward it from no router.

In the server's Caddyfile, HQ's site imports a snippet that answers 403 to
everything outside Tailscale's two ranges, `100.64.0.0/10` and
`fd7a:115c:a1e0::/48` (`reach.TAILNET`), and the server itself:

```caddyfile
(tailnet) {
	@outside not remote_ip 100.64.0.0/10 fd7a:115c:a1e0::/48 127.0.0.0/8 ::1
	respond @outside 403
}
```

HQ reads whom the route lets in from the configuration Caddy runs
(`controller/providers/caddy_admits.go`) and judges it against those two ranges
whatever `SEVERINO_TRUSTED_NETWORKS` holds. A route that refuses nobody reads as
"Every address allowed", one that lets in anything more as "Other sources
allowed", and a shape HQ cannot read as "Not read". The checklist is in
[Security](Security.md#production-checklist).

## Remote targets

The controller deploys certificates and sites to two kinds of receiver. Each
rejects every operation outside its allowlist. An administrator installs them;
a deploy cannot rewrite its own remote authorization.

- A server whose Caddy HQ manages runs `hq-edge`
  ([`controller/edge`](../controller/edge), which states what it trusts),
  installed root-owned as `/usr/local/sbin/severino-hq-edge-controller`. The
  controller's key there is forced to run it, and its account may sudo nothing
  else. The receiver takes the whole request as its one argument, runs as root,
  and refuses what is not on its list.
  Every JSON answer carries the receiver's version, and `edge.Operations` is
  every operation it answers.
  The certificate's private key belongs to root, which alone reads it (0600). A
  Caddy that does not run as root reads it once its group is given the
  certificate directory (`chgrp <group> /opt/apps/caddy/certs`), root still its
  owner and the only account that may write there: the next deploy gives the
  key that group, 0640. Where another account may write there, or the group is
  one every account is in (`users`, `nogroup`, `nobody`), the key stays root's.
- A cPanel account runs
  [`deploy/targets/severino-hq-cpanel-controller`](../deploy/targets/severino-hq-cpanel-controller),
  installed as that account, with its key forced to the script.

### Installing the receiver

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

### Connecting a Caddy server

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

### A Caddy that runs already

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

### Sites from git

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
holds it up for nothing ([turns](Architecture.md#previewing-a-run)).

On GitHub such a merge needs a repository HQ's update plan names, and a ruleset
that lets the GitHub App, and each person who connected their account, merge a pull
request the App opened. Require a check that
judges the files (`hq-edge sites:check`) and runs on HQ's own site branches
(`hq/sites/<id>`) too, since GitHub counts a skipped check as passed. On Forgejo it
needs a branch HQ's account may merge into and not push to, as `setup.sh` makes. Where HQ
previews the repository's heads, have the ruleset require a pull request and refuse force
pushes too, since a pushed head waits for a person's **Preview**
([Applying each head](Architecture.md#applying-each-head)). HQ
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
([Applying each head](Architecture.md#applying-each-head)), and its **Diff** shows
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

### Forms from git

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

## Verifying

From the host:

```sh
curl -I http://127.0.0.1:8000/accounts/login/
systemctl status severino-hq-web.service
sudo /usr/local/lib/severino-hq/deploy/bin/hq-host verify
```

From a device on the tailnet, every URL redirects to `/accounts/login/` until
you sign in; the audit log records the sign-in.

| Symptom | Cause |
| :--- | :--- |
| the proxy times out (504) | HQ is not serving, and requests wait on its port for it: `journalctl -u severino-hq-web.service` |
| 502 from the proxy | nothing holds `127.0.0.1:8000`: `systemctl status severino-hq-web.socket` |
| the web unit stays `activating` | the environment has not rendered: `journalctl -u severino-hq-secrets.service` |
| CSRF errors on sign-in | `address` in `host.json` is not the address in the browser, or the proxy's address is not in `SEVERINO_TRUSTED_PROXIES`, so HQ does not believe its `X-Forwarded-Proto` |
| Compose fails in "Fetch the pinned extensions" | no commit of the extensions' repository is the one `composition/extensions.json` pins (its branch was never pushed), or `EXTENSIONS_DEPLOY_KEY` is not set |
| an extension merged and nothing deployed | the host's `main` does not pin its commit: `mise run extensions:pin` in a host pull request |
| the Deploy step failed | the deployment's description says what production runs: the previous image, or unknown when the rollback failed too or the deploy was interrupted after hq-host began; the detail is in `/var/log/severino-hq/` on the host |
| a deploy refuses an image that drops an extension | the composition does not say it was meant: name the extension in `retired.json` in the extensions' repository and pin that commit, or restore it |
| a push says `permission_denied: write_package` | the package does not give this repository write: in its settings, under Manage Actions access, give it the Write role |
| minting HQ's token says `Bad credentials` or `could not create installation access token` | the key or client ID in the secrets is not the app's: run `mise run wire-github-app` |
| a step as HQ's app says `Resource not accessible by integration` | the installation lacks a permission: compare it with `deploy/github-apps.json` and accept the change |
