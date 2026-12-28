# Dependencies

Where every pin lives, and how to move one.

## Pins

| What | Pinned in | Held by |
| :--- | :--- | :--- |
| Tools: Go, uv, Scorecard and the rest | [`mise.toml`](../mise.toml), checksums in [`mise.lock`](../mise.lock). The images install Go and uv from the same lock, with mise copied from its image at `min_version`, by digest | `lint:toolchain` |
| Python packages | `pyproject.toml`, resolved with hashes in `uv.lock` | every gate, whose `uv run` refuses a lock `pyproject.toml` has moved past (`UV_LOCKED`); `lint:audit` |
| npm tools: Redocly, the browser and stylesheet lints, and browser-compat-data, which the stylesheet lint's browser floor and `audit:bcd` read | `tools/lint/package.json`, exact, resolved with hashes in its `package-lock.json` | `npm ci`, which refuses a lock its `package.json` has moved past; `lint:audit` |
| Go and its modules | the release `go.mod`'s `toolchain` line names, which `mise.toml` reads; modules in `go.sum` | `lint:toolchain`, `lint:controller`, `test:controller`, `lint:audit` |
| The Python base image, every stage's start | `Dockerfile` and `composition/Dockerfile`, by digest | `image:build`; `lint:toolchain` refuses any other image |
| GitHub Actions | each workflow, by commit with its version beside it | `lint:workflows` (arbitre's `unpinned-uses` and `missing-version-comment`); `ActionPinTests`, one commit per action |
| Hosted runner image | each workflow's `runs-on`, a versioned label | `lint:workflows`, arbitre's `mutable-runner-label` |
| The Python release | [`tools/pipeline/toolchain.env`](../tools/pipeline/toolchain.env) | `PythonVersionTests` |
| cosign, on the host, and in every workflow | `mise.toml`, checksums in `mise.lock`; the host's verifier, `controller/host/verifier.gen.go`, is generated from that lock's linux-x64 entry | `lint:controller`, which fails a stale `verifier.gen.go`; `hq-host install` checks the download against its digest |
| The extensions, by one commit of their repository | `composition/extensions.json` | Compose, which builds that commit ([Composition](Plugins.md#composition)) |
| The API reference bundle | `static/vendor/scalar/standalone.js`, version and SHA-256 in `UPSTREAM` | a test |

A plain `uv sync` installs the runtime dependencies and the groups
`[tool.uv] default-groups` names in `pyproject.toml`. Every other group of
its `[dependency-groups]`, each with what reads it beside it, installs only
for a task that names it with `uv run --group`. The image installs a hashed
export with every default group omitted. `lint:deptry` holds
the code it runs to the runtime dependencies.

## Updates

Renovate proposes every move above except the suite's Python release and
coverage floor, which are decisions; a cosign move generates the host's verifier
again. Its configuration is
[`.github/renovate.json`](../.github/renovate.json), each rule with its reason
beside it. [`.github/workflows/renovate.yml`](../.github/workflows/renovate.yml)
runs it every six hours under HQ's GitHub App, narrowed to this repository,
with the global configuration the host's runs take,
[`deploy/renovate/config.json`](../deploy/renovate/config.json).
Renovate moves that workflow's own action and image too.

- **One weekly pull request**, `deps: update dependencies`, opened on Monday:
  every minor, patch and digest update across uv, mise, Actions, Go, npm,
  Docker, the runner image, Trivy and the API reference bundle. A
  release is proposed once it is 7 days old. Playwright, mise and uv each
  move on a pull request of their own, with the image or package that must
  match their release.
- **Lock maintenance**, `deps: lock file maintenance`, the same day: it
  refreshes what only `uv.lock`, `mise.lock` and the npm locks name. Renovate
  never groups it with other updates.
- **Each major on its own pull request**, with its release notes, so a
  breaking change never holds the weekly one. A new Python or Go minor is
  treated as one: the suite's release and the target versions move with it.
- **Security fixes at once**, outside the schedule, from GitHub's alerts and
  the OSV database, in one pull request. A Go patch release is a security
  release that OSV sees through `go.mod`'s toolchain line, so it opens
  at once too, as `go patch`. A Django patch opens at once as `django patch`,
  since its advisories are reviewed days to weeks after the release.
- **The extensions' pin at once**, outside the schedule and the limit, once
  their `main` moves ([Composition](Plugins.md#composition)).
- At most three of these are open at a time, security fixes, the Go and
  Django patches and the extensions' pin aside. Nothing
  merges itself: a merge to `main` deploys after an approval, and that
  approval is the review.

One pull request per piece of work, with the repository's open dependency
updates folded in.

The Dependency Dashboard issue lists what is pending, held for age or
blocked. A release still inside its 7 days is listed under Pending Status
Checks, each with a box that opens its pull request at once. For a pin
`mise outdated --bump` does not read (an npm tool, an image digest, a
workflow's action, a regex pin), that list is where an update starts. A
Renovate pull request is worked like any other: push the code a major needs
onto its branch. To vendor a new API reference bundle by hand,
change `version:` in `static/vendor/scalar/UPSTREAM` and run
`node tools/dev/vendor-scalar.mjs`.

## Advisories

`mise run lint:audit` runs `tools/pipeline/audit.sh`, which holds three tools
to their jobs:

- `uv audit` against `uv.lock`, every group included. It alone reports a
  package's adverse status, deprecated or quarantined. Compose
  audits each extension's lock through the same script where the pin moves,
  with uv alone.
- osv-scanner against every lockfile git tracks: each `uv.lock`, each
  `package-lock.json` and `go.mod`. It judges a Go advisory by
  whether the controller calls the vulnerable code, by govulncheck's own
  analysis, so an advisory in a function nothing calls, or only a test calls,
  passes.
- `mise audit` against the tools `mise.toml` pins. It has no ignore list, so
  `tools/pipeline/tool_advisories.py` drops what the root `osv-scanner.toml`
  ignores, until each entry's expiry.

An advisory is published on its own day, so CI reads them daily on `main`
([`advisories.yml`](../.github/workflows/advisories.yml)), whose run fails when
one is found, and on a pull request only where its change moves a lock, a pin
or what the audit is set by (`lint:audit`'s `sources`). GitHub's dependency
review reads every pull request. `mise run lint` and `mise run check` run the
audit, and `mise run check --release` does with `--remote` too, so a release
reads the day's advisories.

Each queries its advisory service, so the gate fails offline.
The image gates scan the built image with
Trivy. When an advisory lands against a transitive
dependency, move only that package:

```sh
uv lock --upgrade-package <name>
```

When no release in the range its dependents ask for fixes it, an npm
package moves through `overrides` in its `package.json`, which holds no
comment, so each entry's reason is listed here, and the entry goes once its
dependents ask for the fixed release. None is needed now.

## Moving a pin

1. Change the pin where the table says, and regenerate its lock (`uv lock`,
   `mise lock`, `go mod tidy`). The controller's modules move with
   `mise run upgrade:go`, then `mise run fix` for the code a tool generates;
   one module alone moves with `go -C controller get <module>@latest`. Never
   `go get -u`, which moves every module a tool depends on past the versions
   it is built and tested with.
2. `mise run check`. A browser or Playwright change can move rendering: it
   runs `mise run browser` among its gates, the one to repeat.
3. A change to the Python release changes the images and the README;
   `PythonVersionTests` fails until they agree.
