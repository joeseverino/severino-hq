# Blueprint Setup

Every *instance-specific* value: what someone running their own HQ from this
repository must change. Three kinds exist:

1. **Code constants.** Compiled into a program or read by a test. Change the
   one declaration; the consumers follow.
2. **Outside the repository.** GitHub settings, the vault, and files on the
   host. Nothing here names them.
3. **Residue.** Static text that names this instance and cannot import a
   constant. Change it by hand.

## 1. Code constants

| Value | Set in | Used by |
| :--- | :--- | :--- |
| The failure-log recipient (an age public key), with extensions | `FAILURE_LOG_RECIPIENT` in [`tools/pipeline/toolchain.env`](../tools/pipeline/toolchain.env) | `tools/pipeline/seal-failure-logs.sh` ([Deployment](Deployment.md#when-a-run-fails)) |
| The controller's failure-log recipient (an age public key), optional, with extensions | the repository variable `FAILURE_LOG_CONTROLLER_RECIPIENT`, its identity the GitHub App connection's `failure_log_identity` | `tools/pipeline/seal-failure-logs.sh`, and the controller's read of why a job failed |
| The repository and the public demo addresses | `REPOSITORY` and `DEMO` in [`hq/platform/core/source.py`](../hq/platform/core/source.py) | the outbound `User-Agent` (`USER_AGENT` in `hq/platform/application/http_read.py`), the demo's About panel, the inbound Worker's pages and the links to the source |

## 2. Outside the repository

### GitHub

| Value | Where | Read by |
| :--- | :--- | :--- |
| The `hq-app` environment, `main` only, holding `HQ_APP_KEY` and `HQ_APP_CLIENT_ID` | set by `mise run wire-github-app` | CI starting Deploy, Deploy recording where a release stands, Renovate |
| `EXTENSIONS_REPOSITORY`, `EXTENSIONS_DEPLOY_KEY` | repository secrets, set by `mise run wire-github-app --extensions` | Compose, and Renovate's workflow for the commit to pin next: the repository of the extensions, and a deploy key that only reads it |
| The extensions' commit, read only where `EXTENSIONS_REPOSITORY` is set | [`composition/extensions.json`](../composition/extensions.json), moved by Renovate, or by `mise run extensions:pin` | Compose |
| The `production` environment, `main` only, with required reviewers, holding the same two | repository environments; the secrets set by `mise run wire-github-app` | Deploy's approval |
| HQ's GitHub App: the permissions in [`deploy/github-apps.json`](../deploy/github-apps.json), installed on the host and every extension, its webhook the inbound-events Worker's github route | the account's app settings; the webhook set by `mise run wire-github-app --webhook-secret` ([Install](Install.md#12-hear-providers-events)) | everything above, and the controller |
| The `inbound-worker` environment, deploying from `main` alone, holding `CLOUDFLARE_API_TOKEN`, `CLOUDFLARE_ACCOUNT_ID` and `HQ_INBOUND_HOSTNAME` | the repository's settings ([Install](Install.md#12-hear-providers-events)) | Deploy Worker |
| A `main` ruleset requiring **Ready** from GitHub Actions, with code scanning holding a merge on a CodeQL alert | repository rules | merges |
| A self-hosted runner with the `severino-hq` label | the host ([Install](Install.md#5-install-the-runner-and-write-hostjson)) | Deploy |

### `host.json`

`/etc/severino-hq/host.json` on the host, in the shape of
[`deploy/host.example.json`](../deploy/host.example.json), holds the vault,
Connect, the runner and any grants.
[Install](Install.md#5-install-the-runner-and-write-hostjson) says what each
field is set to, and the host's setup renders the host's drop-ins from it
([Secrets](Secrets.md#bootstrap-and-ownership)).

### The vault

| Item | Holds |
| :--- | :--- |
| The application-environment item (`env_item`) | the variables in [Install](Install.md#6-create-the-application-environment); the renderer refuses an item without a required one and names it |
| One item per connection, none to start | `connection_ref`, `projection`, `env_prefix`, and `manages` where HQ may act ([Secrets](Secrets.md#connections)) |
| SSH Key items | the controller's deployment identities and the GitHub App's signing key |

The domains HQ serves and manages are not configured anywhere: they are what
the connections can see.

### Local and per-host

| Value | Where |
| :--- | :--- |
| `/etc/severino-hq/backup.env`: `SEVERINO_BACKUP_AGE_RECIPIENTS` | the host ([Backup](Backup.md)) |
| The extension set, the deploy host the release check reads, the identity that opens sealed logs | `mise.local.toml` ([Development](Development.md#the-extension-set)) |
| `GITHUB_WEBHOOK_SECRET`, `TAILSCALE_WEBHOOK_SECRET`, `CLOUDFLARE_WEBHOOK_SECRET`, `SOCKET_TOKEN` | a 1Password item of the operator's, for `mise run worker:deploy --with-secrets` and `mise run wire-github-app` ([Install](Install.md#12-hear-providers-events)) |
| Internal CA roots | `/usr/local/share/ca-certificates` on the host |

## 3. Residue

- [`README.md`](../README.md): the badge URLs (`github.com/<owner>/<repo>`).
- [`.github/SECURITY.md`](../.github/SECURITY.md): the reporting address.
- `Documentation=` in `deploy/systemd/*`: the repository URL.
- The controller's outbound `User-Agent`, `nwsUserAgent` in
  `controller/providers/glance.go`, which `github_profile.go` reuses.

## 4. Taking later changes

In a clone of your copy, on a branch, merge this repository's `main`:

```sh
git pull --no-rebase https://github.com/joeseverino/severino-hq.git main
```

Only what your copy changed can conflict. Land the pull request with
a merge commit, since a squash makes the next merge meet the same changes again.
It deploys as any release does.
