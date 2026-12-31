# Settings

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

## Yours to set

| Variable | Does |
| :--- | :--- |
| `DJANGO_TIME_ZONE` | the time zone dates are shown in, such as `America/New_York`; the install writes the machine's own |
| `SEVERINO_SITE_NAME` | the name in page titles and the header |
| `SEVERINO_TRUSTED_NETWORKS` | who may reach HQ at all beside its own machine, as private CIDR ranges; Tailscale's by default. `hq-host install --network NETWORK` adds one |
| `SEVERINO_TRUSTED_PROXIES` | the proxy's exact address, the only source whose `X-Forwarded-For` and `X-Forwarded-Proto` HQ believes; loopback by default |
| `SEVERINO_POSTURE` | `advanced` lists each unmet security check in Notifications ([Security checks](Security-Checks.md)) |
| `SEVERINO_OIDC_ENABLED` | `1` signs in through the identity provider and closes the password form |
| `SEVERINO_OIDC_ISSUER` | the identity provider's issuer URL |
| `SEVERINO_OIDC_CLIENT_ID` | HQ's client at the identity provider |
| `SEVERINO_OIDC_ROLE_GROUPS` | the identity provider's groups whose members may sign in, each with the role it gives, comma-separated: `admins=operator,family=viewer`; a person in several holds the highest ([Security](Security.md#roles)) |
| `SEVERINO_PASSWORD_LOGIN_ENABLED` | break-glass: `1` reopens the password form beside SSO; follows `SEVERINO_OIDC_ENABLED` when unset |
| `SEVERINO_API_RESOURCE` | the identity provider's API audience; empty disables the machine API and MCP |
| `SEVERINO_MCP_ALLOWED_NETWORKS` | the networks MCP answers, to keep agents to fewer than people; those of `SEVERINO_TRUSTED_NETWORKS` by default |
| `SEVERINO_MCP_ALLOWED_ORIGINS` | browser origins MCP accepts; none by default |
| `SEVERINO_FINDINGS_AUTO_REMEDY` | `1` lets HQ queue a repair for a finding with nobody asking; the controller still claims and runs it |
| `SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS` | `1` lets public DNS declarations reconcile |
| `HQ_CONTROLLER_ID` | the installation a sweep files its findings under; the machine's name when unset |
| `CLOUDFLARE_D1_DATABASE_NAME` | which D1 database is the contact inbox, when more than one holds the contact table |

## Set by HQ

