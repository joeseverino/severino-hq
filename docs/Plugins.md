# Extensions

An extension is a trusted, installable Django package that adds a domain to HQ. It
declares its integration once, and HQ derives the rest from that manifest: app
installation, routing, navigation, dashboard, search, authorization and what every
adapter shows of its capabilities.

Extensions are off by default. `SEVERINO_HQ_PLUGINS` allowlists each one as a
comma-separated `package.module:attribute` list.

```python
from hq_sdk.plugin import NavigationGroup, NavigationItem, PluginIntegration, PluginManifest


def integration():
    # Imported here, since the manifest is built before Django's apps load.
    from . import calendars, capabilities, findings, outbound, resources

    return PluginIntegration(
        capabilities=capabilities.specs,
        resources=resources.specs,
        findings=lambda: findings.RULES,
        calendars=calendars.sources,
        outbound=outbound.work,
    )


plugin = PluginManifest(
    id="example.notes",
    name="Notes",
    version="1.0.0",
    distribution="example-notes",
    source_repository="example/example-notes",
    api_version=63,  # The host's PLUGIN_API_VERSION, written as a number.
    integration_provider="example_notes.plugin:integration",
    django_apps=("example_notes",),
    url_prefix="notes/",
    urlconf="example_notes.urls",
    navigation=(NavigationItem("notes:list", 40, "Writing"),),
    operator_capabilities=("notes.read", "notes.write"),
    mcp_read_capabilities=("notes.read",),
    description="Notes, each with its author and the records it mentions.",
    navigation_groups=(NavigationGroup("Writing", "What gets written down, and where it is kept."),),
)
```

