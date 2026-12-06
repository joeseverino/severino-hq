# Extensions

HQ exposes a versioned extension contract for trusted, installable Django
packages. An extension declares its integration once; HQ derives app installation,
routing, navigation, dashboard projections, global search, readiness,
authorization and every adapter's view of its capabilities from that manifest.

Extensions are off by default. `SEVERINO_HQ_PLUGINS` allowlists each trusted entry
point as a comma-separated `package.module:attribute` list; importable code is
never discovered and run on its own.

```python
from hq_sdk.plugin import NavigationGroup, NavigationItem, PluginIntegration, PluginManifest


def integration():
    return PluginIntegration(
        capabilities=capability_specs,
        resources=resource_specs,
        connections=connection_specs,
        dashboard=dashboard_cards,
        overview=domain_overview,
        findings=lambda: RULES,
        calendars=calendar_sources,
        outbound=outbound_work,
        health=ready,
    )


plugin = PluginManifest(
    id="example.notes",
    name="Notes",
    version="1.0.0",
    distribution="example-notes",
    source_repository="example/example-notes",
    source_workflow=".github/workflows/admit-plugin.yml",
    api_version=...,  # the host's PLUGIN_API_VERSION, written as a number
    integration_provider="example_notes.plugin:integration",
    django_apps=("example_notes",),
    url_prefix="notes/",
    urlconf="example_notes.urls",
    navigation=(NavigationItem("Notes", "notes:list", "notes", 40, "Writing"),),
    operator_capabilities=("notes.read", "notes.write"),
    mcp_read_capabilities=("notes.read",),
    description="Notes, each with its author and the records it mentions.",
    navigation_groups=(NavigationGroup("Writing", "What gets written down, and where it is kept."),),
)
```

`description` says what the domain holds and each `NavigationGroup` what a
group the extension's items add is for, as a host section and the host's own
groups (`NAVIGATION_GROUPS` in `hq/platform/application/host_sections.py`) say
theirs. The API document reads both under each tag.

