# Blueprint Setup

Every *instance-specific* value: what someone running their own HQ from this
repository must change. Three kinds exist:

1. **Code constants.** Compiled into a program or read by a test. Change the
   one declaration; the consumers follow.
2. **Outside the repository.** GitHub settings, the vault, and files on the
   host. Nothing here names them.
3. **Residue.** Static text that names this instance and cannot import a
   constant. Change it by hand.

## 1. From a copy to a release

A host runs what one repository's `compose.yml` signed. To run images of
your own, or any with extensions in them, that repository is your copy.

1. Fork or copy this repository; on a fork, enable Actions on its Actions tab.
   Keep it public: the host reads GitHub's record of your approval of a deploy,
   and holds no credential to read a private one. Change the values below.
2. Register HQ's GitHub App with its webhook's Active unticked and the
   permissions in [`deploy/github-apps.json`](../deploy/github-apps.json).
   Install it on this repository and the extensions'. [Provider
   Events](Provider-Events.md) points its webhook at the inbound-events Worker.
3. Create the `production` environment with yourself as a required reviewer,
   and `main` as the one branch that may deploy to it.
4. Store the app's private key in 1Password, then set the secrets with
   `mise run wire-github-app`; name the repository that holds your extensions
   with `--extensions`, or leave it out. It needs `gh` and `op` signed in:

   ```sh
   mise run wire-github-app --vault 'Example Vault' --item 'example github app' --client-id EXAMPLE_CLIENT_ID --extensions example-owner/example-extensions
   ```