To run it locally, set `SEVERINO_HQ_PLUGINS=example_notes.plugin:plugin`, install the
package and run its migrations. `python manage.py plugins` prints what is installed as
JSON. In production the list comes from the signed lock ([Composition](#composition)).

A manifest is checked as it is built. One `DeclarationRefused` names the extension and
every field it gets wrong (`MANIFEST_CHECKS` in `hq/platform/application/plugins.py`):

- `id`, `distribution`, `source_repository`, `integration_provider`, each Django app and
  each capability match their patterns there. `name` and `version` are not blank.
- `api_version` is the host's `PLUGIN_API_VERSION`.
- `url_prefix` (`segment/`, never `/segment`) and `urlconf` are both set or both empty.
- A navigation group has a name and a description, is said once, and holds one of the
  manifest's own items.
- No capability appears twice in one list, and each MCP read capability is also an
  operator capability.

At startup HQ checks the installed set:

- No two extensions share an id, a distribution, a Django app or a URL prefix, no prefix
  nests inside another, a navigation group is described once, and no extension names a
  capability of the host's.
- Every page has its place (`hq.E120`): it is a navigation item, names the page it opens
  from in `page_trail`, or draws one record of a resource whose `web_route` lists it.
- Every navigation item's page has a static `page_title`, which names it (`hq.E121`).

Every extension view needs a session. A program uses the [API](API.md), derived from the
same commands and reads.

## The golden path

An extension imports host behavior only through `hq_sdk`, one module to a job:
`head -n 1 hq_sdk/*.py` lists them. `examples/extension` is a small whole one.

**What it writes**

- A command is a frozen dataclass or a TypedDict, which HQ closes at every depth. A
  `BaseModel`, or a type under `with_config`, is refused.
- A view names the capability it reads under in `required_capability`, one of the
  extension's own `operator_capabilities`. HQ asks for it beside the host's `read`
  before the view runs. A `RecordPageMixin` names none: it opens to whoever its
  resource's read answers.
- A view that takes a POST declares the commands it `runs`, and names a capability one
  of them requires. One that only reads drops `post` from its `http_method_names`.
- A write from a command line runs its capability through `execute_capability` with
  `cli_principal()`.
- A field that takes files is `hq_sdk.forms.FileField` or `MultipleFileField` with the
  largest file it takes. A command field that takes one in JSON carries
  `hq_sdk.capabilities.Upload`.
- A dataclass `hq_sdk` exports is filled by position only as far as its `_: KW_ONLY`.

**What the audit log records.** The runner that ran the work says who acted and in which
operation, so an extension binds neither, and a row written with nothing bound is
refused.

| To record | Call, from `hq_sdk.audit` |
| --- | --- |
| Every change to a model's rows | `register_audit`. With `required=True` a change is refused when its row cannot be written |
| The sentence one change says | `say_on_save(row, sentence)` or `say_on_delete`, before the save |
| One act over many rows | `record_operation`, once |
| An act that changes no row, such as an export | `record_event` |

- A model whose rows are about another record passes `subject=`, a function that answers
  that record's `hq_sdk.references.reference_to`. The record's page then tells its whole
  story.
- A field the code derives for itself (a digest, a counter) is `editable=False`, and
  what moves in it is not logged.

### The extension check

`mise run plugin:check -- --plugin-root PATH` from the host checkout, or
`../severino-hq/tools/pipeline/check-plugin.sh` from the package's, runs everything the
host's CI asks of a package. An extension's repository needs no workflow for it. The
check:

- reads the extension's identity from `pyproject.toml` and `src/<package>/plugin.py`,
  and fails where the two disagree;
- refuses a package with no `[tool.mypy]`, and type checks it against `hq_sdk`;
- syncs its lock, and runs Ruff, a spelling check and Django's checks, missing
  migrations included;
- refuses an import from the host outside `hq_sdk`, and `django.core.cache`, whose
  answers HQ cannot tell are stale (`tools/pipeline/extension-imports.toml`);
- holds each file to the host's own rules (`hq/platform/application/file_rules.py`),
  each of whose messages names the one way to write it. A `templates` directory is
  refused;
- runs the package's tests, and walks each of its pages, each provider and the host's
  pages with it installed;
- installs the wheel with `--no-deps` beside the host's dependencies, as production
  does.

Three habits it refuses are easy to fall into:

| Refused | Why | Instead |
| --- | --- | --- |
| A test that asserts a short word is absent from a page's markup | a CSRF token or nonce can hold it by chance | `assertNotContains(response, word, html=True)` |
| A page sentence that ends on a value and a period written by hand (`f"Renews through {registrar}."`) | the value can end in a period of its own | `hq_sdk.ui.say(t"Renews through {Quoted(registrar)}.")` |
| A query added to an address by hand | it breaks an address that has one | `hq_sdk.web.with_query` |

### The SDK's version

`lint:sdk-breaking` compares the SDK with the change's base and fails a change that
breaks a caller, unless `PLUGIN_API_VERSION` moves with it. A branch moves it once, to
main's next. An addition needs no move. What an extension must not be able to write is a
case in `tests/sdk_consumer/consumer.py`, which mypy holds.

`hq_sdk` exports only what an extension imports. `mise run audit:sdk-unused` lists each
export nothing uses.

### Renaming a capability

A capability's name follows the API's pattern ([API](API.md#names)). HQ keeps rows under
it: an operator's standing rule, and a change held for a person. A rule left under an
old name matches nothing, so the call would run at its default, and a held change could
no longer be approved. A rename therefore lands with a migration of the extension's own
that moves them:

```python
from django.db import migrations

from hq_sdk.migrations import CAPABILITY_ROWS, RenameCapabilities


class Migration(migrations.Migration):
    dependencies = [("example_ledger", "0004_entries"), CAPABILITY_ROWS]
    operations = [RenameCapabilities({"example.entries": "example.entry.list"})]
```

`CAPABILITY_ROWS` is the host migration whose rows the operation reads, so the migration
names no host app. A settled decision and the audit log keep the name they were written
under.

### The extensions' repository

One repository holds every extension a deployment composes, each its own package (its
own `pyproject.toml`, `uv.lock` and `src/<package>/`): the repository itself when its
root holds a `pyproject.toml`, and each `packages/<name>/` that holds one. The packages
at the pinned commit are the set, with no list beside them. So whoever merges the host's
pull request, whose pin carries a package, and approves its deploy is who adds it to
production.

`retired.json` at its root, a JSON list, names the ids of extensions taken out on
purpose ([Composition](#composition)).

## Admission

With `DJANGO_DEBUG` off, HQ loads an extension only as `SEVERINO_HQ_PLUGIN_LOCK` admits
it: the lock the composition wrote into the image. Its inventory must equal the enabled
manifests exactly, and each entry binds the extension's id, distribution, installed
version, host API version, repository, commit and wheel SHA-256
(`hq/platform/application/plugin_admission.py`). The lock says what the image carries.
Who made it is the image's signature, which root verifies before it runs one
([Deployment](Deployment.md#a-deploy)).

## Composition

![How the host and its extensions become one application: extensions import only hq_sdk; the host's tree pins their repository's commit, and CI builds each from it onto the scanned host image](diagrams/host-and-extensions.png)

<sup>Source: [`docs/diagrams/host-and-extensions.mmd`](diagrams/host-and-extensions.mmd), pre-rendered with [`diagram`](https://github.com/joeseverino/tools/tree/main/lib/diagram).</sup>

Production runs one image carrying every extension. The host's tree pins them all by one
commit of their repository in `composition/extensions.json`: its full 40-character hash,
or an empty one for the host alone. The secrets `EXTENSIONS_REPOSITORY` and
`EXTENSIONS_DEPLOY_KEY` name that repository and the read-only key that reads it.

A change ships by the host's pull request that moves the pin, whether or not the host
changes with it:

- **A merge to the extensions' `main` opens it by itself**, the next time Renovate runs
  here: every six hours, or at once with `gh workflow run renovate.yml`. Renovate never
  moves the pin to a `main` that lacks the commit pinned now.
- **A change that the host changes with**, or one to prove before it merges, is pinned
  by hand. Push the extensions' branch, and run `mise run extensions:pin <checkout>` in
  the host's. It pins the checkout's HEAD, once a remote branch holds it and it holds
  both their `main` and the commit pinned before.

The host's pull request then proves that commit against that host:

| CI's job | Does |
| --- | --- |
| Check extensions | runs [the extension check](#the-extension-check) on each package, leaving its tests to the next job, scans the commit's whole history for secrets, and audits each lock where the pin moved |
| Production image | builds the wheels, writes the lock, installs both onto the host image, runs the extensions' tests and the host's that read an installed registry, boots it and scans it |
| Sign | signs the composition once both passed. It alone holds the signing identity, and runs no extension code |

1. Merge it. The merge promotes the image it verified
   ([Checked once](Deployment.md#checked-once)), and its deploy waits for approval.
2. For a pin by hand, merge the extensions' branch too, before or after, with a merge
   commit, so the pinned commit stays on its `main`. A squash or a rebase leaves it off,
   and Renovate then keeps the pin.

A `PLUGIN_API_VERSION` bump is the same pull request: it raises the version and pins the
commit that targets it. To go back to an earlier set, revert the commit that moved the
pin. A fork's pull request is not composed, so its Test job checks `examples/extension`
alone.

**To take an extension out,** delete its package, name its id in `retired.json` and pin
that commit. `hq-host deploy` refuses an image that drops an extension the running
release carries unless that list names it. Once production runs without it, the entry
may go.

**What keeps the extensions private:**

- Their code runs only in containers, without the job's credentials, in jobs that hold
  no identity token.
- Each name an extension goes by is masked in the public log, and what a check, build or
  suite prints is sealed for the operator
  ([Deployment](Deployment.md#when-a-run-fails)).

HQ reports each stage on the extensions' commit as the check **Severino HQ ·
Production**.

## Contract boundary

The extension API is for trusted code that ships with a deployment. Anything else
integrates through the API or MCP. A provider holds projection logic only; domain rules
stay in the extension's own services, so its pages, commands and search cannot disagree.
`api_version` is written as a number, never the host's constant, so a host loading an
older wheel says the version is wrong. An extension's id is stable and never reused.

## The integration

The integration provider returns one frozen `PluginIntegration` of lazy, typed
callables, each a field of the class in `hq/platform/application/plugins.py`. HQ calls
only the ones a surface needs. Beside those below, `search` declares a search projection
that belongs to no resource, and `sequences` the extension's workflows. How the host
compiles them into one graph:
[Architecture](Architecture.md#emit-once-derive-everywhere).

### Dashboard

`dashboard` answers cards, and `overview` one `DomainOverview`.

- A card's `detail` says its reporting window where that is not today, or where the data
  is incomplete. HQ never infers a date from a label.
- A card that counts things gives a `Counted` as its label and no `value`
  (`"label": Counted(3, "Draft")`), and HQ words it: "1 Draft", "3 Drafts". A count
  given as a value is refused.
- A `value` or `detail` with a tone is a `Phrase`
  (`Phrase("2 overdue", Tone.ATTENTION)`). All three are from `hq_sdk.ui`.
- `dashboard_place=DashboardPlace.BOTTOM` draws the section at the foot of the page, for
  figures that change rarely.
- An overview's head says its `period` alone. An import that is due is a finding.

A provider that raises, or answers what HQ refuses, costs only its own place: one card
reading "Unreadable" stands in for the cards, an overview is left out, and the failure
is kept on Errors.

### Findings

A problem is a `FindingRule`, declared once and raised by its `detect`. HQ shows its
findings on the findings page, in Notifications, on the record's own page, and to the
API and MCP.

```python
from hq_sdk.findings import Do, Finding, FindingRule, Level, Yours, opens
from hq_sdk.references import reference_to
from hq_sdk.ui import Tone

from .models import Note


def _overdue(_estate):
    return tuple(
        Finding(
            about=reference_to(note),
            primary=opens("Open note", note.get_absolute_url()),
        )
        for note in Note.objects.overdue()
    )


RULES = (
    FindingRule(
        "notes-overdue",
        "Overdue notes",
        (Level(Tone.ATTENTION, "a note is past its date"),),
        _overdue,
        claim="Overdue",
        remedy=Yours(Do("Finish the note.", label="Finish it")),
    ),
)
```

What every finding of a rule shares is the rule's:

| `FindingRule` | Says |
| --- | --- |
| `title`, `claim` | what is wrong, and the line about one subject, the title where it has none |
| `levels` | each `Level(tone, bar)` its findings stand at. `bar` is what makes it that urgent, as a clause. `serious` and `attention` are for what needs the operator; `neutral` and `good` for observations |
| `remedy` | `Runs(<capability>)` for one HQ runs, `Yours(Do(text, label=))` for a person's |
| `clears` | what clears a finding a threshold raises, as a clause after "Clears once" |
| `follows` | the rules whose findings cause it |

What one finding says is its own:

| `Finding` | Says |
| --- | --- |
| `about` | the extension's record it is about, as `reference_to(row)` of a [referable](#references) model. It is told only to a reader who holds that model's `requires`. `subject` is for a node of the map |
| `part` | which of several findings of one rule about one record this is |
| `crossed` | its level, where the rule has several |
| `gist` | what was read of this one: its numbers, versions, dates, the error it got. Never why it matters. Empty where the title says it all |
| `steps` | what to do, in order: a `Press(<capability>, target=...)` (`hq_sdk.workflows`) a reader who may run it is offered, or a `Do` in words. A destructive command is refused here |
| `primary` | the page the work is done on, `opens(label, url)` |
| `since` | the moment it began, where that is known |
| `awaiting_fix=True` | that its only remedy does not exist yet, so Notifications leaves it out |

- A finding's rule, `about` and `part` are what Notifications knows it by. Two that
  share all three are one item, the more urgent.
- A finding with none of a step, a remedy or a `primary` is left out of Notifications
  and logged, and the plugin check fails on it.
- A rule whose detector raises costs only its own findings: one finding of
  `check-could-not-run` stands in their place and opens Errors.

**A finding caused by another** says so on its rule:
`follows=(Follows(<the cause's rule>, <how they are joined>),)`. While the cause stands,
the finding is a line beneath it, and the cause stands at the worse severity of the two.
`quiet=True` leaves the line out. The join is one of:

- `Joined.SAME_RECORD`, both about one `subject` of the map;
- `Joined.ITS_KIND`, the cause's `scope` is the kind of the record;
- a function of the finding and what rules read that answers the causes' keys, each from
  `matter_key`. Findings joined by `about` use this one.

`hq_sdk.testing.raised_by(plugin.id)` reads what the rules raise, as every door does.

A page of the extension's own draws its notifications, less what the reader dismissed,
with `queued(plugin_notifications(plugin.id, reader=self.request.user))` in its `body`
(`hq_sdk.pages`, `hq_sdk.plugin`).

### Capabilities

A command, the record it acts on, what that record must hold and the handler are
declared together:

```python
from dataclasses import dataclass
from typing import Annotated

from hq_sdk.capabilities import CapabilitySpec, Choices, Describe, Effect, Names, Need, Target, stored

from .models import Note

NOTE = Target(noun="note", find=stored(Note, "slug"), sent_as="slug", resource="notes")
UNPINNED = Need("unpinned", lambda note: not note.pinned, "A pinned note stays")


@dataclass(frozen=True, slots=True)
class FileNote:
    text: Annotated[str, Describe("What to write down.")]
    project: Annotated[str, Names("projects"), Describe(api="The project's slug.")]
    tone: Annotated[str, Choices(Note.Tone.choices)]


def file_note(command, *, current):
    current.text, current.project, current.tone = command.text, command.project, command.tone
    current.save()
    return {"ok": True, "message": f"Filed {current}."}


def specs():
    return (
        CapabilitySpec(
            "notes.note.update",
            "Write a note again, and file it under a project.",
            Effect.REMOTE_WRITE,
            "notes.write",
            FileNote,
            file_note,
            target=NOTE,
            needs=(UNPINNED,),
            label="File a note",
            verb="File",
        ),
    )
```

HQ validates every spec at startup: its name, permissions, target, command schema and
the handler's signature. It checks a caller's authority before the handler runs, so the
handler checks none.

- **`effect`** is `Effect.READ`, `REMOTE_WRITE`, `INFRASTRUCTURE_CHANGE` or
  `DESTRUCTIVE`.
- **`target`** is one `Target` shared by every command on that kind of record. `find`
  answers the record a name names, or None, which HQ refuses as not found. `sent_as` is
  a key of `TARGET_KINDS`. `resource` lists the records, narrowed by `query`, to offer
  as a choice; `names` lists them where no resource does.
- **The handler** is called as `handler(command, *, current)`, `current` being the
  record, read in the call's transaction. One that a create shares takes `current=None`.
  It is handed `principal` only where it declares it. HQ has already refused a call
  whose `expected_updated_at` is not the record's.
- **`needs`** are what the record must hold. HQ asks them where a press is drawn, before
  a call is held, as it is approved and as it runs, and refuses in the one sentence each
  time. A `Need` may answer a `Reading`, which says what was read.
- **`passkey=lambda command, current: ...`** says whether the person confirms with their
  passkey first. HQ asks, and an agent's call waits for a person
  ([Security](Security.md#passkey)).
- **A refusal of its own** is `InputError(sentence)`, which the person reads. It never
  repeats what the caller sent. A field that names nothing raises `RecordNotFound`. Any
  other exception's text stays in the log.
- **The retry key** is HQ's ([API](API.md#safe-retries)). A command that declares
  `idempotency_key` is refused.

**An update keeps what it is not sent.** Its handler takes `sent`, and its spec sets
`keeps=Kept(partial(as_sent, command=Command))`, whose target names its `resource`. HQ
lays what was sent over the record before it builds the command, and the handler sets
only `written(command, sent)`. A single-row record's command takes no target, and its
`read` answers nothing while no row is stored.

**A field's type says what it is:**

| Marker | Makes the field |
| --- | --- |
| `Describe(text, api="")` | helped by `text` on the form, and by both in the schema. Where the label says it already, give `api` alone |
| `Names(resource, key="")` | one of that resource's records, offered as a choice |
| `Choices(options)` | one of a fixed set of `(value, words)` pairs |
| `RequiredText`, `NonEmpty()` | hold something. `min_length=1` is not used |
| `Checked(check, Reason(kind, words))` | held to a rule of its own. `check` raises `ValueError`, and the refusal says `words` after the field's name. A model's own validator is `@checked`, and any other validator is refused |

A field several commands declare alike is a named type alias
(`type Notes = Annotated[str, Describe(api="Anything else worth keeping.")]`), so the
schema says it once. A record's one-line summary is the host's `Summary`.

**A command's words are said once**, and every button, link and toast reads them:

| Field | Its words | Example |
| --- | --- | --- |
| `label` | its name | `Remove a note` |
| `verb` | what its button says, where that is shorter | `Remove` |
| `variants` | the words for a mode one button cannot say | `(("all", "Refresh all"),)` |
| `wants` | what an agent's held request says, where the label does not read well after "wants to" | `keep the live version of {target}` |

A command whose one field is a yes or no, with variants `on` and `off`, is a switch: it
offers only the word that changes the record.

**Where a person finds it:**

- `target_initial_fields` names the fields its form fills from the record. The target's
  `holds` says those the record's read lacks.
- `reached_from` is the page a person starts it from, for a command that needs a value
  only that page hands out. Search links there.
- `home` is the page it belongs to, where its records are no `ResourceSpec`.
- `execution_notes` say in its preview what running it reads, queues or reaches.

A test holds the commands with `CommandExample`s, each naming a record that meets every
need and what breaks each: `hq_sdk.testing.walked(self, EXAMPLES, under="notes.")`.

### Resources

A `ResourceSpec` serves a list, a record, search, or any of them, at the API, MCP and
search alike.

- **A kind the package stores** is a `ListRead` of a `StoredRead`: its rows, the
  function that says one row (annotated with the TypedDict it answers) and the unique
  field that names a record. The record's read comes from it, so the spec declares no
  `detail` or `identifier`. `record=` is a fuller function for one record, `example=` a
  key for the API document, and `read=` what reads the rows where they depend on who
  asks.
- **A kind it derives** is a function. The `ListRead` names its `item` TypedDict, and a
  `BoundedQuery` subclass where it takes fields of its own. The spec's `detail` is a
  `DetailRead`, with its `identifier`.
- `fields` on the `ListRead` are what a list keeps when the caller names none.
- `sorts`, `filters` and `toggles` (`ListSort`, `ListFilter`, `ListToggle`) are the only
  way a list is ordered or narrowed.
- `search` is a `SearchDefinition`: the record's title (`title_field`), what finds it
  and is never shown (`identifiers`), and what a snippet is cut from (`fields`).
- `pass_principal=True` hands the readers `principal=`, for an answer that depends on
  the caller.
- `web_route` is the page the resource is read on. It reverses without arguments.
- A row's numeric id is typed `hq_sdk.capabilities.RecordId`.

An extension reads another domain through the authorized `list_resource` and
`get_resource`.

### Connections

Declare a `ConnectionSpec` (`hq_sdk.connections`) for every external API, token, consent
or keyless gateway the package uses: its family, its abilities, the capability needed to
inspect it, and a provider of cached `ConnectionInstance`s. The Connections page,
search, the API and the topology come from it. The provider reads local state and never
the network.

- An instance carries its status, safe endpoint text, the scopes granted or refused, its
  targets and small facts. It never carries a token, a header or a secret. HQ refuses an
  address with userinfo, a query or a fragment.
- `observed_at` is a `datetime`. An instance that leaves it and `status` unsaid is dated
  by the readings that came through its `kind`.
- An instance's `controller_id` names the controller that observed it, only where that
  is a distinct one.

**Each ability says how its authority is proven**, in the required `grant`:

| `grant` | When |
| --- | --- |
| `scoped` | the provider issues narrow permissions. The ability lists them in `required_scopes`, or says `asks_no_scope=True` |
| `coarse` | the credential is the whole account and nothing narrower exists |
| `none` | the call is keyless |

Each instance says its `credential_model`, one of the same words or `unknown`. One that
holds a credential belongs to a spec that names its `secret_store`. An ability whose
scope is missing is closed, and one whose evidence is `unknown` is left undecided.

An ability that runs a command names it in `capability`; one that governs records names
their `subject_resource` and `governs_kinds`, which become edges on the map. An
instance's `targets` become destinations there. An unknown name is refused at
composition, and two commands of one connection may not say the same words.

## Shared UI contract

An extension ships no template, stylesheet or script. A page's `body` returns the parts
it shows (`hq_sdk.pages`), and the host draws them.
[Shared UI](Shared-UI.md#each-parts-rules) holds each part's rules, and
[Design](Design.md) those across parts. A part an extension needs and `hq_sdk.pages`
lacks belongs in HQ first.

Every value is words. A date-time stamp, a dumped record, a bare `True`, markup or a
snake_case name raises where it is built. A moment goes in its typed field
(`Cell(moment=...)`) or through `hq_sdk.ui.when`, an amount through
`hq_sdk.money.money`, and a figure with its unit through `hq_sdk.ui.measured`.

### A page

| On the view | Is |
| --- | --- |
| `page_title`, `page_lede` | its name, and what it is for |
| `page_trail` | every crumb above it, from the top, as (label, url) pairs: `(("Notes", reverse_lazy("notes:list")),)` |
| `trail_label(record)` | a record's own crumb after them |
| `get_page_actions()` | its head's controls: a `PageAction` link, `PageAction.of(Press("notes.note.update", key))` for a command, or `hq_sdk.outbound.ask` |
| `printed` | the date and provenance its printed copy needs |

- `PageAction.of` is None for a reader who may not run the command. `modal=` opens its
  form in a dialog, and `sends` on the `Press` names what it posts.
- A page of one record is a `RecordPageMixin`: it names the `resource` whose read opens
  it and the `model` of its row, and hangs from the resource's `web_route`. It draws
  what is open about the record, and its `body` ends with `*self.closing()`: what names
  the record, then its latest changes.
- An overview adds the project it is built from with `built_from(plugin.id)`, in its
  context as `built_from`.

### A table

A `DataTable(label, fields, rows)` is a part of the body, of `Field`s and `Row`s of
`Cell`s. `examples/extension/src/example_extension/views.py` draws one.

- `Field(kind=)` says what a column holds: `prose`, `identifier`, `numeric`, `status` or
  `control`. The width each column leaves at comes from it, unless one says `drop=`.
- A cell's `parts` follow its value on the line, its `lines` stand beneath, and
  `shows="more"` keeps a part for the row's open line. `quiet(text)` is a muted note.
- A state is `Cell.toned(words, tone)`.
- `region={"empty": ...}` is what it says with no rows.
- A row edited in place gives `editor=RowEditor(form, key, label=, action=, verb=)`,
  with its values in `initial`. The form posts `next`, for the view to return to.

**A list page** is `hq_sdk.tables.ListPageMixin` over a `TemplateView`. It names its
`resource` and `table_columns` and draws one page of that resource's list, so a page and
an agent read the same rows. The order, filters and search are the `ListRead`'s.

| On the view | Says |
| --- | --- |
| `row(item)` | what only the page adds of a row |
| `records(queryset)` | the page's records in one query, for rows drawn from their record. A page that draws every row so sets `draws_records` |
| `scope()` | the values of a filter it reads within |
| `table_empty`, `table_empty_why` | what an empty list means |
| `get_table_empty_remedy()` | a `Remedy`, where the page's lead action is not what fills it |

### A form and its write

Every write from a page goes through `hq_sdk.writes`, as the signed-in person and under
the form's retry key, so a form sent twice acts once:

| Page | Use |
| --- | --- |
| Posts a form | `CapabilityCommandMixin` with Django's `FormView`, naming the command it `submits` |
| Creates or edits a record | `CommandFormPage` over a `CreateView` or an `UpdateView` |
| A control with no page of its own | the route `CommandPress.as_view(submits=..., success_url_name=...)` |

- A `CommandFormPage` derives its form from the command it `creates` or `updates`, so it
  names no `form_class`. It names `result_key` and `identity_attr` (how the answer nests
  the record, and the field its commands target it by), `listed_route` for Cancel, and
  `field_order`. A single-row record is one `UpdateView` naming one command as both.
- A form is drawn with `hq_sdk.pages.Form(form, verb)`. `cancel` is the way back.
- What a write did is its answer's `message`, which HQ shows on the next page. A refusal
  is drawn on the form, each detail beside its field.
- A field left blank clears what the form was drawn holding. One drawn blank is left out
  of the call.
- A form beside another on its page takes its fields from its command:
  `hq_sdk.forms.command_fields(Command, *names)`.
- A form field may set `wide = True` for a row of its own, `change_effect` for what
  changing it causes, and `confirms = True` for the callout a submission is confirmed
  in.

### Row rules

A rule one row must keep on its own is a `hq_sdk.rules.Rule` in the model's
`Meta.constraints`, never a refusal in its service. The database refuses a row that
breaks it, whoever wrote it, and forms and commands say its `violation_error_message`
beside its field.

- `has_text(field, name, message)` holds a text to a character besides spaces, and
  `one_of(field, choices, name)` a column to its `models.Choices`.
- What no two rows may share is a `UniqueRule`, or a plain `UniqueConstraint` where no
  person reads its refusal.
- A model whose records a call may change is a `hq_sdk.timestamps.UpdatedModel`, or a
  `TimestampedModel` where it also says when it was made. `updated_at` moves with any
  field a person sets, so a field only a sync writes is `editable=False` and saved by
  name (`update_fields`).

### Testing a page

A test reads a page through the markup reader in `hq_sdk.testing` (`text`, `links`,
`select`, `within` and the rest), and compares with the words it composed
(`f"Due in {span(days)}"`) through `plain`, which reads the host's no-break spaces as
spaces. It never writes the host's words or markup out. A post without its page opened
first sends `form_keyed(data)`.

## Outbound work

A request never waits on anything outside the process: a view or handler that calls a
provider raises `OutboundInRequest` before the call leaves, and so does work that holds
the write lock ([Architecture](Architecture.md#what-a-request-waits-on)). An extension
declares the work, and HQ runs it on a job:

```python
from hq_sdk.outbound import Failed, OutboundWork

from . import registry
from .capabilities import NOTE
from .models import Note


def look_up(progress, *, subject, principal):
    progress("Asking the registry.")
    listed = registry.read(subject)  # The network call.
    if listed is None:
        raise Failed("The registry lists nothing for this note.")
    Note.objects.filter(slug=subject).update(listed=listed)
    progress(f"The registry lists {len(listed)} entries.", force=True)
    return {"seen": len(listed)}


def work():
    return (
        OutboundWork(
            "notes.lookup.run",
            "Look up a note",
            "Ask the registry what it lists for one note.",
            "notes.write",
            look_up,
            target=NOTE,
            verb="Look up",
        ),
    )
```

HQ derives the rest from that one declaration:

| Derived | What it is |
| --- | --- |
| The job | `run` on a thread of its own, where reaching out is allowed. One job of a name is live at a time, so a second press starts nothing |
| The capability | `notes.lookup.run`, authorized, held and audited as any command, and answered at once with the job's id |
| The control | `ask("notes.lookup.run", note.slug, refresh="#note-listing")` (`hq_sdk.outbound`), in the work's own words. It stands in `get_page_actions` or a `Section`'s `presses`, follows live work, and says why failed work failed. `refresh` names the part of the page the result shows in |
| The audit entries | who asked, how it ended, and the `seen`, `created`, `updated` and `skipped` counts the work returns |

**On a cadence.** Work about no one record may say `every=timedelta(days=1)`. HQ starts
it once that long has passed since it last succeeded, and an hour after a failure. Its
button says Refresh, so it declares no `verb`. Work only HQ starts says `offered=False`
beside its `every`: no capability or control offers it. An extension starts no thread
and ships no systemd unit.

**What the work keeps to:**

- **Store, then say.** It writes its result where the page reads it, and ends with a
  sentence (`progress(..., force=True)`). A failure the operator can act on is
  `Failed("...")`, shown where the work was asked for. Any other exception is a fault,
  and its traceback is in HQ's log.
- **Refuse from what HQ holds.** `needs` are the work's `Need`s, asked where a control
  is drawn and before a job is recorded. They read the database and nothing else.
- **One at a time is the duplicate guard.** Work that costs money relies on it. Two
  things that may run together are two names.
- **Another service's JSON** is read with `OutsideService(name, error).ask(url)`. No
  answer, one past its limit or one that is not JSON raises that error.

A management command runs the work to its end with
`run_now("notes.lookup.run", note.slug, principal=cli_principal())`. In a test,
`hq_sdk.testing.held_jobs` holds each job a request starts until the test runs it, and
`reaches_out()`, called from a network double, makes the double keep the rule.

## Derived reads

HQ keeps what `dashboard`, `overview` and each calendar source answer until a table the
provider read is written, and derives it again after. Finding rules are kept the same
way, once for every reader who holds the same
([Architecture](Architecture.md#derived-once-per-change)). An extension invalidates
nothing, and keeps three rules so what is stored is true:

- **Answer from rows, the clock and the demo switch.** HQ counts every write to a table.
  It cannot see a module-level cache, a file, the environment or the signed-in person.
- **Return a value that pickles and compares equal.** Dataclasses, dicts, tuples, dates
  and decimals do. A lambda, a generator or a lazy queryset does not, and such an answer
  is derived on every request.
- **Read the clock through `hq_sdk.reads`.** `today()` holds the answer until local
  midnight, and `reached(moment)` until that moment. An age is drawn through
  `hq_sdk.ui.when`, worded afresh each time. HQ cannot see `timezone.now()` or
  `date.today()`, whose answer stands until a write.

The plugin check holds each provider to them over the records its [demo](#demo-data)
plants.

A fact of the extension's own is kept across requests by the same rules, and `read_once`
shares a read within one page:

```python
from hq_sdk.reads import derivation, today

from .models import Note


@derivation("notes.due", reads=("example_notes.Note",))
def due():
    return Note.objects.filter(review_on__lte=today()).count()
```

A test of an answer that turns on the day holds the clock with
`with hq_sdk.testing.frozen(moment) as clock:`, and moves it with `clock.shift(by)`.
Patching `timezone.now` misses it.

### How old a reading may get

A kind of reading has one `ReadCadence`: how often it is read (`every`) and how old it
may get (`stale_after`). An extension declares its kinds in
`PluginIntegration.cadences`, each with the function that answers its cadence:

```python
from datetime import timedelta

from hq_sdk.reads import ReadCadence


def readings():
    return ReadCadence(timedelta(days=1), timedelta(days=4))


def cadences():
    return {"example.readings": readings}
```

`hq_sdk.reads.freshness(kind, observed_at)` answers current, due once `every` has
passed, stale once `stale_after` has, or never read. A connection instance's `kind` is
judged the same way. Composition refuses a kind the host or another extension declares.

## References

A record names a thing in HQ one way, whoever owns either end: the text `kind:identity`,
such as `machine:lab-1`, `zone:example.com`, `asset:<slug>` or `project:<slug>`, or a
row of a model by that model's label and key.

```python
from django.db import models
from django.urls import reverse

from hq_sdk.references import CERTIFICATE, Referable, ReferenceField


class Note(models.Model):
    title = models.CharField(max_length=200)
    review_on = models.DateField()
    # What the note is about, and what it was called when this was saved.
    about = ReferenceField(kinds=("asset", "zone", CERTIFICATE), heading="Notes", shows=("title", "review_on"))
    about_name = models.CharField(max_length=200, blank=True, default="")

    # Other records may refer to a note.
    referable = Referable(shows=("title",), requires="notes.read")

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse("notes:detail", args=[self.pk])
```

- **A reference is two columns:** the `ReferenceField`, and a text column of the same
  name ending `_name`. The system check fails a field without its name column or its
  `heading`.
- **What it may name** is `kinds`, or any model that declares a `role`, or, with
  neither, anything HQ names, less the kinds in `but`.
- **Being referred to** takes `referable` and a `get_absolute_url`. `requires` is the
  capability a viewer needs before a row is named to them. `note` names an attribute
  that tells two rows of one name apart.
- **Showing one:** `reference_of(note, "about", principal=reader)` is a fact's value. A
  reference that names nothing is its stored name as plain text.
- **Both ends:** the page of the thing named lists every row that names it, under the
  field's `heading`, in one query. `shows` are the columns each line is built from.
- **Writing one:** a save through `full_clean` stores the name and refuses a new
  reference that names nothing. A sync stores what `as_stored(text)` answers, which
  keeps one that names nothing.
- **Reporting one that names nothing:** put
  `links_to_nothing("notes-link-to-nothing", Note)` among the finding rules.

## Calendar sources

`calendars` answers `CalendarSource`s. Each names a stream of dated things the domain
already holds, and HQ's calendar draws them all and stores none:

```python
from hq_sdk.calendar import CalendarEvent, CalendarSource

from .models import Note


def reviews_between(first, last):
    for note in Note.objects.filter(review_on__range=(first, last)):
        yield CalendarEvent(f"note:{note.pk}", f"Review {note.title}", note.review_on, url=note.get_absolute_url())


def sources():
    return (CalendarSource(id="notes.reviews", label="Note reviews", events=reviews_between),)
```

- **Derive, never copy.** An event links to the record it came from.
- **One pass per window.** `events` is called once per view, so it never queries per
  day.
- **Say only what is true.** An event's `state` (`done`, `planned`, `missed`) is a
  claim. A day the domain cannot speak for emits nothing.
- **Mind the noise.** History starts unchecked (`shown=False`). A dot (`mark=True`) is
  for what is many a day and read by color.
- `ends` is exclusive, as in iCalendar: an all-day event over the 3rd to the 5th ends on
  the 6th. A timed event's `starts` is an aware datetime.

An extension may place the calendar page in its own navigation group:
`NavigationItem("calendar:month", 11, "Notes")`.

### Subscribed calendars

An operator subscribes HQ to an iCalendar feed (a school's, a team's schedule) by its
address. The controller fetches and parses it every hour, HQ stores its events as
`FeedEvent` rows, and each subscription is one more source on the calendar. An extension
never fetches one.

**Linking an event to a record.** A referable kind declares `in_feeds`, a function from
a `SubscribedEvent` (the calendar's name and the event's title, location, link and UID)
to the identity of the row it is about, or "":

```python
import re

from django.db import models

from hq_sdk.calendar import SubscribedEvent
from hq_sdk.references import Referable

CODE = re.compile(r"\[([A-Z]+-\d+)\]")


def course_of(event: SubscribedEvent) -> str:
    found = CODE.search(event.title)
    return found.group(1).lower() if found else ""


class Course(models.Model):
    slug = models.SlugField(unique=True)
    referable = Referable(key="slug", in_feeds=course_of)
```

- The function runs on text a stranger wrote, so it only reads it. HQ checks the
  identity against the kind's rows; one no row has links nothing until the row exists.
- The record's page lists its events under "On the calendar".
- `events_about(courses)` answers the events of many rows from today on, in one query.
  An extension that draws them as a source of its own declares it `shown=False`.
- A demo plants a calendar with `plant_calendar(name, events)`, inside `seeded_by_hand`.
  It has no address, so nothing is fetched.

**Security:**

- Adding one takes `write_calendar` and `manage_infrastructure`, since it makes the
  controller reach out.
- A feed's address carries its token, so it is a secret: sealed to the controller as it
  arrives, never stored in the clear and never shown again. A refusal names what failed,
  never the address.
- The controller fetches https alone, follows at most three redirects, and dials only
  public addresses, checked after the name resolves. No feed reaches the host, the LAN
  or the tailnet.
- A hostile feed can only fill its own calendar, within bounds: 8 MB, 400 occurrences of
  one repeating event, 1,000 events, and 20 subscriptions. A link that is not http(s) is
  dropped.
- An event the feed no longer lists goes, unless it has ended, which stays 400 days.
  Removing a subscription removes its address and its events.

## Private fields

A field that holds what a stranger must not read (an amount, a name, an address,
someone's own words) says so where the model declares it, with the kind of stand-in it
takes:

```python
from django.db import models

from hq_sdk.demo import AMOUNT, IDENTIFIER, NAME, private, scaled


class Account(models.Model):
    name = private(models.CharField(max_length=200), NAME)
    mask = private(models.CharField(max_length=8), IDENTIFIER)
    balance = private(models.DecimalField(max_digits=16, decimal_places=2), AMOUNT)
    limit = private(models.DecimalField(max_digits=16, decimal_places=2), scaled("balance"))
```

In a browser whose Demo data switch is on, the attribute is the stand-in, the same each
time for that record, on every page. The API, an agent and every other browser read the
stored value. `scaled` keeps an amount in proportion to another, on the record or on one
it belongs to (`scaled("account.balance")`). Whether something is connected, overdue or
failing is a fact, and so is a date: neither is private.

- **A stand-in is never stored.** An edit of a record that holds a private field is
  refused while demo data is on, and so is any other write. Work that writes outside a
  command runs in `stored_values`, as does a fact worked out from a private field.
- **Read it off the record.** `values_list("name")` or `Sum("balance")` raises
  `RawPrivateRead` in a demo. Add amounts up in Python.
- **A declared shape** says it the same way (`private(Field(default=""), NAME)`), and
  the function that loads its records passes them through `as_shown`.
- **One walk holds it** (`hq/platform/application/tests/test_private_fields.py`): it
  plants a value in every private field and reads every page, over the extension's demo
  data.

## Demo data

An extension ships a demo, which HQ's example data sets write beside the example
homelab. A composed `mise run dev`, `mise run dev:look --composed` and the layout gate
then draw its pages with records in them. `examples/extension` declares a small one.

`demo_seed(owner)` writes the records, owned by the operator the set signs up.
`demo_pages()` answers the address of a record's page of each kind it writes, which the
page walk and `dev:look all` then read. A demo is code, never a Django fixture:

- **Dates sit relative to today,** so a page that reads the last weeks still shows them.
- **Keys are fixed,** a slug or a `uuid5`, since each gate writes the set into a
  database of its own and must meet the same pages.
- **It writes through the domain's own models.**
- **An audited record is written inside `hq_sdk.audit.seeded_by_hand(path, at=...)`,**
  so its event reads as the owner's, at that page and moment.

A set is written only into a database that holds no record of the host's domains, and an
extension's demo only by a development process or a gate's own run, never in production
(`plant` in `hq/platform/core/seeds.py`).
