# Settings

Every variable HQ reads, by who sets it. A test holds the list to the code
(`test_settings_env.py`).

## Yours to set

Copy `/etc/severino-hq/host.json`, add the variable to `settings` in the copy,
each value as text, and install it. HQ checks the copy, then restarts on it:

```json
{
  "address": "https://hq.example.com",
  "settings": {"SEVERINO_SITE_NAME": "Example HQ"}
}
```

```sh
sudo hq-host install --config FILE
```

Any other name is refused. No secret goes here: a provider's credential goes
through `sudo hq-host connect` ([Connections](Connections.md)).

| Variable | Does |
| :--- | :--- |
| `DJANGO_TIME_ZONE` | the time zone dates are shown in, such as `America/New_York`. The install writes the machine's own |
| `SEVERINO_SITE_NAME` | the name in page titles and the header |
| `SEVERINO_TRUSTED_NETWORKS` | whose devices HQ answers, as private ranges between commas. Tailscale's when unset. `sudo hq-host install --network NETWORK` adds one |
| `SEVERINO_TRUSTED_PROXIES` | the proxy's exact address, the one source whose `X-Forwarded-For` and `X-Forwarded-Proto` HQ believes. Loopback when unset |
| `SEVERINO_OIDC_ENABLED` | `1` signs people in through Pocket ID ([Single Sign-On](Single-Sign-On.md)) |
| `SEVERINO_OIDC_ISSUER` | Pocket ID's address |
| `SEVERINO_OIDC_CLIENT_ID` | HQ's client there |
| `SEVERINO_OIDC_ROLE_GROUPS` | the groups there whose members may sign in, each with its role: `admins=operator,family=viewer`. A person in several has the highest ([Security](Security.md#roles)) |
| `SEVERINO_PASSWORD_LOGIN_ENABLED` | `1` keeps the password form open beside single sign-on, for when Pocket ID is down. Unset, the form is open only without single sign-on |
| `SEVERINO_API_RESOURCE` | the API's identifier in Pocket ID, HQ's address with `/api` after it. Empty turns the machine API and MCP off |
| `SEVERINO_MCP_ALLOWED_NETWORKS` | the networks MCP answers, to keep agents to fewer than people. Those of `SEVERINO_TRUSTED_NETWORKS` when unset |
| `SEVERINO_MCP_ALLOWED_ORIGINS` | the browser origins MCP accepts. None when unset |
| `SEVERINO_FINDINGS_AUTO_REMEDY` | `1` lets HQ queue the repair of a finding with nobody asking |
| `SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS` | `1` lets HQ change public DNS |
| `SEVERINO_POSTURE` | `advanced` lists each unmet [security check](Security-Checks.md) in Notifications |
| `CLOUDFLARE_D1_DATABASE_NAME` | which D1 database is the contact form's inbox, where more than one has the contact table |
| `HQ_CONTROLLER_ID` | the name this install's readings are kept under. The machine's name when unset |

## Set by HQ

The image, its composition and `hq-host` set these.

| Variable | Does |
| :--- | :--- |
| `SEVERINO_ADDRESS` | where HQ is reached, from `address` in `host.json`: the hosts it answers, the origin it trusts, its name on exports and MCP and, with https, the secure cookies and the redirect to HTTPS. Unset, HQ answers its own machine alone |
| `DJANGO_SECRET_KEY`, `DJANGO_SECRET_KEY_FILE` | signs sessions, and HQ does not start without it. `hq-host` makes it on the host ([Security](Security.md#signing-key)). The file wins where both are set |
| `SEVERINO_SEAL_PUBLIC_KEY`, `SEVERINO_SEAL_PUBLIC_KEY_FILE` | the public key HQ seals a person's secrets with, for the controller alone to open ([Secrets](Secrets.md#sealing-to-the-controller)). Unset, HQ keeps none |
| `SEVERINO_CLIENT_KEY` | what holds HQ's sign-in key ([Security](Security.md#sign-in-key)), from `signer` in `host.json`: `file`, or `tpm:` and the signer's socket. A host's HQ does not start without it |
| `SEVERINO_APP_ENV_PATH` | the rendered application environment, which every process loads |
| `SEVERINO_DATABASE_PATH` | the SQLite database, which HQ does not start without |
| `SEVERINO_MEDIA_ROOT` | where uploads are kept |
| `SEVERINO_EXPORTS_ROOT` | where exports are written |
| `SEVERINO_SCHEMA_SNAPSHOT` | where the release phase keeps the database before migrating it |
| `DJANGO_STATIC_ROOT` | the collected static files, built into the image |
| `SEVERINO_DESIGN_GALLERY` | the Design page's catalog, drawn when the image is built. Unset, as in a checkout, the server draws it |
| `SEVERINO_HQ_SOURCE` | the repository this build came from |
| `SEVERINO_HQ_REVISION` | the commit it was built from: on a release, the pull request's last one |
| `SEVERINO_HQ_PLUGINS` | the installed extensions' manifests, as `package.module:PluginManifest` |
| `SEVERINO_HQ_PLUGIN_LOCK` | the composition's lock of admitted extensions |
| `SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION` | whether extensions must be admitted. On when unset, unless `DJANGO_DEBUG` |
| `SEVERINO_BRIDGE_SOCKET` | the Unix socket the controller's bridge is served on. Unset serves none |
| `SEVERINO_AUTOMATION_BRIDGE_SOCKET` | the same for the automation worker's |
| `SEVERINO_EVENTS_BRIDGE_SOCKET` | the same for the event readers' |
| `SEVERINO_TAILSCALED_SOCKET` | tailscaled's socket, which says which tailnet device sent an agent's call. Set where tailscaled is enabled, and a call waits where the socket does not answer. Empty is an HQ with no tailnet |
| `SEVERINO_CONTROLLER_DOORBELL` | the file HQ touches when it queues work for the controller |
| `SEVERINO_HANDED_LISTENER` | the socket the server is handed HQ's port on ([Network exposure](Deployment.md#network-exposure)). Unset, the server binds `127.0.0.1:8000` itself |
| `UVICORN_HOST` | the address the server listens on. The server sets it before it serves |
| `UVICORN_PORT` | the port it listens on, set the same way |

## For development

`mise.toml`, a task or CI sets these for a checkout.

| Variable | Does |
| :--- | :--- |
| `DJANGO_DEBUG` | `1` turns on development's defaults |
| `SEVERINO_LOG_LEVEL` | a standard Python log level, `INFO` when unset |
| `DJANGO_TEMPLATE_CACHE` | whether rendered templates are cached. On when unset, unless `DJANGO_DEBUG` |
| `DJANGO_WHITENOISE_AUTOREFRESH` | serves static files from their sources, uncached. A deployment check refuses it with `DJANGO_DEBUG` off |
| `HQ_DEV_PROFILE` | the development server's kind: `secure` for `dev:live`, `scratch` for `dev` |
| `HQ_DEV_ACCOUNT` | the scratch server's account, which its link signs in |
| `HQ_DEV_SEED` | the data set the scratch database holds. Any but `empty` marks each page as example data |
| `HQ_WATCH_URL` | the HQ `mise run watch` reads ([Watching a resource](Development.md#watching-a-resource)) |
| `HQ_WATCH_CLIENT` | the Pocket ID client it signs in as |
| `XDG_STATE_HOME` | where it keeps its tokens, under `hq-watch`. `~/.local/state` when unset |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | the collector spans are sent to ([Tracing](Development.md#tracing)). Unset traces nothing |
| `SEVERINO_SANDBOX` | `1`, with no `SEVERINO_DATABASE_PATH`, gives a process a new empty database in a folder of its own, removed when it ends |
| `SEVERINO_TEST_RUN` | a test run's temporary folder, which each process it starts shares |
| `SEVERINO_TEST_DATABASE_PATH` | the suite's database file. In that folder when unset |
| `SEVERINO_TEST_MARKERS` | where a test run keeps the controller's doorbells |
| `SEVERINO_TEST_BUILDS` | where a test run builds programs |
| `SEVERINO_TEST_LEAK_LEDGER` | the file parallel test workers record leaked resources in |
| `HQ_TEST_STALL_SECONDS` | how long a test may go without progress before it fails with every stack. 300 when unset, and `0` is never |
| `HQ_TEST_REPORTS` | where a test run writes each failed test for the gate that ran it |
| `HQ_TEST_PROFILES` | where it writes a profile for each test class, for `mise run test --profile` |
| `HQ_BROWSER_ENGINE` | the engine browser tests draw in: `webkit` when unset, or `chromium` |
| `HQ_BROWSER_FINDINGS` | where a share of CI's browser run writes its findings. Unset, the run fails on its own |
| `HYPOTHESIS_PROFILE` | the properties' profile: `dev`, `ci` in CI, or `search` for new examples each run, as Fuzz sets |
| `HQ_HEAVY` | `github` leaves the longest tests to GitHub. Set it in `mise.local.toml` on a small machine |
| `HQ_RUN_HEAVY` | `1` runs them all the same. `test --yes` and `check` set it |
| `MISE_TASK_NAME` | the task a test run belongs to, which names its failure shots in `var/browser-failures/` |
| `GITHUB_STEP_SUMMARY` | the job summary a CI test run adds its slowest classes to |