Locally, set `SEVERINO_HQ_PLUGINS=example_notes.plugin:plugin`, install the
package and run its migrations. In production the list is derived from the
signed lock ([Composition](#composition)). `python manage.py plugins` prints the
effective inventory as JSON and validates compatibility.

A manifest is checked where it is built, at the extension's import. One
`DeclarationRefused` (an `ImproperlyConfigured`) names the extension by its id and
lists every field it gets wrong, read from `MANIFEST_CHECKS` in
`hq/platform/application/plugins.py`. A `NavigationItem` and a
`NavigationGroup` are each checked the same way when built. Nothing pydantic
loads for them, since every process builds the manifests at start.

A manifest must pass these checks:

- Every field is declared by the class, and every value has its declared type,
  which mypy over the extension holds. Nothing is converted.
- `id`, `distribution`, `source_repository`, `source_workflow`,
  `integration_provider` (`module:attribute`), each Django app and each
  capability name match their patterns in `hq/platform/application/plugins.py`.
  `name` and `version` are not blank.
- `api_version` is the host's `PLUGIN_API_VERSION`.
- `url_prefix` (`segment/`, never `/segment`) and `urlconf` are both set or
  both empty.
- Each navigation item has a label, a route and a namespace.
- Each navigation group has a name and a description, and is one the
  manifest's own items are in, said once.
- No capability appears twice in one list, and each MCP read capability is also
  an operator capability.

Three checks need the running host, so they run at startup. An extension's
capabilities are its own: naming one of the host's fails there. The installed
set is checked whole. Two extensions may not share an id, a distribution, a
Django app or a URL prefix, and one prefix may not nest inside another. A
navigation group says what it is for once, in the host or one manifest. Every
page is reached: one whose address names no record is a navigation item or
names the page it opens from in its `page_trail` (`hq.E120`).

Every extension view needs a session wherever it is mounted. A native or machine
client uses the versioned [API](API.md), derived from the same command and query
services as the web and MCP. Identifiers, idempotency keys, pagination and
scoped authorization belong to that transport, not to templates or extension
registration.

## The golden path

An extension imports host behavior only through `hq_sdk`. Its repository owns the
domain; the SDK owns integration mechanics:

| Need | Import from |
| --- | --- |
| Manifest and navigation | `hq_sdk.plugin` |
| Finding rules and the findings they raise | `hq_sdk.findings` |
| Capabilities, principals, strict JSON commands | `hq_sdk.capabilities` |
| A link to a page or an HQ command | `hq_sdk.workflows` |
| Read resources, strict filters, search projection | `hq_sdk.resources` |
| Connections | `hq_sdk.connections` |
| Capability-gated Django views, a query added to an address | `hq_sdk.web` |
| Audit attribution and summary events | `hq_sdk.audit` |
| Work that reaches a network or a provider | `hq_sdk.outbound` |
| Kept reads and derivations | `hq_sdk.reads` |
| References to other records | `hq_sdk.references` |
| A record's row rules, in its `Meta.constraints` | `hq_sdk.rules` |
| A record's create and edit page, a form's post and a control's press, each running one command | `hq_sdk.writes` |
| Calendar sources | `hq_sdk.calendar` |
| A form field that takes files, with the largest it takes | `hq_sdk.forms` |
| Tables, forms, UI projections, money, global search | the matching `hq_sdk.*` module |
| Moving rows the host keeps under a renamed capability | `hq_sdk.migrations` |
| Synthetic siblings and style checks | `hq_sdk.testing` |

A form that takes files names each field `hq_sdk.forms.FileField` (or
`MultipleFileField`) with the largest file it takes, and its view names the
form as `form_class`. The page refuses a larger file before sending it, the
field refuses one sent anyway. A command field that takes a file in JSON, or a
list's items that each are one, carries `hq_sdk.capabilities.Upload` with the
largest file it takes, and a list says how many with `Field(max_length=...)`:
every door refuses a larger file as sent, and a call's body is held to the
files it may carry. HQ holds the proxy in front of it to the
largest request any composed form or command takes
(`hq.platform.application.uploads`), raising `proxy-refuses-uploads` when it
is lower.

Imports from `application`, `core` or another host app are unsupported: they
tie an extension to the host's implementation details. The extension check
holds the boundary with Ruff's `banned-api` over the package's source
(`tools/pipeline/extension-imports.toml`), which also refuses
`django.core.cache`: a cache the host cannot see serves a stale answer, so a
derived read is kept with `hq_sdk.reads.derivation` ([Derived
reads](#derived-reads)). The check refuses four habits, the first three by the
host's `cell-read-by-its-text`, `absent-text-read-from-the-text` and
`page-read-by-what-it-says` rules (`tools/lint/ast-grep/rules`) and the last
by the host's source check (`hq.platform.core.plugin_validation`):

| Refused | Why | Instead |
| --- | --- | --- |
| A test whose `assertContains`, `assertNotContains`, `assertIn` or `assertNotIn` looks for text ending on `</td>` or `</th>` | the host may wrap what a cell says | read the cell's text |
| A test whose `assertNotContains` or `assertNotIn` over a response's markup says a short word (one to seven letters, digits, `_` or `-`) is absent | a CSRF token, nonce or retry key on the page can hold it by chance | `assertNotContains(response, word, html=True)`, which reads the text between the tags |
| A test that asserts on, or searches a page for, a literal holding a tag or a `class=` attribute | a shared part's markup changes though the page says the same thing | read the page through `hq_sdk.testing`'s reader (`text`, `texts`, `links`, `hrefs`, `elements`, `select`, `within`), or its `data-` hook |
| A page sentence that closes on a value with a period written by hand (`f"Renews through {registrar}."`) | a value HQ did not write can end in its own period | close it through `hq_sdk.ui.ended(f"... {value}")`, which adds the full stop only when the text has none |

The host's own code is held to the same rule, and an extension to the refusal
from `PLUGIN_API_VERSION` 6.

The same source check holds each of the package's templates, stylesheets and
scripts to the rules the host's own keep one file at a time
(`hq.platform.application.file_rules`, the host's `lint:file-rules`): a
script's nonce, a form's retry key, a state drawn by `{% status %}`, an empty
state drawn by its partial. Each rule's message names the one way to write it.

The shape of that surface is what the modules declare: each one's `__all__`
and the signatures, fields, enum members and public methods behind it. An
extension's binding to a renamed field or a new required parameter is a change
this repository's suite cannot otherwise see, so `lint:sdk-breaking` reads the
SDK at the change's base and here with Griffe and fails on each change that
breaks a caller, named by file and line, unless `PLUGIN_API_VERSION` differs
from the base's or from main's, the one released extensions speak. An addition passes with nothing to regenerate. Types, a
pydantic field turning required, a class attribute's default type and a name
dropped from `__all__` while still importable are not held by it; the
composed suite runs every extension against the host.

What an export accepts and returns is held by `lint:sdk-breaking` and by mypy
over the extensions that call it. What an extension must not be able to write
is held by `tests/sdk_consumer/consumer.py`, which mypy checks: each such call
carries the `# type: ignore[code]` mypy must report for it, and
`warn_unused_ignores` fails the day one stops being an error. A new refusal
the types promise gets a case there.

A capability's command is a frozen dataclass or a TypedDict, which HQ closes
at every depth, so an unknown JSON key fails at the boundary instead of being
dropped. `CapabilitySpec` refuses a command that carries a Pydantic config
of its own (a `BaseModel`, or a type under `with_config`), which would hold
over HQ's.
Class-based views inherit
`CapabilityRequiredMixin` and declare `required_capability`; function views use
`@capability_required(...)`. Either only names the capability, which the page
reads under beside the host's `read`. The host's page gate refuses a person who
does not hold both, and records the refusal, before the view runs. It also refuses to serve a mixin view that names none. Each route
an extension mounts names one of its own `operator_capabilities`, and a view
that `runs` a command names one the command requires
(`PageReadCapabilityTests`, over every installed extension). A class view
that takes a POST, the host's or an extension's, declares the commands it
`runs`; one that only reads drops `post` from its `http_method_names`. Bulk work
records one summary with `record_operation`. Who acted and which operation a
row belongs to are the door's: the capability runner names every row a
handler writes by its capability and its caller, and the job runner every row
a job writes by its job and its requester. An extension binds neither, and
`hq_sdk.audit` exports no binding (`PLUGIN_API_VERSION` 15). A write a command
line makes runs its capability through `execute_capability` with
`cli_principal()`, so it is authorized, named and recorded as any door's is.
A handler leaves its authority to the runner, which checks what the spec
requires before it calls the handler. A row written with nothing bound is
refused, as `record_event` is, so a row nobody bound is a door's defect and
fails where it runs. A model whose rows are about another record (an operation on a
declaration, a decision on one) passes `register_audit(..., subject=about)`:
`about` returns the `Reference` (from `hq_sdk.references`) to that thing, its
kind the `entity_links` kind whose page it opens, so one indexed read of the
log's `subject` is the thing's whole story. A change to a row is written by its model's
registration alone: the code saving it calls `say_on_save(row, sentence)`
(`say_on_delete` before a delete, both from `hq_sdk.audit`) for the sentence its row says, and
`register_audit(..., required=True)` fails the save when its row cannot be
written. `record_event` is for an act that changes no row: a sign-in, an
export, a refusal.

Every extension's workflows are the same, because they name nothing about
the extension. A pull request asks the host to check it, and spends only the
seconds the dispatch takes:

```yaml
# .github/workflows/pull-request.yml
on:
  pull_request:
jobs:
  host:
    runs-on: ubuntu-26.04
    environment:
      name: host-checks
      deployment: false
    permissions: {}
    steps:
      - uses: joeseverino/severino-hq/.github/actions/check-on-host@main
        with:
          app-client-id: ${{ secrets.HQ_APP_CLIENT_ID }}
          app-private-key: ${{ secrets.HQ_APP_KEY }}
```

A push to `main` admits, running the checks itself only where the host did
not already pass the merged tree:

```yaml
# .github/workflows/admit-plugin.yml
on:
  push:
    branches: [main]
jobs:
  proof:
    runs-on: ubuntu-26.04
    permissions:
      contents: read
      pull-requests: read
    outputs:
      gates: ${{ steps.proof.outputs.gates }}
    steps:
      - id: proof
        uses: joeseverino/severino-hq/.github/actions/proven-on-pr@main
  checks:
    needs: proof
    if: needs.proof.outputs.gates != 'passed'
    uses: joeseverino/severino-hq/.github/workflows/plugin-checks.yml@main
  admit:
    name: Admit
    needs: [proof, checks]
    if: >-
      !cancelled() && needs.proof.result == 'success' &&
      (needs.checks.result == 'success' || needs.checks.result == 'skipped')
    runs-on: ubuntu-26.04
    environment: admission
    permissions:
      contents: read
      id-token: write
    steps:
      - uses: joeseverino/severino-hq/.github/actions/admit-plugin@main
        with:
          app-client-id: ${{ secrets.HQ_APP_CLIENT_ID }}
          app-private-key: ${{ secrets.HQ_APP_KEY }}
```

The app's key sits on two environments: `admission`, limited to `main`, for
the job that signs, and `host-checks`, for the job that dispatches, which
checks out no code. An extension repository's ruleset requires the check
`Severino HQ · Checks` from HQ's app.

The extension's identity is declared once, by the package:
`tools/pipeline/plugin_identity.py` reads the distribution from `pyproject.toml` and
the extension id and Django app from the `plugin = PluginManifest(...)` in
`src/<package>/plugin.py`, where `<package>` is the distribution with
underscores. It fails when the two disagree, before anything is built or
signed.

The same checks run from an extension's checkout with nothing to pass:
`../severino-hq/tools/pipeline/check-plugin.sh`, or `mise run plugin:check -- --plugin-root PATH`
from the host checkout. The host runs it on `examples/extension`, a synthetic
package of its own, in its own CI (`test:plugin-check`).

The check:

- refuses a test that reads a table cell by its closing tag, by the host's
  `cell-read-by-its-text` rule (`tools/lint/ast-grep/rules`);
- refuses a test that asserts a short word absent from a page's markup, where
  a random token can hold it, by the host's `absent-text-read-from-the-text`
  rule;
- syncs the package against its lock and lints it;
- enforces SDK-only imports;
- type checks it;
- runs Django checks, migration drift checks and the extension's tests;
- holds every page of the extension, and every host page that takes no
  argument, to the rules each page keeps, and refuses a GET of its routes
  that answer only POST;
- then installs the package (built as a wheel) with `--no-deps` into a clean
  host environment.

That last step reproduces production's dependency boundary, and catches a
missing host pin before composition.

Every package declares `[tool.mypy]` in its `pyproject.toml`, and the check
refuses one that does not. Its own mypy (from its dev group) runs against the
host's typed `hq_sdk`, with django-stubs pointed at
`hq.config.settings_typecheck`, the host's settings with that package
installed.

In CI it runs in the host's **Check extensions** (`extensions.yml`), against
host `main`, or the host branch named like the extension's branch when one
exists ([Coordinated changes](#coordinated-changes)).

### Renaming a capability

A capability's name follows the API's pattern ([API](API.md#names)). HQ keeps
rows under it: an operator's standing rule, and a change held for a person.
A rule left under an old name matches nothing, so the call would run at its
default, and a held change could no longer be approved. A rename therefore
lands with a migration of the extension's own that moves them:

```python
from django.db import migrations

from hq_sdk.migrations import CAPABILITY_ROWS, RenameCapabilities


class Migration(migrations.Migration):
    dependencies = [("example_ledger", "0004_entries"), CAPABILITY_ROWS]
    operations = [RenameCapabilities({"example.entries": "example.entry.list"})]
```

`CAPABILITY_ROWS` is the host migration whose rows the operation reads, so
the migration names no host app. A settled decision and the audit log keep
the name they were written under.

### Several extensions in one repository

One repository may hold several extensions, each still its own package (its
own `pyproject.toml`, `uv.lock` and `src/<package>/`), extension and signed wheel.
One repository is one trust domain. Its extensions share one signer, that
repository and its admission workflow, so whoever can sign for one can sign for
all of them. The composition set names the same `workflow` for every entry of
one `repository`, with each entry's `path` (its package directory, `.` when
omitted).

`plugin-checks.yml` takes the package's `package-dir`, called once per package
with `secret-scan: false` on all but one call.

One run admits them all. The admission job is a matrix over the package
directories, each leg passing `dispatch: "false"`. The host's
`extension-packages` action lists them from the checkout: the repository
itself when its root holds a `pyproject.toml`, and each `packages/<name>/`
that holds one (`tools/pipeline/extension-packages.sh`). The host's check of
the repository's pull requests checks that same list, so a package admitted
before the composition set names it is checked before it is admitted. A final job that needs every
leg starts the composition once, after every leg has ended, unless the run was
cancelled (`if: ${{ !cancelled() }}`), so a release waiting on the run composes
whether it passed or failed.

That job dispatches **Compose** as the action does, with `admission-run` set to
`$GITHUB_RUN_ID`. The run is still finishing. Compose takes that repository's
extensions from it once it has checked that the run is that repository's
admission workflow on `main` and that none of its jobs or steps failed. One
that failed it passes over as it does any failed admission.

```yaml
  proof:
    # as above, plus:
    outputs:
      packages: ${{ steps.packages.outputs.list }}
    steps:
      - uses: actions/checkout@<sha>
        with:
          persist-credentials: false
      - id: packages
        uses: joeseverino/severino-hq/.github/actions/extension-packages@main
  admit:
    # as above, plus:
    strategy:
      matrix:
        package: ${{ fromJSON(needs.proof.outputs.packages) }}
    steps:
      - uses: joeseverino/severino-hq/.github/actions/admit-plugin@main
        with:
          package-dir: ${{ matrix.package }}
          dispatch: "false"
          app-client-id: ${{ secrets.HQ_APP_CLIENT_ID }}
          app-private-key: ${{ secrets.HQ_APP_KEY }}
```

Each leg retains its own artifact, `admission-<plugin id>`. Compose resolves
each repository's admission run once and reads every listed extension's
artifact from it by id (`tools/pipeline/admissions.sh`); a listed id with no artifact
in that run fails the composition. A coordinated branch builds each listed
extension from its `path`, which must declare that id, and nothing else in the
repository.

## Cordon admission

Production loading fails closed. With extensions enabled and `DJANGO_DEBUG` off,
HQ requires `SEVERINO_HQ_PLUGIN_LOCK` and `SEVERINO_HQ_PLUGIN_POLICY_SHA256`.
The lock's inventory must equal the enabled manifests exactly. Every entry
binds the extension ID, distribution, installed version, host API version,
immutable source commit, wheel SHA-256 and Cordon policy SHA-256.

The policy is `policy/plugin-admission-v1.json`, written from
`tools/pipeline/admission_policy.py` with the host's `PLUGIN_API_VERSION` by
`mise run fix`. Admission requires:

| Evidence | Produced by |
| --- | --- |
| The extension contract and package tests, and a secret scan | the host's **Check extensions** on the pull request, or `plugin-checks.yml` at admission when that is unproven |
| A dependency lock that matches `pyproject.toml` | the admission action |
| An audit of every locked dependency with no known vulnerability | the admission action |
| A CycloneDX SBOM of the wheel and its locked runtime dependencies, exported from its lock by uv, dev groups left out | the admission action |

Each id the policy lists is produced by one step or job, named beside it in
`AdmissionEvidenceTests`, since Cordon's evidence step marks every listed id as
passed.

An admission stands on its pull request's checks the way a host merge does
(`tools/pipeline/checked-on-host.sh`, through the `proven-on-pr`
action). The merged pull request's head must be the pushed commit's exact
tree, and the host's last **Check extensions** run of that head, dispatched on
host `main`, must have passed. Anything less runs `plugin-checks.yml` in full,
and a run by hand always does. So a merge spends only the admission itself:
the lock check, the audit, the SBOM and the OIDC signature.

What that proof rests on:

- Extension code runs only in the job that holds a token that can read the
  extensions and nothing else, in containers with none of the job's
  credentials. Its output is sealed as Compose's is: every name the set holds
  is masked, and what a check, build or suite prints is age-sealed for the
  operator.
- The workflow holds no identity token and no registry write. The one write
  is a checks token for the extension's repository, minted in a job that runs
  no extension code, to report the result on the commit.
- A dispatch names only a commit, so a forged one can at most check that
  commit and say so on it. It cannot admit or sign. A run on a host branch,
  whose workflow anyone who can push there could edit, never stands for a
  merge: only a run on `main` does, and its title names the head it checked.
- The proof is bound to the tree: a merge whose tree differs from the head the
  host passed, as when `main` moved underneath it, checks in full.
- The proof covers what the admission admits. The run checks every package
  `tools/pipeline/extension-packages.sh` lists in the head's tree, the set's
  or not, and its title (`Check every package at <head>`) is the one the
  proof reads; the admission's matrix is that list over the same tree. A
  package the set does not list yet is masked nowhere, so the public log
  only counts it, and its output is sealed with the rest. A host pull
  request checks only the set it composes.

The extension's admission signs its statement with GitHub OIDC through
Sigstore. Cordon verifies the bundle against the exact repository and workflow
identity before installation, then emits the lock entry embedded in the
composed image.

The lock is evidence about one artifact under one policy, not a claim that
arbitrary extension code or future versions are safe. A changed wheel, version,
workflow, policy, host API or enabled inventory needs a new admission and
image build.

Compose refuses an admission signed under another policy. So once a policy
change lands on `main`, each extension repository runs its admission workflow
again (`gh workflow run admit-plugin.yml --repo OWNER/NAME`), which admits
every package and starts the composition.

Admission tests one extension against the host it checks out. Composition then
runs Django's checks and the whole suite in the assembled image, with every
admitted wheel installed together. Admission proves an artifact is acceptable
on its own; composition proves the accepted set is one application.

Duplicate routes or capabilities, missing host-owned runtime dependencies,
migration conflicts and tests that assume no sibling exists fail before
publication.

## Composition

![How the host and its extensions become one application: extensions import only hq_sdk and release signed wheels; Compose assembles them with the scanned host image and a runtime-supplied extension list](diagrams/host-and-extensions.png)

<sup>Source: [`docs/diagrams/host-and-extensions.mmd`](diagrams/host-and-extensions.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

Production runs one image carrying every admitted extension. Extensions build no
images: each admits itself and publishes its signed bundle, and the host
composes them, so deploying one never replaces the others. The pipeline around
it is in [Deployment](Deployment.md#the-pipeline).

Compose takes each extension's newest successful admission, so an extension whose
latest admission failed ships its last good wheel and holds back neither the
host nor the others. A cancelled run is no failure: a newer push cancels the
one before it. The composed suite runs every installed extension's tests
against the host it is composed with, so whatever wheel is chosen is proven
together before it is published.

A composition is made of a settled set: each repository's admission is for its
main head and under the host's admission policy, with none newer in flight. A
release of an unsettled set defers, green, and its summary names the admission
it waits on, whose end starts the composition again. One in flight already
does; for a head with no admission run, or an admission under another policy
(a raised `PLUGIN_API_VERSION`), the release starts that repository's admission
itself, once. A host and an extension merged together therefore compose once
both have landed. A pull request composes past an admission in flight and
refuses one under another policy (`tools/pipeline/admissions.sh`).

An extension's admission starts the composition, and nothing polls. The last step
of the host's `admit-plugin` action mints a token as HQ's GitHub App, asking
only for Actions write on this repository. It dispatches **Compose** with an
input that names no extension.

The token lasts an hour and can only start a workflow here. The app's key is
the only credential an extension repository holds, as a secret on an `admission`
environment limited to `main`, and on a `host-checks` environment for the
pull request job that starts its checks here. A deploy still waits for a person's approval in
the `production` environment, which no app can give.

The action dispatches after an earlier step failed too, so a release waiting
on the admission still composes. A dispatch that fails fails the admission,
where it happened. So nothing is
missed silently, and no schedule backs it up.

```
an extension pull request → the host's Check extensions checks and composes it
                          → HQ's check on its head says the result
merge it → its admission reuses that proof, then signs the wheel and publishes the bundle
               → the admission dispatches the host's composition
               → build → verify → scan → publish → approve → deploy
               → HQ marks the extension's commit live and comments on its pull request
```

What a composition is made of (the host image digest, the automation worker's
image digest it pins, the extension wheel digests and the admission policy) is
hashed into a fingerprint, published as a
`composition:fp-…` tag beside the image. An admission's dispatch whose
fingerprint is already published (the same commit admitted twice) stops before
building. Every other trigger rebuilds: a host build, a pull request, and a
hand-run **Compose** (`workflow_dispatch`), which is how to rebuild the current
set on purpose. A host merge whose commit, images and every staged wheel equal
what its pull request's composition verified promotes that composition instead
([Checked once](Deployment.md#checked-once)); an admission since then changes
the wheels, so the merge builds and verifies in full.

Compose reads the extensions' admissions as the same app, through a token minted
per run with only Actions and Contents read; there is no personal token to
renew. It is the only path to production.

It verifies each signature itself, against the identity built from the
declared repository and workflow. So an extension cannot widen who may sign for it
by editing its own repository.

Cordon's lock tool merges the entries into one lock; the host does not
reimplement it. `SEVERINO_HQ_PLUGINS` is derived from the merged lock, because
the enabled and approved inventories must be identical or the host refuses to
start.

The declared set is the `COMPOSITION_EXTENSIONS` repository secret rather than
a committed file, because this repository is public and the extensions are not.
`composition/extensions.json` documents its shape. An empty `extensions` list
composes the host with none; a missing secret or list fails Compose.

An extension leaves production only by being named. `hq-host deploy` reads the
lock in the running image and in the one being deployed, both covered by the
signature over their digests. It refuses an image that drops an extension the
running release carries, unless the image's composition lists its id under
`retired` (shipped in the image as `/opt/severino/plugin-retired.json`).

To remove one, move its id from `extensions` to `retired`, run Compose and
deploy. Once production runs without it, the `retired` entry may go.

### Coordinated changes

A change that needs both the host and an extension (a `PLUGIN_API_VERSION` bump, say)
lands as branches with the same name in each repository, verified together
before either merges:

- An extension pull request's `check-on-host` action dispatches the host's
  **Check extensions** on the host branch of the same name when one exists, and
  on `main` otherwise. Only a run on `main` stands for the merge, so an
  extension merged before its host half checks in full at admission.
- Both kinds of pull request check and compose the same way
  (`extensions.yml`): each extension on the change's branch at that commit,
  every other at its default branch, each checked against the host, then every
  one built from source into a candidate image on the host's image, where the
  composed suite runs and the image boots. The candidate is verify-only:
  unadmitted wheels, no lock, a local tag, never published, signed or
  deployed. The app's Contents and Pull requests read cover finding and
  reading the branches.
- A host pull request into an integration branch (`pass/...`), which is how
  one worker's change runs CI before it lands, meets an extension without
  its branch on the integration branch's instead, so the two halves the
  integration branch already holds are composed together.
- A host pull request with such a branch composes nothing from the admitted
  set in Build HQ: the candidate stands for it.
- On a checkout, every step that composes the set picks an extension's local
  branch of the same name the same way
  ([The extension set](Development.md#the-extension-set)).
- Every host pull request runs its own `plugin:check` against every extension
  in the set, from its branch as the composition picks it, in that
  job beside Build HQ. So a host change that breaks an extension fails the pull
  request rather than the next admission. Which extension failed is only in the
  sealed failure logs.
- The host's Test job runs the same check, `test:plugin-check`, on
  `examples/extension`, a synthetic package of its own. So a host change that
  breaks the check itself (a test it runs that reads a host dev dependency)
  fails there, before anything is composed, and on a fork's pull request too.

Merge the host first; each extension's pull request then checks against
`main` (a new push, or a re-run of its **Check on the host** job), and its
merge admits on that proof.

## Contract boundary

The extension API is for trusted code that ships with a deployment. External or
untrusted systems integrate through the authenticated API or MCP, not through
runtime code loading. Providers contain projection logic only; domain rules
stay in the extension's application services, so pages, commands, search and MCP
cannot diverge.

`api_version` is required and authored as a literal by the extension, never
defaulted to the host's constant. So a host loading an older wheel reports the
incompatible epoch, instead of relabeling the wheel or failing with an
unexplained constructor error.

Additive manifest fields stay compatible within
a version; removals and semantic changes need the next version. Extension IDs are
stable reverse-DNS names and are never reused.

### The host and its domains

HQ publishes the generic SDK and composition mechanism. Each extension's own
repository owns its domain language, models, migrations, fixtures and business
rules. The host never imports an extension by name or commits the production
inventory. It learns the admitted set only from composition metadata the
deployment supplies, and checks it against its signed lock. The host's tests
use synthetic extensions; the composed image runs the real suites together.

Code moves into HQ only when it is host policy or a reusable primitive:
authorization, capability execution, audit attribution, table behavior, UI
vocabulary, composition, testing infrastructure. Domain-specific calculations
stay in their package even when the host would be their only consumer.

### The integration

An integration provider returns one frozen `PluginIntegration` of lazy, typed
callables for every runtime contribution: capabilities, resources,
connections, dashboard cards, overview, finding rules, search, calendars, outbound
work, [read cadences](#how-old-a-reading-may-get), health and [demo data](#demo-data). HQ calls only the one a surface needs. The manifest carries
static install, routing, navigation and authority metadata plus exactly one
executable entry point; an extension never registers a surface on its own. How
the host compiles these into one graph is in
[Architecture](Architecture.md#emit-once-derive-everywhere).

**Dashboard.** A card and its destination page describe the same
reporting window. Put the actual window or data cutoff in the card's `detail`
when it differs from today or coverage is incomplete, since a render time does
not establish freshness. The host never infers dates from a card label or
recalculates an extension's totals. An overview's head says its `period`
alone: imported data changes only when an import writes, so how old it is
belongs on the extension's own pages, and an import that is due is a
finding. A card that counts things gives a
`hq_sdk.ui.Counted` as its label and no `value` (`"label": Counted(3, "Draft")`),
and the host words it to agree with its count ("1 Draft", "3 Drafts"), as a
`Kpi` given one does; a count given as a value, an int or text, is refused.
A card's `value` or `detail` that carries a tone is a `hq_sdk.ui.Phrase`
(`"detail": Phrase("2 overdue", Tone.ATTENTION)`), each drawn in its own
tone.

**Findings.** A problem is raised the way the host raises its own: a
`FindingRule` (`hq_sdk.findings`) declared in `PluginIntegration.findings`,
each with its `name`, `title`, `severity`, `detect`, its `remedy` and the
`bars` its severities cross. HQ raises each rule under the extension, so its
findings reach the findings page, `get_findings`, `/api/v2/findings/`, the
queue and every page that counts findings, each with its rule's name, and are
told only to a reader of what the extension declares. A finding about one of
its records names it in `about`, the row's reference
(`hq_sdk.references.reference_to(row)`, for a model that declares
`referable`), and leaves `subject` empty; `subject` is an estate node. HQ
links the finding's title to the record's page, which draws it with
`{% open_problems %}`, and leads its line elsewhere with the record's name.
It tells the finding only to a reader the record is named to: one without the
`requires` of its `Referable` is told nothing of it, and the queue holds it to
that capability too. `part` tells apart several findings of one rule about one
record.

```python
from hq_sdk.findings import Do, Finding, FindingRule, Runs, Yours, opens
from hq_sdk.references import reference_to


def _overdue(_estate):
    return tuple(
        Finding(
            rule="notes-overdue",
            subject="",
            about=reference_to(note),
            claim="Overdue",
            severity=Tone.ATTENTION,
            primary=opens("Open note", note.get_absolute_url()),
            why="A note past its date is read by nobody.",
        )
        for note in Note.objects.overdue()
    )


RULES = (
    FindingRule(
        "notes-overdue",
        "Overdue notes",
        Tone.ATTENTION,
        _overdue,
        remedy=Yours(Do("Finish the note.", label="Finish it"), "Only you write it."),
        bars={Tone.ATTENTION: "a note is past its date"},
    ),
)
```

A rule's `remedy` that HQ runs is `Runs(<capability>)`: the row presses that
command, in the words its declaration gives. A finding that runs a command on
its own record carries it in `fixes` as `Does(<capability>, target=<identity>)`,
pressed for a reader who may run it, in the command's words or its `intent`,
and the rule's remedy for it becomes that command; `Does` refuses a command HQ
does not have and one that is destructive. A rule emits `serious` or
`attention` only for a decision that needs the operator, and `neutral` or
`good` for observations. A finding whose only remedy does not exist yet (an
advisory no release fixes) sets `awaiting_fix=True`, read from the source's
own field, and the queue leaves it out while its own page still shows it. The
title states what is wrong, with its count where it stands for several; the
gist says what was read. A domain whose findings are also decided together on
one page of its own names it in `PluginIntegration.attention_url`, and the
Needs you page's heading for the domain links there. A page of its own draws
the entries `plugin_attention_items` gathers as the queue, its own alone as
`plugin_attention_items(plugin.id)`:
`{% include "partials/_work_queue.html" with items=entries|queue_entries only %}`.
A test reads what its rules raise, as every door reads it, with
`hq_sdk.testing.raised_by(plugin.id)`.

A finding's rule, what it is `about` and its `part` are what the queue knows
it by: its row and its dismissal. Two findings of one rule about one record
under one part are one item: HQ keeps the more urgent. A rule whose detector raises, or answers anything but findings,
costs only its own findings: in their place one finding of
`check-could-not-run` names the rule and opens Errors, where HQ keeps the
traceback.

A dashboard or overview provider that raises costs only its own place. So
does one that answers what the host refuses, such as an unknown card key, two
of its cards with one id or an overview of another type. HQ logs the failure
with its traceback and keeps it on Errors. In place of the cards it shows one
valued "Unreadable", with the error's words to a reader of the host's
dashboard who holds `read_audit_log`, and it leaves the overview out. HQ asks
again on the next read, since nothing that holds a stand-in is stored.
`plugin_dashboard_sections` and `plugin_overviews` read a failing sibling the
same way (`read_source` in `hq/platform/application/plugins.py`), and
`providers_derived_again` names each refused answer, so the extension's own
suite fails on it.

**Health.** `PluginIntegration.health` answers whether the extension can
serve: its tables exist, its registry reads. HQ ANDs every extension's answer
into `/health/ready/`, which gates the deploy, so one false there fails the
whole host. A configuration gap (a secret or setting this process lacks, rows
it holds no key to read) is shown instead. A finding and a notice on
the extension's own pages say which setting is missing and where its guide
is. It is never a readiness failure, so an install without production's
secrets, such as a development one, still answers ready.

Supply the help the shared card shows (`partials/_work_queue.html` in
[Shared UI](Shared-UI.md#each-parts-rules)):

| Field | For |
| --- | --- |
| `Finding.gist` | what was read of this one, in a short sentence that answers its title: its numbers, versions, dates, the error it got ("Runs 1.102.3; 1.102.4 is out."). Never why it matters (`why` says that), a restatement of its claim or how HQ works; empty where the title says it all |
| `Finding.remedies` | the HQ commands that fix it, each a `FindingRemedy`; HQ offers each one the reader may run as a press |
| `Finding.primary` | the page the work is done on (a short label; a sentence is shown as a sentence) |
| `Finding.read_now` | the read its check rests on, which the queue's one Refresh asks for (derivation sets it) |
| `Finding.since` | the moment it began, when that is known |
| `Finding.why` | why it is as urgent as its severity says: what was read and what makes that this urgent, in one sentence. Required of every item the queue may show, never a restatement of its rating; the plugin check's `attention-item-says-why` fails a `Finding` built without it |
| `Finding.clears` | what clears an item a threshold raises, worded from that same threshold as a clause after "Clears once" ("a balance newer than 3 days arrives"); the panel says it after the why. The plugin check's `threshold-says-what-clears-it` fails a why that names a constant without it |

An item the queue shows with none of a remedy, a step, a page or a held
request's decision is refused when its source is read, so the source
reads as unreadable.

**Capabilities.** HQ validates every `CapabilitySpec` before describing or
invoking the registry: name, required permissions, target kind and label,
command JSON Schema, duplicates and the handler's signature. MCP grants
must be a subset of the extension's operator grants. A typo fails the composition's
checks instead of becoming a production-only failure or an authority gap.

What running a command does is a `hq_sdk.capabilities.Effect` member
(`Effect.READ`, `REMOTE_WRITE`, `INFRASTRUCTURE_CHANGE`, `DESTRUCTIVE`), which
`CapabilitySpec`, `ConnectionAbility` and `OutboundWork` take as `effect`. A
spec given the value's string holds the member, and a value no member has is
refused where the spec is written.

A handler is called as `handler(command, *, <target keyword>)`, the keyword
being the one its `target_kind` binds (`current_slug`, `current_id`, ...). It
is handed `principal` only where it declares it, and a handler that checks for
a stale write declares `expected_updated_at` to receive the caller's token. An
outbound work's `run` likewise receives `subject` and `principal` only where
it names them.

A handler refuses with one of the host's error codes, the ones the API
reference lists on each operation (`Code` in
`hq/platform/application/refusal_codes.py`); any other code is answered as
`operation_failed`.

Fields that shape the Command Center form:

- `subject_resource` names the `ResourceSpec` the operation acts on, which
  joins it to its domain in machine discovery and the operator UI.
- `target_label` and `target_help` explain the identifier in operator language
  (`Record slug`); `target_kind` stays its machine type.
- `target_query` lists eligible targets from the subject resource; HQ checks
  the filter against that resource's strict query and renders a choice control.
- `target_initial_fields` names command fields HQ fills from the selected
  record's detail, with one authorized local read that also carries
  `updated_at` into the concurrency check; it never contacts the provider.
- `execution_notes` describe the registered read, queue and provider boundary
  in the zero-network preview.
- `reached_from` is the route of the page a person starts the command from,
  for one that needs a value only that page hands out (a held change's id, a
  token HQ gave a live record). Search links there instead of to the form,
  and the form says where to start.
- `home` is the route of the page a command belongs to when its records are
  no `ResourceSpec` of its own. Its page's trail and Cancel lead there,
  called what the navigation calls that page, instead of to Search.

A command's fields say what they are through markers in their `Annotated`
type, the ones the host's commands use, all from `hq_sdk.capabilities`:

```python
@dataclass(frozen=True, slots=True)
class NoteCommand:
    note: Annotated[str, Describe("What to write down.")]
    project: Annotated[str, Names("example.projects"), Describe(api="The project's slug.")]
    tone: Annotated[str, Choices(Note.Tone.choices)]
    about: Annotated[str, Refers(Note, "about"), Describe("What it is about, as type:identity.")]
```

- `Describe(text, api="")` is the field's help on the form (`text`) and its
  description in the machine contract (`text`, then `api`). A `text` says
  what the field's label does not; a field its label already names takes
  `api` alone, the words a client needs.
- `Names(resource, key="")` makes the field one of that resource's records
  (several, for a list), offered as a choice from what the caller may list;
  `key` names the item field the value is, where that is not the identifier.
- `Choices(options)` offers a fixed set of `(value, words)` pairs. The form
  offers only these, and the command refuses any other value as it is
  validated, before a person is asked to approve it or the handler runs.
- `Refers(model, field)` makes the field a reference the model's
  `ReferenceField` of that name holds ([References](#references)), offered
  as the grouped picker the record's own form shows, with what this caller
  may name.
- `Checked(check, Reason(kind, words))` holds the field to a rule of its own:
  `check` returns the value or raises `ValueError`, and the refusal says the
  reason's `words` after the field's name (`must be a host name`), never what
  was sent. A model's own validator, beneath `model_validator`, is `@checked`
  and raises a reason's `refused()`. Any other validator, a bare
  `AfterValidator` or `field_validator` included, fails the command as HQ
  builds it, since its words could repeat a caller's input.

A marker writes itself into the field's schema through pydantic's
`__get_pydantic_json_schema__`, so the schema every adapter reads carries it.
A field several commands declare alike is a named type alias,
`type Notes = Annotated[str, Describe(api="Anything else worth keeping.")]`, used
as `notes: Notes = ""`: the schema holds its definition once, under the
alias's name in `$defs`, and each use is a `$ref` to it beside that use's
default. A meaning several extensions share is the host's alias, so the
composed document says it once: a record's one-line summary is
`hq_sdk.capabilities.Summary`.

A command's words are declared on it once:

| Field | Its words | Example |
| --- | --- | --- |
| `label` | its name | `Remove a note` |
| `verb` | what its button says, where that is shorter | `Remove` |
| `variants` | the words for a mode one button cannot say | `variants=(("all", "Refresh all"),)` |

Every button, link, remedy and toast for the command reads them
(`spec.words(variant)`; a press answers with `spec.requested(subject)`). So a
call site never writes them. A control built for a command takes no `label`,
and a template says them with `{% words "notes.remove" %}`. A variant nothing
declares fails the host's checks instead of the press.

The commands one connection's abilities run share its row, so no two of them
may say the same words. A composition where they do fails at startup
(`connection.repeated_words`).

A command whose one field is a yes or no is a switch. Declaring its `on` and
`off` variants, `variants=(("on", "Turn on updates"), ("off", "Turn off
updates"))`, presses it as those two words. A page opened for one record says
where it stands and offers only the word that changes it. Without both, it is
a checkbox pressed by its name.

When an agent asks for a command a person must approve, the card, the bell
and the audit say it as one sentence: "example-agent wants to delete the note
example-note". It is read from the same declaration (`spec.wanted()`):

| Command | Reads as |
| --- | --- |
| Any | the command's `label` mid-sentence with the record after it, its "a" read as "the" ("Delete a note" says "delete the note example-note") |
| A switch | the variant it sets ("turn off updates for example-project") |
| A change of one short value | that change ("change the status of example-note from draft to done") |

Where a name does not read that way, `wants` says it, with `{target}` where the
record goes: `wants="keep the live version of {target}"`. It names `{target}`
exactly when the command takes one.

HQ gives every capability that writes an `idempotency_key`
([API](API.md#safe-retries)); a command type declares the field only when its
handler keeps the key itself.

A command that changes the record it targets, with the command a create also
takes, keeps every field it is not sent. Its handler takes `sent` and is
declared `@keeps(Kept(read))`, where `read` answers the stored record by its
target as a caller sends it (`as_sent(record, Command, {})`), and its spec
names the `subject_resource` that lists those targets, without which the
spec does not construct; HQ lays what was
sent over that before it builds the command. The handler sets only
`written(command, sent)` on the record, locked, so a field changed since the
caller's read and not sent stands. Its input schema says a field left out
keeps its value, so its summary does not. All four
come from `hq_sdk.capabilities`, and the host's composed suite refuses an
update that would reset a field it was not sent. A single-row record's
command takes no target, and its `read` takes nothing and answers nothing
while no row is stored.

**Resources.** A `ResourceSpec` may expose a list read, a detail handler with
one stable identifier, a `SearchDefinition`, or any combination. Its list read
is one `hq_sdk.resources.ListRead`: its reader, the `BoundedQuery` subclass
it takes, the TypedDict one item is whole, and the `fields` a list keeps when
the caller names none, every key of the item where it names none. A list
answers only its item's keys, and the API document types each item by it. HQ validates names, permissions, a query
that refuses any field it does not declare, query and handler compatibility, identifier contracts, and duplicate resources and
search scopes at startup. The API, MCP and global search derive from the spec.
A row's numeric id, as an `identifier_type` or a command's field, is
`hq_sdk.capabilities.RecordId`, the bounds the database holds.
A search projection that belongs to no resource comes from
`PluginIntegration.search`. A `SearchDefinition` names a record's title
(`title_field`), what finds it and never shows under it (`identifiers`: a
slug, a path, an account's digits) and the words a result's snippet is cut
from (`fields`), each its own column of the index, from `PLUGIN_API_VERSION`
33. A list's query subclasses
`hq_sdk.resources.BoundedQuery` rather than declaring `limit` and `page`
itself, so its schema carries the deployment's maximum and a larger ask is
refused. A searched list types its `query` by `hq_sdk.resources.SearchText`,
which says what it does in the words every list's does, so the API reference
writes it once. Its sorts, filters and toggles are the `ListRead`'s
declarations, each a query field the API document says.

| Field | Set it |
| --- | --- |
| `listing` | to its `ListRead` |
| `detail` | to its `DetailRead`: the handler that reads one record and the TypedDict it answers |
| `pass_principal=True` | when the answer depends on what the caller may see; both handlers then also receive `principal=` |
| `web_route` | to the resource's list route, which must reverse without arguments, to link it from the Command Center |

Extensions read through the authorized `list_resource` and `get_resource`; the raw
registry and handlers are not exported.

**Connections.** Emit a `ConnectionSpec` for every external API, token, consent
or keyless gateway the package uses, and map each useful operation to its
registered capability or resource. Import the contracts and
`describe_connections` from `hq_sdk.connections`; given `principal=`, it and
`hq_sdk.resources.describe_resources` say whether each entry is `permitted`.

Each spec names a family, its abilities and provider scopes, the capability
needed to inspect it, and a zero-argument provider of cached
`ConnectionInstance` observations. HQ derives the Connections workspace,
Command Center entry, API catalog, MCP tools and topology from it. The provider
runs under a principal its spec permits, or in HQ's own derivation, whose
results each reader sees only as far as `readable_by` allows. It reads local
state, and never makes a network request because someone opened discovery.

An instance may carry status, safe endpoint text, the scope names its service
granted or refused, targets, dependencies and small facts. It never carries
tokens, credentials, authorization headers, secret values or private URL parts. URL userinfo, query
strings and fragments are rejected outright, rather than filtered by a list of
secret parameter names.

`observed_at` is a `datetime` and serializes as ISO 8601. HQ says an
instance's state in its lifecycle's one word on every page, derived from its
`status`, `observed_at` and the evidence behind its abilities. An instance that leaves `status` and `observed_at` unsaid is
dated by the readings HQ declares came through its `kind` where any do. Links are local paths
or explicit HTTP(S) URLs. Emit a truthful reduced mode when the gateway works
anonymously, rather than hiding it.

Say how authority is proven, not only what it permits. Each ability declares a
`grant`:

| `grant` | When |
| --- | --- |
| `scoped` | the provider issues narrow permissions, and the ability lists its needs in `required_scopes` |
| `coarse` | the credential is the whole account and nothing narrower exists |
| `none` | the call is keyless |

Each instance says its `credential_model`, a required keyword: one of the same
words, or `unknown` for one whose kind cannot be told. An instance that leaves it out, or says anything
else, is refused as it is made. One that holds a credential (any model but
`none`) belongs to a spec that names its `secret_store`, and the Connections
page says "Secrets in" that store or "No key needed" (`PLUGIN_API_VERSION` 11).
HQ derives one evidence state per ability and instance:

| Evidence | The ability |
| --- | --- |
| `verified`, `coarse` (whole account), `not_applicable` (keyless), `unverified` | stays open |
| `undeclared` | stays usable under HQ's own authorization, and says so |
| `unknown` | is left undecided |
| `missing`, `revoked` | is closed; only these two close it |

The same derivation gives each connection's lifecycle (configured, reachable,
ready, unauthorized, stale, revoked), stale by the cadence of the instance's
`kind` ([How old a reading may get](#how-old-a-reading-may-get)).

An ability may set `subject_resource` to the resource it governs and list its
provider kinds in `governs_kinds`. An ability that runs one command sets
`capability` to that `CapabilitySpec`'s name, and Command Center shows the
command running through it. Search finds a command by its own words, never by
an ability's. Composition refuses unknown resource and capability references.

The ability is the only connection-to-capability edge. Scope coverage decides
only whether the connection can perform it; no command is fabricated from
token text. Command discovery stays declaration-driven, so a missing or stale
observation does not hide a supported workflow.

In the topology:

| Declared | Becomes |
| --- | --- |
| An ability's `governs_kinds` | edges to managed resources |
| `targets` | observed destinations |
| Dependencies with a `resource_key` | declared-use relationships |

Set `controller_id` only when the instance is an observation emitted by a
distinct controller. It is observer identity, not credential identity, and
never holds secret material. An extension needs no topology template, route,
callback or host edit.

## Shared UI contract

An extension renders HQ's design system and ships no stylesheet or script of
its own. Its templates use only the public pieces below. `plugin:check`
reads every file under a `templates` directory and refuses anything else:

- a frame or block not listed;
- a private partial;
- an include named at render time;
- a parameter a partial does not read, or a required one left to whatever the
  page has in scope;
- a host tag, filter, class or `data-` hook not listed;
- a style attribute, which HQ's policy refuses: a value drawn to scale goes
  through a public partial (`partials/_allocation.html`, the charts).

The check derives what is public from the host it was handed, its own
templates and tags, as it runs (`hq.platform.core.template_contract`), with
no extension installed, so nothing the package ships stands in for the
host's. The tables of what is public, [Shared UI](Shared-UI.md), are written
from the same derivation.

Every view model `hq_sdk.ui` hands an extension says its values in words. It
raises `ValueError` where it is built on a date-time
stamp, a dumped record or list, a bare `True` or `False`, markup, a flag or
`None` where text belongs, or a field's snake_case name as a label. A moment
goes in its typed field (`ListRow.at`, `Insight.since`) or through
`hq_sdk.ui.when`.

A page extends a frame and fills its blocks. It never extends `base.html` or
draws its own head: the view declares the page (`hq_sdk.pages`). A head action
that opens a dialog declares that as well,
`PageAction("Import", url, modal=PageDialog("import", "Import records", "notes/_import_form.html"))`,
which `page.html` draws once with the page's context. A head action may also be
the control `hq_sdk.outbound.ask` returns, so `get_page_actions` returns
`PageAction`s and those controls. A POST action sends
its `value` as its `field`. One that must also send what it acts on, an
identifier that may be any string, names it in `fields`
(`fields={"client_id": client_id}`). It is then a form of its own, never
drawn inside another.

A page may fill `{% block print_footer %}` with the date and provenance its printed copy needs. The page frame shows it only on paper.

Where the page sits is declared too. `page_trail` is every crumb above it, from
the top, as (label, url) pairs, `(("Notes", reverse_lazy("notes:list")),)`. A
record's page adds its own crumb after them by naming it in
`trail_label(record)`, never a `get_page_trail` that returns a fixed trail.
One crumb written bare is refused where the view is
declared. `page_trail` holds the trail's crumbs from `PLUGIN_API_VERSION` 7.

A block a frame does not list is the host's. An override of it is refused,
rather than silently ignored the day the frame stops rendering it.

A data table is declared whole in the view, as an `hq_sdk.tables.DataTable`
of `TableColumn`s and `Row`s of `Cell`s, and drawn by `{% data_table table %}`,
so its shape is in the HTML on first paint. No template writes a `<td>` or a
`<th>`: HQ's template loaders refuse one, as they do each shape the table at
the end of this section names.

```python
def _row(note: Note) -> Row:
    filed = Cell(f"filed as {note.slug}", shows="more", dot=True)
    return Row((Cell.of(record_link(note)), Cell(moment=note.written_on, form="day", parts=(filed,))))


notes = DataTable("Notes", (TableColumn("Note"), TableColumn("Written")), tuple(map(_row, Note.objects.all())))
```

The table derives the width each column leaves at, by rank, from what it
holds (`TableColumn(kind=)`: `prose`, `identifier`, `numeric`, `status` or
`control`), unless one says `drop=`; the column that names the row and a
`key-col` never leave. A cell says what it holds (a link, an entity, a
moment, an amount, a state), what follows it on its line (`parts`, each after
a space or its `dot`) and its lines beneath (`lines`); `shows="more"` keeps a
part for the row's open line. Where a row holds anything back, the table
draws its toggle. `region` says what it draws with no rows (`empty`) and the
box it fits; a table's `rows` or its `groups` of rows stand under its headings.

A row edited on the page declares its editor on the cell
(`Cell(editor=RowEditor(form, row.pk, label="Correct distance", action=url,
verb="Save distance", initial={"distance_miles": row.miles}))`). It draws a link
to the page with that row's editor open (`?edit=<key>`). On that page the
table moves the form into the line beneath the row and opens the row, with
script or without. `form` is the one form the view declares for the table. It
is drawn for the open row alone, with the values given by field name, or as
it was sent when it is bound, and its ids carry the row's key. With script
the link, the form and its Cancel are answered in the table's region. The
form posts `next`, the page with the editor closed, for the view to return to.

A state is `{% status state %}`, a pill said in sentence case in the tone of
the words it leads with: a `Phrase` or a `Toned` member carries its own. With
`pill=False` it is the words in their tone alone, as a figure that says which
way it went (`{% status change pill=False %}`). `tone=` is written only as one
value with the words, a quoted tone beside quoted words (`{% status "Problem"
tone="attention" %}`) or the tone of the value the words are read from
(`{% status verdict.label tone=verdict.tone %}`); the tag refuses any other.
Neither is written by hand: the pill and tone classes are not public.

`PLUGIN_API_VERSION` 10 retires the `|sortable` filter and the `num-col`,
`pill*` and `worth*` classes, each derived or drawn by the host.

No template draws by hand what a shared part draws. The table at the end of
this section names each such shape (a `<section>`, a heading, a fold, a form
that writes, a notice and the rest) beside the part to write instead. HQ's
template loaders refuse a template that draws one as it loads, with its line
and what to write (`hq/platform/core/hand_drawn.py`), and `hq plugin check`
reads every template of the extension the same way. A literal a host filter or
tag refuses (a `counted` phrase without its plural, a `when` form, an icon the
sheet lacks, a value outside an option's choices) fails the same way as its
template loads, read by the function its parameter declares
(`hq/platform/core/template_literals.py`).
`PLUGIN_API_VERSION` 11 retires `{% section_head %}`, whose head
`{% section %}` draws, and publishes `partials/_icon.html`.
`PLUGIN_API_VERSION` 12 retires the classes a page drew by hand before the
shared parts drew it: `chart-card`, `danger-link`, `domain-head`,
`domain-head-copy`, `domain-stack`, `field-row`, `figure-hero`,
`figure-hero-note`, `figure-stats`, `finding-evidence`, `pie-chart`, `pie-row`
and `section-period`.
`PLUGIN_API_VERSION` 13 retires `{% title_meta %}`'s `element` option: its
parts are always `<li>` elements.
`PLUGIN_API_VERSION` 14 retires `partials/_line_chart.html` and
`partials/_stacked_bar_chart.html`: `partials/_chart.html` draws either chart.
`PLUGIN_API_VERSION` 15 retires `hq_sdk.audit`'s `audit_operation` and
`operation_context`: the runner that runs a capability or a job binds its rows.
It also retires `hq_sdk.capabilities.StrictCommand`: a command is a frozen
dataclass or a TypedDict, and a bound on a field (a length, a range) is an
`Annotated[..., Field(...)]` HQ applies as it validates.
`PLUGIN_API_VERSION` 16 retires `{% post_button %}` and the `btn` class:
`{% button %}` draws every control that looks like a button.
It also retires a region's `room=` and a list's `table_room`: the browser
sizes every column. And it retires `Principal.require`'s `capability=`
keyword: it takes any number of capabilities, by position.
`PLUGIN_API_VERSION` 18 exports `NonEmpty` and `RequiredText` from
`hq_sdk.capabilities`: a field that must hold something says so through them,
never `min_length=1`, and its schema says `minLength` (`minItems`).
It also retires `ResourceSpec`'s `row_type`: a list declares `item_type`, the
TypedDict one item is whole, and answers no key beside it; `list_fields`
names the ones a list keeps by default, every key of the item where it names
none. And it retires `ResourceSpec`'s `list_handler`, `list_query_type`,
`item_type` and `list_fields`: a list read is one `listing=ListRead(reader,
query, item, fields=...)`, so none of them can be declared without the
others. It also exports `with_query` from `hq_sdk.web`, the one way an
address gets a query, and `{% with_query url name=value as named %}` is its
template form: `hq plugin check` refuses a query added by hand. It retires
`{% table_heading %}`'s `gutter` option too: the region keeps the gutter in
the column that names each row wherever a row can hold anything back.
`PLUGIN_API_VERSION` 20 retires `{% stack_list %}`, `{% dot_list %}`,
`{% prose_list %}`, `{% link_chips %}` and `{% title_meta %}`: `{% list
kind=... %}` draws every list, and the classes `code-list` and `address-list`
are its `codes` and `labeled` kinds.
`PLUGIN_API_VERSION` 21 retires `hq_sdk.capabilities.capability_registry`:
one command is `command_spec(name)`. It also retires
`hq_sdk.testing.unclosed_template_comments`: the host refuses a template with
a comment left open as it loads. It keeps only the exports an extension
imports, so `hq_sdk.site` goes, and so do `audit.Steps` and `Timing`,
`capabilities.ON_ITS_PAGE`, `CommandAbout`, `CommandFact` and
`capability_spec`, `pages.Ask` and `Page`, `plugin.Do` and `Run`,
`reads.passed`, `present` and `since`, `references.Mention`, `Mentions`,
`ReferencePickerMixin` and `referenced_by`, `resources.ResourceQuery`,
`tables.TableQuery`, `testing.Element` and `undefined_style_classes`,
`ui.Dot`, `Dots`, `PageNavigation`, `PageSection` and `ago`, and
`writes.CapabilityDeleteMixin`.
`PLUGIN_API_VERSION` 22 retires the queryset table mixin of `hq_sdk.tables`,
with its own filter, sort and toggle declarations and its projected rows, and
`hq_sdk.resources`' ranked query and its text and status filters: a list page is
`hq_sdk.tables.ListPageMixin`, drawing one page of its resource's list read,
whose sorts, filters, toggles and search the `ResourceSpec` declares once.
`PLUGIN_API_VERSION` 23 retires `Kpi`'s `singular` and its int value: a figure
that counts takes a `hq_sdk.ui.Counted` as its label, as a dashboard card does.
`PLUGIN_API_VERSION` 24 retires `{% table_region %}`, `{% table_heading %}`,
`{% row_group %}`, `{% row_actions %}` and `{% row_toggle %}`: a table is
`{% data_table table %}` of a `DataTable`, which draws every heading, group,
row and control, and `hq plugin check` refuses a `<td>` or `<th>` written by
hand.
`PLUGIN_API_VERSION` 25 retires `hq_sdk.plugin.Finding`'s `compose_target`,
`compose_targets`, `deployment`, `deployments`, `update_targets` and
`reviewed_updates`: a finding offers no Compose deployment of its own.
`PLUGIN_API_VERSION` 26 makes `Finding`'s `under_way` the `Standing` of the
work under way on it, or None, in place of a bool: its row says where that
work stands and links to its page.
`PLUGIN_API_VERSION` 35 retires `Kpi`'s `tone` and `detail_tone`, `Answer`'s
`tone`, a dashboard card's `status`, `{% fact %}`'s `tone` and
`status_pill`'s `tone`: words in a tone are a `hq_sdk.ui.Phrase`, the words
and their tone as one value, so a fact or a state is drawn only in the tone
of the words it leads with.
`PLUGIN_API_VERSION` 36 retires `line_chart`'s `in_order`: a chart of events
whose order is the question passes `steps`, each event's name by the instant
its readings are dated by, and draws each one step after the one before.
`PLUGIN_API_VERSION` 37 retires the `now` of `reached`, `whole`,
`freshness` and `when`: each reads the one clock a derivation is made at,
which a test holds with `derivation_testing.frozen`.
`PLUGIN_API_VERSION` 38 retires `NotRead`'s `after`: a value never read
says when its first read comes in `due`, where that is known.
`PLUGIN_API_VERSION` 39 retires `hq_sdk.reads.whole`: an age is worded
where it is drawn (`hq_sdk.ui.when`), and a threshold is asked of `reached`.
It also retires `CadenceWeek`'s `hit` and `no_data` for one `state`,
`"hit"`, `"miss"` or `"no-data"`, so a period cannot be both.
`PLUGIN_API_VERSION` 40 retires `hq_sdk.audit.Subject`: `register_audit`'s
`subject` returns a `Reference`, which carries its own kind. It also
renames `Finding`'s `explanation` to `gist`, what was read of this one
(its row's line under the title), and retires `PageAction`'s `to_row` and
`opens_row`: a row's control is a press or a link to another page.
`PLUGIN_API_VERSION` 42 retires `PluginIntegration.attention` for
`findings`, the domain's `FindingRule`s, and moves `Finding`, `Notice` and
`opens` from `hq_sdk.plugin` to `hq_sdk.findings`. `hq_sdk.references.dangling`
becomes the rule `links_to_nothing`.
`PLUGIN_API_VERSION` 43 gives a record's pieces the host's own:
`hq_sdk.writes.CommandFormPage` for its create and edit page,
`hq_sdk.rules` for its row rules, `hq_sdk.findings.Does` for a finding's
press, `Finding.about` with `hq_sdk.references.reference_to` for the record a
finding is about, and `{% open_problems %}` and `{% record_history %}` for a
record's page.
`PLUGIN_API_VERSION` 45 makes `hq_sdk.calendar.events_about` read many rows
at once, answering each with its events, and adds `hq_sdk.calendar.plant_calendar`
for a demo and `hq_sdk.capabilities.RecordId` for a row's id.
`PLUGIN_API_VERSION` 46 adds `hq_sdk.writes.CommandPress` and its `Answer`,
and the plugin check refuses a view that takes a POST outside `hq_sdk.writes`.

A notice is `{% notice tone=... title=... %}body{% endnotice %}`, with a
title the page composes as its `{% title %}` part after the body
(`notice` in [Shared UI](Shared-UI.md#each-parts-rules)). Its classes (`notice`, `notice-*`) are the host's, so
`hq plugin check` refuses one written by hand.

A list page declares the same through `TableColumn(kind=)`, its
ranks derived from the columns unless one says `drop=`.

A list page is `hq_sdk.tables.ListPageMixin` over a `TemplateView`. It names
its `resource` and its `table_columns`, and draws one page of that resource's
list read, as `list_resource` answers the API and MCP, so a page and an
agent read the same rows. Which rows is the `ListRead`'s alone
(`hq_sdk.resources`): its `sorts` (`ListSort`, a column's two with
`ListSort.both`), `filters` (`ListFilter`) and `toggles` (`ListToggle`, each
with the example that shows what it keeps), and the spec's `search`
(`hq_sdk.search.SearchDefinition`) for the page's `q`. The reader takes a
`BoundedQuery` and answers `hq_sdk.resources.listing(rows, serialize)`, which
searches, narrows, orders and cuts the page. A column that sorts names a sort
the read declares both ways. A page adds what only it says of a row by
overriding `row(item)`, or draws each row from its record (a form, a field the
item leaves out) through `records(queryset)`, which reads the page's records
in one query, in the list's order. It reads within some values of a filter
through `scope()`.

A form renders as `{{ form }}`, and one field as `{{ field.as_field_group }}`.
HQ's form renderer draws every field in its own markup, with the help text and
errors the control's `aria-describedby` names, and a checkbox inside its label.
The page draws `form.non_field_errors` where it says them.

A form whose fields stand one to a row of a table is
`{% include "partials/_form.html" with form=form table_body="example/_rows.html" verb="Save" %}`:
the form declares a field for each row, named by the row, and the template
draws the table, each row's cell drawing its field with
`{% include "partials/_row_field.html" with field=row.field only %}`.

A form that posts carries `{% write_token %}` where Django's own form carries
`{% csrf_token %}`: the CSRF field and a retry key drawn for that drawing of
the form. A view runs its write one way, through `hq_sdk.writes`: a page that
posts its form is `CapabilityCommandMixin` with Django's `FormView`, naming
the command it `submits`, a record's create or edit page is
`CapabilityFormMixin` or `CommandFormPage`, and a control's press on a route
with no page of its own is `CommandPress`, which takes a POST alone, names
the page it goes back to (`success_url_name`) and answers as its `answers`
(`hq_sdk.writes.Answer`) says. The plugin check refuses any other routed view
that takes a POST, naming each by its route and class
(`test_architecture_pages`, as it holds the host's). Each acts as the signed-in person
under that key, so the form sent twice acts once; HQ refuses a change from the
browser that posts no key. What a write that ran says is its answer's
`message`, which the handler words once and every door carries: the view puts
it on the next page's messages and says nothing of its own
(`PLUGIN_API_VERSION` 15 retires `WriteMessages` and `CommandFormMixin`'s
`success_message`). A refused answer is drawn on the form again, each detail
beside its field, at the refusal's status, and a form sent with what it
refuses answers 400.
A service refuses in words the person reads by raising
`hq_sdk.capabilities.InputError(sentence)`, a sentence the extension wrote
(`PLUGIN_API_VERSION` 13), and a record the call names that is not there by
raising `hq_sdk.capabilities.RecordNotFound(sentence)`, answered `not_found`
(`PLUGIN_API_VERSION` 20). Neither sentence names what the caller sent. Any
other exception's text stays in the log, and the person reads that the
capability could not be executed.
A test that posts a form without opening its page first sends
`hq_sdk.testing.form_keyed(data)`.

A record's create and edit page is `hq_sdk.writes.CommandFormPage`, as the
host's own are, over a `CreateView` and an `UpdateView`. Its form is derived
from the command its create sends (`creates`), so each field says what that
command says of it at every door, and an edit opens on what the update
(`updates`) keeps of the record. It names no `form_class`: the class refuses
one as it is made. The view names `result_key` and `identity_attr`, how the
answer nests the record and the field its commands target it by,
`listed_route`, where Cancel leads from a new one, and `field_order` where
the command's order is not a person's. It closes with the create's words, or
Save changes, on `form_page.html`. A single-row record, whose update takes no
target, is one `UpdateView` naming the one command as both: it opens on the
row, or as the set-up while none is stored, and returns to the row's
`get_absolute_url`.

A rule one row must keep on its own is a `hq_sdk.rules.Rule` in the model's
`Meta.constraints`, never a refusal written in its service: the database
refuses a row that breaks it, whoever wrote the row, and `full_clean` and the
command that writes its field say its `violation_error_message` beside that
field. `has_text(field, name, message)` holds a text to a character besides
spaces, and `one_of(field, choices, name)` a column to the values its
`models.Choices` declares. A migration names a rule by `hq_sdk.rules.Rule`.

| A form field may set | To |
| --- | --- |
| `wide = True` | take the whole row |
| `change_effect` | the sentence saying what changing it causes |
| `confirms = True` | close the form as the callout a submission is confirmed in |

Extension templates supply domain content; HQ owns layout, tokens, responsive
rules, accessibility states and visual change. A class, partial or hook an
extension needs and this contract lacks belongs in HQ first; copying host CSS
or markup into an extension is a contract failure. The rules the classes follow are
each part's, in [Shared UI](Shared-UI.md#each-parts-rules), and those across parts are in [Design](Design.md).

An extension's test asserts what it composed from them
(`f"Due in {span(days)}"`), or reads a page through `hq_sdk.testing.plain`,
which reads the host's no-break spaces as spaces. It never writes the host's
words or markup out itself: what a page says and links to is read through the
host's markup reader in `hq_sdk.testing` (`text`, `texts`, `links`, `hrefs`,
`elements`, `select`, `within`, `with_class` and `all_elements`), which
reads a page as a browser does.

An amount is written by `{{ amount|money }}` in a template and
`hq_sdk.money.money` in Python:

| Form | Written |
| --- | --- |
| Default | "$1,234.50", a true minus sign before the dollar |
| `money:"whole"` or `cents=False` | a figure that is scanned |
| `plus=True` | a change signed either way |

A debt is a negative value. No extension writes a sign of its own, since the
host holds the sign to its figure so a line never ends between them.

A figure with its unit is written by `{{ miles|measured:"mi,2" }}` in a
template and `hq_sdk.ui.measured(miles, "mi", 2)` in Python: "4.25 mi",
"1,250 ft", "12%". The count after the comma is how many decimals, rounded
half away from zero; a negative count gives them only to a figure that is not
whole. Left out, the figure is written as it came. Zero is a figure, and only
None and the empty string are the missing mark. The sign is the host's, so
`plus=True` signs a change and a figure that rounds to zero is never negative.

A figure whose magnitude is not a number and a unit (a pace, "1:15/mi") takes
its sign through `hq_sdk.money.signed_number(value, figure, plus=...)`.
`figure` writes the magnitude in its own units, and the host puts the sign
before it by the rule an amount follows. So a value that writes as zero is
never negative.

An overview says what it is built from by putting
`hq_sdk.pages.built_from(plugin.id)`, a link to the project that names the
extension's repository, in its context as `built_from`; `page.html` draws the
line after the page.

A list extends `list_page.html` and declares its empty state on the view, never
in its template:

| On the view | Says |
| --- | --- |
| `table_empty` | what an empty list means ("No vehicles yet.") |
| `table_empty_why` | a sentence beside it |
| `get_table_empty_remedy()` | returns an `hq_sdk.tables.Remedy`, where the page's lead action is not what fills it |

HQ draws the one empty state, and the "nothing matches" state of a filtered
list, from those.

The table `{% data_table %}` draws keeps its headings visible through long
result sets with sticky cells, and the table stays the one semantic and
interactive source.

### What a template prints

A `{{ value }}` in an extension's templates prints text, markup, a number
(not a flag), a UUID or a path. Anything else is refused: a flag, None, a date
or a length of time, a mapping, a list, bytes, a plain enum member, a model
instance or any other object.

The view or projection says it in words first: `when` or `when_day` for a
moment, the missing mark for nothing, a count, a name. The same holds for
`{% firstof %}`, `{% cycle %}`, the translation tags and a `simple_tag`'s
result. Text always prints as it is, even text that looks like a date.

Under test and with DEBUG a refusal raises `Unprintable`, naming the template
and line, so an extension's suite finds it. In production the page prints the
missing mark and logs the value's type and place.

The host holds only its own and its extensions' templates, so Django's widgets
and other third-party templates print as they always have. The rule arrives
with `PLUGIN_API_VERSION` 5.

## Outbound work

A request never waits on anything outside the process. While one is served, HQ
refuses every connection, name lookup, subprocess and sleep, whichever library
makes it. So a view or capability handler that calls a provider raises
`OutboundInRequest` before the call leaves
([Architecture](Architecture.md#what-a-request-waits-on)).

An extension does not start threads or poll to get round that. It declares the work, and HQ runs it:

```python
from hq_sdk.outbound import Failed, OutboundWork, ask


def look_up(progress, *, subject, principal):
    progress("Asking the registry.")
    listed = registry.read(subject)  # the network call
    if listed is None:
        raise Failed("The registry lists nothing for this note.")
    Note.objects.filter(slug=subject).update(listed=listed)
    progress(f"The registry lists {len(listed)} entries.", force=True)
    return {"seen": len(listed)}


def outbound_work():
    return (
        OutboundWork(
            "notes.lookup",
            "Look up a note",
            "Ask the registry what it lists for one note.",
            "notes.write",
            look_up,
            subject_label="Note",
            verb="Look up",
        ),
    )
```

`"Look up a note"` is the work's `label`, what its job, audit entry and
command are called; `verb` is what its button and toasts say, and defaults to
the label. `ask()` takes no words of its own.

`PluginIntegration(outbound=outbound_work)` is the one declaration. HQ derives
the rest:

| Derived | What it is |
| --- | --- |
| The job | `run` is called on a job's own thread, where reaching out is allowed. One job of a name is live at a time, held by the database, so a second press or caller starts nothing. |
| The capability | `notes.lookup`, with the subject as its target. The API, MCP, the command center and `hq_call` ask through it with the same authorization, approval policy and denial record as any command, and are answered at once with the job's id. A command line waits for the work, because nothing there outlives the command. |
| The route | The control posts to `jobs:ask`, and while the job is live its page asks for it again as jobs change. The extension has no URL, view, template or script for either. |
| The control | `ask("notes.lookup", note.slug)` is the shared Ask (`partials/_ask.html`), in the work's own words, standing as the stored job does: live work is followed, failed work says why until asked for again. It may stand among a page's actions. One query. |
| The audit entries | Who asked, how it ended, how long it took, and the `seen`, `created`, `updated` and `skipped` counts the work returns. |

The page shows what is stored and puts the control beside it:

```python
context["lookup"] = ask("notes.lookup", note.slug, refresh="#note-listing")
```

```django
{% include "partials/_ask.html" with ask=lookup %}
```

`refresh` names the part of the page the result shows in, fetched again when
the work ends; without one the page loads again.

Work that is not about one record can run on a cadence. Declared with
`every=timedelta(days=1)`, it is done by the host once that long has passed
since it last succeeded: HQ starts each piece as its cadence comes round, as
its own job, recorded against HQ's scheduler. A failed attempt is not a
success, so it is started again an hour after it ended. Such work keeps a
reading current, so its button says Refresh, as every read again does, and it
declares no `verb`.

Work only HQ starts is declared with `offered=False`: no capability,
control or route offers it, so its `effect` and `required_capability` go
unread. The host declares its own background work this way, and only that
work is what a host unit may ask for by name.

An extension ships no systemd unit for this, and the host removes any
`severino-hq-*` unit it did not ship.

Three rules keep the work honest:

- **Store, then say.** The work writes its result where the page reads it and
  ends with a sentence (`progress(..., force=True)`), which the control shows
  when done. A failure the operator can act on is `Failed("...")`: the sentence
  is shown where the work was asked for and nothing stored is touched. Any
  other exception is a fault: the job says its kind, and its traceback is in
  HQ's log alone.
- **Refuse from what HQ holds.** `refuse(subject)` returns why the work cannot
  be asked for now, or `""`. Every control for the work is drawn unusable with
  that reason: its `ask`, and any link HQ offers to its command (a connection's
  row, a topology node, a remedy). So a page draws nothing of its own for it.
  An ask is refused with that reason before a job is recorded. `refuse` runs
  inside requests, once per subject in each, so it reads the database and
  nothing else.
- **One at a time is the duplicate guard.** Work that costs money or is not
  idempotent at the provider relies on the one-live-job rule, not a check of
  its own. A name is the unit: declare two names for two things that may run
  together.

A management command a timer runs calls `run_now("notes.lookup",
principal=...)`: the same job row, rule and audit entry, run to its end on the
calling thread. It is refused inside a request.

The SDK exports nothing that enters one of HQ's declared outbound exceptions or
leaves the request, and a test holds that. A credential the work uses is still
read by the web process; a job changes when the call is made, not who holds the
credential.

In an extension's tests, two helpers hold the rule. `example_hq_plugin` and
`hq/platform/application/tests/test_outbound_work.py` show both.

| Helper | What it does |
| --- | --- |
| `hq_sdk.testing.held_jobs` | records each job a request starts, and holds its work until the test calls `run()` |
| `hq_sdk.testing.reaches_out()` | called from a network double, makes the double subject to the rule, so a test that drives a view proves the view answered without reaching out |

## Derived reads

What an extension contributes to a page many domains share is derived once per
change, by the host. HQ asks `dashboard`, `overview` and each calendar
source's `events` through a derivation of its own,
`extension.<plugin id>.<provider>`, and its finding rules through
`extension.findings`, for each set of capabilities a reader holds
([Architecture](Architecture.md#derived-once-per-change)).

The answer is kept until a table the provider was seen to read is written.
Every request in between is answered from what is stored. After a write, the
answer is derived again before the next request asks.

An extension does nothing to be kept, and keeps three rules so what is stored
is true:

- **Answer from rows, the clock and the demo switch.** HQ sees the tables a
  provider reads and counts every write to them. It cannot see a module-level
  cache, a file, the environment or the signed-in person, so an answer that
  depends on one of those is served to a request it is wrong for.
- **Return a value that pickles and compares equal.** Dataclasses, dicts,
  tuples, dates and decimals do; a lambda, a generator held in the value, an
  open file or a lazy queryset does not. An answer that cannot be kept is
  derived on every request, and the log says so.
- **Read the clock through `hq_sdk.reads`.** `today()` is the local day and
  holds the answer until local midnight; `reached(moment)` says whether a
  moment has come and holds the answer until it. An age is drawn through
  `hq_sdk.ui.when` or `when_day`, worded afresh each time the answer is read
  back. A window of days is `today()` and `day_span`. HQ cannot see Django's
  clock read directly (`timezone.now()`, `localdate()`) or `date.today()`, whose
  answer stands until a write.

`hq_sdk.testing.providers_derived_again(plugin_id)` holds an extension to them:
with its records in place, it names every provider not answered from what is
stored, or derived again within a minute because it words an age as text.

```python
def test_every_provider_is_answered_from_what_is_stored(self):
    self.assertEqual(providers_derived_again("example.notes"), [])
```

`hq_sdk.reads` is for an extension's own pages. `read_once` shares one read
among the functions assembling a page. `derivation` keeps a fact of the
extension's own across requests, by the same rules:

```python
from hq_sdk.reads import derivation, today


@derivation("example.overview", reads=("example.Session", "example.Goal"))
def overview():
    return _summarize(as_of=today())
```

HQ counts writes to every model table in the writing transaction, an
extension's included, so nothing is invalidated by hand and nothing is served
older than its rows. Asking `today` or `reached`
also derives the answer again when one of them would change. An extension keeps
no process-level cache, `cache.set` or timestamp table beside this; the
extension check refuses `django.core.cache` in its source.

A write that changes every one of them at once, such as an import, calls
`derive_after_commit(plugin.id)`. Once its transaction commits, each
derivation of the extension asked with no arguments, its own and the host's of
its providers, is derived and stored in the writer's own process, so no request
after the write derives one.

A test of an answer that turns on the day holds the clock those reads ask with
`with hq_sdk.testing.frozen(moment):`, which holds the derived cache's expiry
too. Patching `timezone.now` misses it.

### How old a reading may get

A kind of reading has one `ReadCadence`: how often it is read (`every`) and
how old it may get before it is out of date (`stale_after`). The host declares
its own kinds; an extension declares its kinds in `PluginIntegration.cadences`,
each kind with the function that answers its cadence, and keeps no staleness
constant of its own. Every surface judges a
reading with `hq_sdk.reads.freshness(kind, observed_at)`: current, due once
`every` has passed, stale once `stale_after` has, or never read. A connection
instance's `kind` is judged the same way on the Connections page.

```python
def readings() -> ReadCadence:
    return ReadCadence(timedelta(days=1), timedelta(days=4))


def cadences():
    return {"example.readings": readings}


reading = freshness("example.readings", latest)
```

A kind's function is called only as that kind is judged, so a cadence may
follow a setting a person changes, and no other kind's judgment reads it.
Composition refuses a kind the host declares, a kind two extensions declare,
and an answer that is not a `ReadCadence`.

## References

A record names a thing in HQ one way, whoever owns either end. A reference is
the text `kind:identity`: `machine:lab-1`, `zone:example.com`, `asset:<slug>`,
`project:<slug>`, `expense:<id>`, a certificate by its registry kind and key, or
a row of a model by that model's label and key. `hq_sdk.references` is the
whole surface:

```python
from hq_sdk.references import CERTIFICATE, Referable, ReferenceField


class Note(models.Model):
    title = models.CharField(max_length=200)
    review_on = models.DateField()
    # What the note is about, and what it was called when this was saved.
    about = ReferenceField(
        kinds=("asset", "zone", CERTIFICATE),
        heading="Notes",
        shows=("title", "review_on"),
        note="review_note",
    )
    about_name = models.CharField(max_length=200, blank=True, default="")

    # Other records may refer to a note.
    referable = Referable(shows=("title",), requires="notes.read")
```

- **A reference is two columns.** The `ReferenceField` and a text column of the
  same name ending `_name`. A migration sees two plain text columns. The system
  check fails a field without its name column or its `heading`.
- **What it may name.** `kinds` lists them; `role` takes any model that
  declares that role; neither takes anything HQ names, less the kinds in `but`.
- **Being referred to.** A model with `referable = Referable(...)` and a
  `get_absolute_url` is a kind of its own, named by its model label. `requires`
  is the capability a viewer needs before a row is named to them: without it
  the picker does not offer the kind and a page shows nothing for the
  reference. `role` lets a host field take the model without naming it.
- **Showing one.** `{% reference note "about" as thing %}` then
  `{% entity thing %}`. A reference that names nothing is its stored name as
  plain text, never an error.
- **Both ends.** `{% referenced_by note %}` on the note's page lists every row
  of every installed model that names it, each under its field's `heading`, in
  one statement. `shows` are the columns a line is built from: its link is
  `str(row)` to `row.get_absolute_url()`, and `note` an attribute that says a
  few words beside it.
- **Writing one.** A command field marked `Refers` is the shared picker. A
  save through `full_clean` stores the name and
  refuses a new reference that names nothing. A sync that copies records in
  stores what `as_stored(text)` answers, which keeps one that names nothing.
- **Naming a row in Python.** `reference_to(row)` is the reference to a row
  of a model that declares `referable`, what a finding is `about`.
- **Events about a row.** `Referable(in_feeds=...)` reads each event of a
  subscribed calendar and answers the identity of the row it is about, or ""
  ([Subscribed calendars](#subscribed-calendars)).
- **Reporting one that names nothing.** Declare
  `links_to_nothing("notes-link-to-nothing", Note)` among the domain's finding
  rules: one finding per row, told to its reader, and about the row where its
  model declares `referable`, so the row's page draws it.

A record's page draws what HQ derives about the record with three public
parts, as the host's record pages do: `{% open_problems %}` for what is open
about it (found by the page's own address), `{% referenced_by row %}` for
what names it, and `{% record_history row %}` for its latest changes, read
from the audit log for a model `hq_sdk.audit.register_audit` audits.

## Calendar sources

Every domain can put what it holds on HQ's calendar. `calendars` returns
`hq_sdk.calendar.CalendarSource` values; each names a stream of dated things the
domain already holds and answers `events(first, last)` with every
`CalendarEvent` touching those days. The calendar composes every domain's
sources, stores none of them, and lists each in the operator's calendars,
checked or unchecked by their own choice.

```python
from hq_sdk.calendar import CalendarEvent, CalendarSource


def calendar_sources():
    return (
        CalendarSource(
            id="notes.reviews",
            label="Note reviews",
            events=reviews_between,
        ),
    )


def reviews_between(first, last):
    for note in Note.objects.filter(review_on__range=(first, last)):
        yield CalendarEvent(f"note:{note.pk}", f"Review {note.title}", note.review_on, url=note.get_absolute_url())
```

A source keeps four rules:

- **Derive, never copy.** Read what the domain holds; the calendar is a view,
  not a store. An event links to the record it came from.
- **One pass per window.** `events` is called once per view; a query per day is
  a bug. Hold it with a query-count test over a short and a long window.
- **Say only what is true.** An event's `state` (`done`, `planned`, `missed`)
  is a claim; a day the domain cannot speak for emits nothing.
- **Mind the noise.** History (what happened, rather than what is coming)
  starts unchecked (`shown=False`), as does any source an operator would not
  want on the month until asked, such as a course's sessions; a dot
  (`mark=True`) is for what is many a day and read by color.

`ends` is exclusive, as in iCalendar: an all-day event over the 3rd to the 5th
ends on the 6th. A timed event's `starts` is an aware datetime. An event with
no title is named by its `detail`, else "Untitled"; one whose range or state
the calendar cannot draw raises where it is built under strict printing, and on
a served page is logged and drawn at its start. `slot` keeps a
color the domain's charts already use; otherwise the calendar deals one.

The calendar page is the host's. An extension may place a host page in its own
navigation group by naming its route, `NavigationItem("Calendar",
"calendar:month", "calendar", 11, "Notes")`; where none does, the host lists it
in its own place.

### Subscribed calendars

An operator subscribes HQ to any iCalendar feed (a school's, a work calendar,
a team's schedule) by its address. The host fetches, parses, stores and links
the events; an extension never does, and reads them as it reads any other
source.

| Piece | Where |
| --- | --- |
| The subscription: a name, its address sealed | a `calendar.subscription` record (`provider_adapters/calendar.py`), its one `SealedSecret` slot `calendar:address` |
| Its commands | `calendar.subscription.create`, `.update` (the name), `.refresh`, `.delete` (`hq/domains/calendars/feeds.py`) |
| The read | the `calendar.feed` reading (`observations/calendar.py`), taken by the controller (`controller/providers/calendar_feeds.go`) on its clock (`every`, an hour) or on Refresh |
| What the controller is told | `calendar_feeds` in the registry's answer: each subscription's key and its address still sealed, and whether a read is due (`feeds.plan`) |
| The events | `FeedEvent` rows, written from each stored reading (`feeds.swept`, the calendar section's `swept`) |
| On the calendar | one source per subscription, `calendar.<key>`, on My Calendar and the agenda (the `calendar` resource's list, which takes `source` to read one, and names each event's `id`) |
| Its page | `calendar:feed`: when the feed was last read, why the last read failed, the events ahead, and Refresh, Rename and Remove |
| What an event is about | `FeedEvent.about`, a reference a referable kind's `in_feeds` names, listed on that row's page under "On the calendar" |
| A demo's calendar | `plant_calendar(name, events)`, a subscription with no address and its events |

**Linking an event to a record.** A referable kind declares `in_feeds`, a
function from a `hq_sdk.calendar.SubscribedEvent` (the calendar's name and the
event's title, location, link and UID, all the feed's own text) to the
identity of the row it is about, or "":

```python
from hq_sdk.calendar import SubscribedEvent, events_about
from hq_sdk.references import Referable

CODE = re.compile(r"\[([A-Z]+-\d+)\]")


def course_of(event: SubscribedEvent) -> str:
    found = CODE.search(event.title)
    return found.group(1).lower() if found else ""


class Course(models.Model):
    slug = models.SlugField(unique=True)
    referable = Referable(key="slug", in_feeds=course_of)
```

Each read stores, on each event, the reference to the row the first kind (in
the order of their kinds) names that exists, with its name; an identity no
row has links nothing, and the next read links it once the row exists. The
function runs on text a stranger wrote, so it only reads it: it answers an
identity, and the host checks that against the kind's rows. `{%
referenced_by course %}` then lists the course's events under "On the
calendar", each to its day. `events_about(courses)` reads the events of
many rows in one query, so a page or finding over every course costs the same
as one: it answers each row with its events from today on as `CalendarEvent`s,
nearest first, every row a key. An extension that draws those events as a
source of its own declares it `shown=False`, so they are on the month only
once the operator checks it.

**A demo's calendar.** An extension's demo plants a subscribed calendar with
`plant_calendar(name, events)`, inside `seeded_by_hand` as its other records
are: a `calendar.subscription` record, and each `CalendarEvent` stored as a
read stores it (its `id` the UID, its `detail` the location), linked by every
kind's `in_feeds`. It seals no address, so the controller is told of no feed
to fetch. Its events are synthetic, from invented codes and titles.

**Parsing** runs on the side that fetches, in the controller, with
[emersion/go-ical](https://github.com/emersion/go-ical), the parser go-webdav's
CalDAV client uses, and its recurrence sets (teambition/rrule-go): a repeating
event is expanded to its occurrences, less its `EXDATE`s, with each
`RECURRENCE-ID` replacing the occurrence it moves. A zoned time is sent in
UTC, a floating one with no zone (HQ reads it in its own), and a day as a
day. A cancelled event, one with no UID and one with no start are left out.
Each record carries the subscription's key, the UID and, for an occurrence,
when it starts, which together key a `FeedEvent`.

**Security.**

- **Who adds one.** A principal holding `write_calendar` and
  `manage_infrastructure`, since adding one makes the controller reach out;
  renaming takes `write_calendar`, removing `delete_calendar`, and Refresh
  `read_calendar` and `manage_infrastructure`, as every Refresh does. An agent
  acting for a person holds no more than that person.
- **Where the address lives.** A feed's address carries its token in its
  query, which a declared connection refuses, so it is a secret: sealed to the
  controller as it arrives (`set_secret`), never stored in the clear, never
  shown again, and kept out of every answer and audit row. HQ refuses the
  command without the controller's sealing key. Only the controller opens it,
  and the mask strikes it from every log and report; a refusal names what
  failed, never the address. The generic resource writer cannot make a
  subscription (`withheld`), so none exists without its address.
- **What a feed can reach.** The controller fetches an https address alone
  (`webcal` is taken as the https it stands for), follows at most three
  redirects, each https, and dials only public addresses: the check is on the
  address dialed, after the name resolves, so neither a name pointing inward
  nor a redirect reaches the host, the LAN or the tailnet.
- **What a hostile feed can do.** Fill its own calendar, within bounds: a feed
  past 8 MB is refused, a repeating event yields at most 400 occurrences, one
  read keeps at most 1,000 events of a feed (the nearest first,
  `CalendarFeedEvents`), and each field is cut to its record's length. HQ
  holds 20 subscriptions at most. Nothing in a feed runs: an event is a title,
  times, a location and a link, and a link that is not http(s) is dropped, in
  the controller and again through `web_url`. A feed that fails, or answers
  with no calendar, is refused on its own; the others are read, and its last
  events stand.
- **Retention.** A read writes a feed's events as it lists them. An event it
  no longer lists goes, unless it has ended, which stays 400 days past its
  end, so a feed that lists only a recent window (an LMS keeps 30 days back)
  leaves its past on the calendar. Removing a subscription removes its
  address and its events with it.

**Trying one before production.** No server but production runs the
controller ([Development](Development.md)). The controller's half is proven
by its tests against a fixture feed (`testdata/calendar/feed.ics`), its fetch
by a test that a loopback address and every private range are refused. A
scratch server started with `SEVERINO_SEAL_PUBLIC_KEY_FILE` set to the test
key in `controller/runtime/testdata/seal/` and `--runner`, which serves the
bridge, seals a subscription to that key; the controller's reader, run against
that bridge with the test seed and the fixture feed in place of the network,
takes the plan, opens the address and sends its reading back as a sweep,
which the scratch server stores as events.

## Demo data

An extension's pages are worth looking at only with records in them, so it
ships a demo the host's showcase and standard data sets write beside the
example estate (`hq/platform/core/seeds.py`). A composed `mise run dev:scratch
--seed showcase`, `mise run dev:look --composed` and the layout gate then draw
its pages with data, its record pages included.

```python
from hq_sdk.plugin import PluginIntegration


def integration():
    from . import demo

    return PluginIntegration(demo_seed=demo.plant, demo_pages=demo.pages)
```

`demo_seed(owner)` writes the records, owned by the operator the set signs
up. `demo_pages()` names, by address, a record's page of each kind it writes:
the layout gate and dev:look's `all` read them beside the host's own, and
`DemoPageTests` in the host's `test_plugins`, which an extension's CI runs,
holds each to answering. They are declared because which records stand for a
kind (two kinds of record may share one page) is the domain's to say.
`examples/extension` is a small one.

A demo is code, not a Django fixture (`loaddata` and an app's `fixtures/`):

- **Dates sit relative to today.** A fixture's dates are fixed and go stale,
  and a page that reads the last weeks shows nothing a month later.
- **Keys are fixed.** The gate and dev:look each write the set into a
  database of their own and must meet the same pages. So a record a page names
  is keyed by a constant (a slug, a `uuid5`), never `uuid4` or an
  autoincrement.
- **It writes through the domain's own models,** so a page reads the demo as
  it reads an import, and a migration that breaks it fails the extension's own
  suite.
- **Its events read as use did.** A demo runs outside every door, so a record
  its extension audits is refused unless it is written inside
  `hq_sdk.audit.seeded_by_hand(path, at=...)`. The event is then the set's
  owner's, in the browser, one request for the page at `path`, at the moment
  `at`, as each of the example estate's events is. Outside a demo being
  written it is refused, since writing an event as somebody at a past moment
  is a seed's power alone.

Two rules keep a demo out of real data, both in `seeds.plant`, which every set
is written through:

- A set is written only into a database that holds no record of the host's
  domains, so it never merges into one in use.
- An extension's demo is written only by a development process (`DEBUG` on) or
  a test run or gate's own database. A production process refuses it, before
  anything is written, even on a new database.