5. With extensions, pin their commit with `mise run extensions:pin <checkout>`
   and commit it ([Extensions](Plugins.md#composition)). Without them, leave the
   pin as it is: nothing reads it.
6. Add a `main` ruleset requiring the **Ready** check, with GitHub Actions
   as its expected source, and branches to be up to date before merging.
7. Add a self-hosted runner to your repository with the label `severino-hq`,
   on the host, following GitHub's
   [Adding self-hosted runners](https://docs.github.com/en/actions/hosting-your-own-runners/managing-self-hosted-runners/adding-self-hosted-runners),
   and install it as a service. Run it as an unprivileged account that is not in
   the `docker` group. The host's setup finds it and lets it deploy, and do
   nothing else as root.
8. Merge a pull request to `main`. **Deploy**'s Sign job names and signs the
   images it built. [Install](Install.md)
   the one it names, with your repository's name in place of this one's in
   both blocks: `ghcr.io/OWNER/REPO/composition`, in lowercase, carries your
   extensions, and `ghcr.io/OWNER/REPO` none. `docker login ghcr.io` first
   where the package is private.
9. From then on a merge reaches the host through **Deploy**, once you approve
   it on GitHub ([Releasing a deploy](Deployment.md#releasing-a-deploy)).
   GitHub records which release is live from the first one approved.

## 2. Code constants

| Value | Set in | Used by |
| :--- | :--- | :--- |
| The failure-log recipient (an age public key), with extensions | [`tools/pipeline/failure-log-recipients.txt`](../tools/pipeline/failure-log-recipients.txt) | `tools/pipeline/seal-failure-logs.sh` ([Deployment](Deployment.md#when-a-run-fails)) |
| The controller's failure-log recipient (an age public key), optional, with extensions | the repository variable `FAILURE_LOG_CONTROLLER_RECIPIENT`, its identity the GitHub App connection's `failure_log_identity` | `tools/pipeline/seal-failure-logs.sh`, and the controller's read of why a job failed |
| The repository and the public demo addresses | `REPOSITORY` and `DEMO` in [`hq/platform/core/source.py`](../hq/platform/core/source.py) | the outbound `User-Agent` (`USER_AGENT` in `hq/platform/application/http_read.py`), the demo's About panel, the inbound Worker's pages and the links to the source |

## 3. Outside the repository

### GitHub

| Value | Where | Read by |
| :--- | :--- | :--- |
| The `hq-app` environment, `main` only, holding `HQ_APP_KEY` and `HQ_APP_CLIENT_ID` | set by `mise run wire-github-app` | Deploy recording where a release stands, Renovate |
| `EXTENSIONS_REPOSITORY`, `EXTENSIONS_DEPLOY_KEY` | repository secrets, set by `mise run wire-github-app --extensions` | CI, and Renovate's workflow for the commit to pin next: the repository of the extensions, and a deploy key that only reads it |
| The extensions' commit, read only where `EXTENSIONS_REPOSITORY` is set | [`composition/extensions.json`](../composition/extensions.json), moved by Renovate, or by `mise run extensions:pin` | CI |
| The `production` environment, `main` only, with required reviewers, holding the same two | repository environments; the secrets set by `mise run wire-github-app` | Deploy's approval |
| HQ's GitHub App: the permissions in [`deploy/github-apps.json`](../deploy/github-apps.json), installed on the host and every extension, its webhook the inbound-events Worker's github route | the account's app settings; the webhook set by `mise run wire-github-app --webhook-secret` ([Provider Events](Provider-Events.md)) | everything above, and the controller |
| The `inbound-worker` environment, deploying from `main` alone, holding `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` and `HQ_INBOUND_HOSTNAME` | the repository's settings ([Provider Events](Provider-Events.md)) | Deploy's Events Worker job |
| A `main` ruleset requiring **Ready** from GitHub Actions, with code scanning holding a merge on a CodeQL alert | repository rules | merges |
| A self-hosted runner with the `severino-hq` label | the host ([step 7](#1-from-a-copy-to-a-release)) | Deploy |

### `host.json`

`/etc/severino-hq/host.json` on the host, in the shape of
[`deploy/host.example.json`](../deploy/host.example.json), holds HQ's
address, its [settings](Deployment.md#configuration) and, where the host has them, the vault, Connect, the runner and any
grants. [`Config`](../controller/host/config.go) says what each field is,
and the host's setup renders the host's drop-ins from it
([Secrets](Secrets.md#setting-up-1password-connect)).

### The vault

| Item | Holds |
| :--- | :--- |
| One item per connection, none to start | `connection_ref`, `provider` and the fields [Connections](Connections.md) lists, with `manages` where HQ may act |
| SSH Key items | the controller's deployment identities and the GitHub App's signing key |

The domains HQ serves and manages are not configured anywhere: they are what
the connections can see.

### Local and per-host

| Value | Where |
| :--- | :--- |
| `/etc/severino-hq/backup.env`: `SEVERINO_BACKUP_AGE_RECIPIENTS` | the host, by `hq-host backup --key` ([Backup](Backup.md#enabling-it)) |
| The extension set, the deploy host the release check reads, the identity that opens sealed logs | `mise.local.toml` ([Development](Development.md#the-extension-set)) |
| `GITHUB_WEBHOOK_SECRET`, `TAILSCALE_WEBHOOK_SECRET`, `CLOUDFLARE_WEBHOOK_SECRET`, `SOCKET_TOKEN` | a 1Password item of the operator's, for `mise run worker:deploy --with-secrets` and `mise run wire-github-app` ([Provider Events](Provider-Events.md)) |
| Internal CA roots | `/usr/local/share/ca-certificates` on the host, then `update-ca-certificates` |

## 4. Residue

- [`README.md`](../README.md): the badge, image, clone and demo addresses.
- The image's name in `tools/pipeline/install_blocks.py` and
  `mise-tasks/image/verify/trial`.
- [`.github/SECURITY.md`](../.github/SECURITY.md): the reporting address.
- `Documentation=` in `deploy/systemd/*`: the repository URL.
- The controller's outbound `User-Agent`, `nwsUserAgent` in
  `controller/providers/glance.go`, which `github_profile.go` reuses.

## 5. Taking later changes

In a clone of your copy, on a branch, merge this repository's `main`:

```sh
git pull --no-rebase https://github.com/joeseverino/severino-hq.git main
```

Only what your copy changed can conflict. Land the pull request with
a merge commit, since a squash makes the next merge meet the same changes again.
It deploys as any release does.