| Variable | Does |
| :--- | :--- |
| `SEVERINO_ADDRESS` | where HQ is reached, from `address` in `host.json`: the hosts it answers, the origin it trusts, its name on pages, exports and MCP, and with https the secure cookies and the redirect of a request that did not arrive over HTTPS; unset, HQ answers its own machine alone |
| `DJANGO_SECRET_KEY`, `DJANGO_SECRET_KEY_FILE` | signs sessions; HQ will not start without it. `hq-host` makes it on the host and names its file ([Security](Security.md#signing-key)), and a file named wins over a value |
| `SEVERINO_SEAL_PUBLIC_KEY`, `SEVERINO_SEAL_PUBLIC_KEY_FILE` | the controller's public sealing key, which `hq-host run-web` binds from root's file ([Secrets](Secrets.md#sealing-to-the-controller)); seals the secrets an operator hands HQ; unset, HQ holds none |
| `SEVERINO_CLIENT_KEY` | what holds the key HQ's client signs in to the identity provider with ([Security](Security.md#sign-in-key)), which `hq-host run-web` sets from `signer` in `host.json` on every start: `file`, a key in HQ's own state, or `tpm:` and the host signer's socket; unset is `file` on a development server or in a sandboxed run, and anywhere else HQ does not start (`hq.E114`) |
| `SEVERINO_APP_ENV_PATH` | the rendered application environment, which settings load into every process |
| `SEVERINO_DATABASE_PATH` | the SQLite database; HQ will not start without it |
| `SEVERINO_MEDIA_ROOT` | where uploads are kept |
| `SEVERINO_EXPORTS_ROOT` | where exports are written |
| `DJANGO_STATIC_ROOT` | the collected static tree, built into the image |
| `SEVERINO_DESIGN_GALLERY` | the Design page and its page of each part's states, which the image build writes and names; a named file that is absent shows no gallery; unset, as in a checkout, the server draws each page from the catalog it runs on each request |
| `SEVERINO_HQ_SOURCE` | the repository this build came from |
| `SEVERINO_HQ_REVISION` | the commit this build is |
| `SEVERINO_HQ_PLUGINS` | the installed extensions' manifests, as `package.module:PluginManifest` entries |
| `SEVERINO_HQ_PLUGIN_LOCK` | the composition's signed lock of admitted extensions |
| `SEVERINO_HQ_REQUIRE_PLUGIN_ADMISSION` | whether extensions must be admitted; on unless `DJANGO_DEBUG` when unset |
| `SEVERINO_BRIDGE_SOCKET` | the Unix socket the controller bridge is served on; unset serves none |
| `SEVERINO_AUTOMATION_BRIDGE_SOCKET` | the Unix socket the automation worker's bridge is served on, its claim, renewal and report alone; unset serves none |
| `SEVERINO_EVENTS_BRIDGE_SOCKET` | the Unix socket the event readers' bridge is served on, the `events` action alone; unset serves none |
| `SEVERINO_TAILSCALED_SOCKET` | tailscaled's local API socket, which places each agent call on the tailnet device that sent it. Set by `hq-host run-web` to `/var/run/tailscale/tailscaled.sock` on a host where tailscaled is enabled, which binds `/var/run/tailscale` read-only at the same path; a socket missing or unanswering there makes a call wait (503). Empty, the default, is a deployment with no tailnet: a call is placed on no device and the client is the finest unit |
| `SEVERINO_CONTROLLER_DOORBELL` | the file HQ touches when it queues controller work |
| `SEVERINO_HANDED_LISTENER` | the Unix socket the image's server waits on for the listener it serves HQ on, which only root may send and which must be a listening TCP socket; unset, the server binds `127.0.0.1:8000` itself. Either way it answers its HEALTHCHECK on `/run/hq-web/ready.sock` from the start |
| `SEVERINO_SCHEMA_SNAPSHOT` | where the release phase (`manage.py release`) keeps a copy of the database before migrating it |
| `UVICORN_HOST` | the address the server listens on, which places HQ's own machine; set by the image's server before it serves, and for a development server by its task; the scratch sign-in link is routed only on loopback |
| `UVICORN_PORT` | the port the server listens on, which HQ's own path and the scratch sign-in link name; set by the image's server before it serves, and by `tools/dev/serve.py` once it has bound it |

## For development

| Variable | Does |
| :--- | :--- |
| `DJANGO_DEBUG` | `1` turns on development's defaults |
| `SEVERINO_LOG_LEVEL` | a standard Python log level; `INFO` by default. What the host program waits to read (`severino.host`) is said at any |
| `DJANGO_TEMPLATE_CACHE` | whether rendered templates are cached; on unless `DJANGO_DEBUG` |
| `DJANGO_WHITENOISE_AUTOREFRESH` | serves static files from the source trees, uncached; refused with `DJANGO_DEBUG` off in a deployment check |
| `HQ_DEV_PROFILE` | the development server's profile, `secure` for `dev:live` or `scratch` for `dev`; set by mise.toml |
| `HQ_DEV_ACCOUNT` | the scratch server's throwaway account, which its sign-in link signs in; set by mise.toml |
| `HQ_DEV_SEED` | the data set the scratch database was seeded with; any but `empty` marks each page as example data; set by `hq/config/trial.py` |
| `HQ_WATCH_URL` | the HQ address `mise run watch` signs in to and streams from ([Watching a resource](Development.md#watching-a-resource)) |
| `HQ_WATCH_CLIENT` | the identity provider client `mise run watch` signs in as, a person's own device |
| `XDG_STATE_HOME` | where `mise run watch` keeps the device's tokens, under `hq-watch`; `~/.local/state` when unset |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | the OTLP/HTTP collector spans are sent to ([Tracing](Development.md#tracing)); unset, as in every image, nothing is traced |
| `SEVERINO_TEST_RUN` | a test run's own temporary directory, which it names to every process it starts as `TMPDIR` and removes when it ends; set by the process that starts the run, and a process started with it joins that run |
| `SEVERINO_SANDBOX` | `1` with no `SEVERINO_DATABASE_PATH`: a process makes a run folder of its own as a test run does, with a new empty database in it, named to every process it starts and removed when it ends; set by mise.toml's gate templates |
| `SEVERINO_TEST_DATABASE_PATH` | the suite's database file; in the run's own temporary directory by default |
| `MISE_TASK_NAME` | the task a browser run keeps its failure shots under, in `var/browser-failures/`, and a test run's ranking of its slowest classes is headed by; `test` when unset; set by mise |
| `GITHUB_STEP_SUMMARY` | the file a CI test run adds its ranking of its slowest classes to, as a table on the job's summary; set by GitHub Actions |
| `SEVERINO_TEST_MARKERS` | the directory a test run keeps the controller's doorbells in |
| `SEVERINO_TEST_BUILDS` | the directory a test run builds programs into |
| `SEVERINO_TEST_LEAK_LEDGER` | the file parallel test workers record leaked resources in |
| `HQ_TEST_STALL_SECONDS` | seconds a test process may go without progress before it prints what it is running, every stack and the browser's log, and fails that test; 300 when unset, `0` turns it off |
| `HQ_BROWSER_ENGINE` | the engine a run of browser tests draws in, installed as the run starts: `webkit` by default, or `chromium` |
| `HQ_BROWSER_FINDINGS` | the folder a share of CI's browser run writes its findings to, which the Browser results job reads; unset, the run fails on its own findings; set by CI |
| `HYPOTHESIS_PROFILE` | the Hypothesis profile every property runs under: `dev` by default, `ci` where Hypothesis detects CI, `search` for new examples each run, which the weekly Fuzz workflow sets |
| `HQ_HEAVY` | `github` leaves the longest test runs to GitHub; set in `mise.local.toml` on a small machine, and unset they run |
| `HQ_RUN_HEAVY` | `1` runs the longest tests even where `HQ_HEAVY` is `github`; set by `test --yes` and by `check` |
| `HQ_TEST_REPORTS` | the folder a gate names for a test run to write each failed test into, with its exception and traceback; set by `tools/gate/verdict.py` |
| `HQ_TEST_PROFILES` | the folder each test process writes one profile per test class into, for the report `mise run test --profile` prints; set by the test runner |
