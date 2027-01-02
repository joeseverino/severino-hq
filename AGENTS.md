# HQ engineering contract

The shortest path from a fresh checkout to a safe change, for people and agents alike.
Setup, tasks and layout: [Development](docs/Development.md).

## Start here

1. Run `git status --short` and keep any unrelated work. Before designing, `git fetch`
   and compare with the branch your work lands on (`origin/main` by default): the
   mechanism you need may already exist there.
2. Done, for a piece and for the branch it lands on, is the [definition of
   done](#definition-of-done).

mise prints the tasks live, so this file does not list them:

| To see | Run |
| --- | --- |
| the tasks to start from | `mise tasks` |
| the steps they run, each runnable by the name a gate's output gives it | `mise tasks --hidden` |
| what a task takes, without running it | `mise tasks info <task>` |
| when to reach for a task, and its examples | `mise run <task> --help` |

What the listing does not say:

- `mise run fast` checks the files you changed and the tests nearest them. A pass never
  proves a change: GitHub's run on the pushed branch does ([What `fast`
  runs](docs/Development.md#what-fast-runs)). Run any other test by its label.
- A check that reads one file at a time is a step of `lint:files` (`hk.pkl`):
  `hk check -S ruff` runs one on the files you changed, `--all` on every file.
- In a worktree of your own, try a change on `dev`, a throwaway server. `dev:live` is
  the main checkout's server on real data.
- Before changing how findings are derived, or what their read sets declare, profile
  them with `mise run audit:findings`.
- Before changing what a finding's press starts, or which workflow files that work, run
  `mise run audit:presses`. It presses each one and rolls it back.
- `mise run test --composed` runs the host and its extensions together, on [the
  extension set](docs/Development.md#the-extension-set). CI runs it on the image a merge
  then deploys.
- A new gate is a mise task in its job's file under `mise-tasks/`, never a step in a
  workflow ([The gates](docs/Development.md#the-gates)).

Adding a host domain: [New Domain](docs/New-Domain.md). How agents build and operate HQ:
[AI and HQ](docs/AI.md).

## Tests

A guarantee is built once, in the shared piece that gives it, and one walk holds it over
everything that uses the piece. So a new page, command, kind or API operation built on
shared pieces usually needs no test of its own: its declaration, its example or a seed
puts it on the walk.

| Guarantee | Held by |
| --- | --- |
| what an API operation accepts, refuses and answers | the OpenAPI document, walked by Schemathesis (`tests/fuzz/api_properties.py`, and `api_links.py` along its links); `ContractClient` checks each answer a test asks for against it |
| what every collection keeps (its count is its rows, each page follows the last) | the walk over every list (`test_list_paging`, `api_links.py`) |
| the same promise through every door: a grant, a refusal, a retry, a mask, a hold | one case in `hq/platform/api/tests/`, driven through the API, MCP, `hq_call` and an extension by `doors.py` |
| a command's words, page and held request | the walk over every command (`test_command_pages`) |
| a shared part's drawing, states and refusals | the `Part`'s `example`, `states` and `rules`, drawn by the component catalog |
| a page's markup, weight and cost | a seed that draws it (`test_rendered`, `test_page_budgets`, the browser survey) |
| a rule one row keeps | the `Rule` in `Meta.constraints` (`test_rules`) |
| a finding, its fix and its words | the rule's examples (`test_finding_examples`) |
| a record's or a workflow's promises in any order of events | the state machines (`test_record_life`, `test_workflows`) |

- A handwritten test names the one defect it alone catches: behavior of its own domain
  that no type, constraint, contract or walk would catch. One that cannot name it is not
  written, and is deleted where it stands.
- A guarantee several callers share is added to the shared walk once, never tested at
  each caller.
- A change deletes every test it makes redundant. A new test is proven to fail without
  its fix by `mise run test --at <base> <labels>`, never in a base worktree, snapshot or
  checkout made by hand.
- What a test arranges (a person, a signed-in client, a declared resource, a provider
  connection) comes from `hq/platform/core/testing.py`. A stand-in for one module's
  state (its clock, its stored sweep, its jobs) comes from the `testing.py` or
  `*_testing.py` beside that module.
- When a definition moves, retarget every `mock.patch` that named its old home. A patch
  of a name no longer looked up there patches nothing.
- A test that reads the repository's files carries `@tag("source")`, since no image
  ships them, and runs by `mise run lint:source <labels>`. One that walks a path fails
  when its path matches nothing.
- Read `hq/platform/core/file_clones.py` before changing the test database: the suite
  runs in parallel on WAL SQLite through it.

## Architecture in one minute

- `hq/platform/application/` owns use cases, authorization, transactions, projections,
  capability execution and plugin internals.
- Django apps own persistence and their domain's models. Adapters may query for
  rendering, and never change a model directly.
- Web, CLI, MCP and HTTP API are delivery adapters over the same application behavior.
  Never write a business rule again in an adapter.
- `hq_sdk/` is the only Python an extension imports from HQ.
- The machine API's contract is `/api/v2/`.

Detail: [Architecture](docs/Architecture.md), [Extensions](docs/Plugins.md),
[API](docs/API.md).

## The host does not know its extensions

HQ's extensions are separate packages with their own repositories, tests and releases,
installed at composition time. An extension is added without touching the host, the host
runs with none, and each is developed on its own schedule.

So this repository names none of them: no inventory, repository identifier, route,
model, fixture or word of theirs. Examples and tests use the synthetic `example.*`
namespace. The installed set reaches the host only through composition metadata at
runtime. `hq/platform/application/tests/test_plugins.py` fails on a name, and has then
found a coupling.

Integration policy that fits any extension belongs here, and domain meaning in its own
package. An abstraction with one domain's caller stays in that domain until a second
needs it.

## Where changes belong

| Change | Owner |
| --- | --- |
| Business rule or mutation | application service in its domain |
| A field on a page | its view's `body()`, returning `Section`s (`hq/platform/application/page_body.py`) |
| A new command | [Adding a capability](docs/Architecture.md#adding-a-capability) |
| A new reading | [Readings](docs/Derived-Facts.md#readings) |
| Plugin-facing primitive | implementation in HQ plus export from `hq_sdk` |

A provider is named once, in `ADMITTED`
(`hq/domains/control_plane/provider_adapters/__init__.py`), and everything else derives
from what its modules declare ([Providers](docs/Architecture.md#providers)). Its Go half
in `controller/providers/` is handed its connection as a typed value (`r.Supplied.For`),
never a setting by name.

## Rules that eliminate bug classes

- A new mechanism states its security properties in its design. What a resource can do
  is derived from topology facts, never from a per-kind flag.
- Never interpolate a newline-separated file list into `eval` or `bash -c`, where each
  line runs as a command. Split it with `set --` and pass `"$@"`.
- Reject unknown input. A capability's command is a frozen dataclass or a TypedDict,
  closed at every depth.
- Authorization is enforced in the shared capability and view layer, never in a template
  or a handler.
- A rule one row must keep on its own is a `Rule` in the model's `Meta.constraints`
  (`hq/platform/core/rules.py`), never restated in `clean()` or a service. The container
  migrates on boot, so a new one on a table that holds rows goes in a migration
  operation of its own, and first passes
  `manage.py constraint_preflight --path <database>` against production data.
- A JSON column read through a declared shape is a `StoredJSONField` whose `load` is the
  one function its readers call (`hq/platform/core/stored_json.py`). The release
  rehearsal loads every stored value through it, so a shape that refuses what production
  holds ships with the migration that rewrites those rows.
- Every mutation is atomic and audit-attributed, and a machine's write is safe to retry
  ([Safe retries](docs/API.md#safe-retries)).
- Money computed in the database works in whole cents and rounds there, as
  `business_use.deductible` does, since SQLite holds a decimal as a double. A test holds
  it to `quantize_money` over every cent.
- A change to `hq_sdk`'s shape reaches every extension. One that breaks a caller moves
  `PLUGIN_API_VERSION` ([The SDK's version](docs/Plugins.md#the-sdks-version)).
- An href built from data HQ did not write (a reading, a manifest, the public contact
  form) passes through `web_url`, in Python or as the template filter. It is then an
  http(s) address or no link at all.
- A workflow that writes a deployment status, a push or a pull request uses a token
  minted from HQ's GitHub App for that one permission, declared in
  `deploy/github-apps.json`.

## Frontend quality bar

[Design](docs/Design.md) holds the rules across parts. A shared part's own are the
`rules` of its `Part` declaration, which [Shared UI](docs/Shared-UI.md#each-parts-rules)
prints. Read both before changing what a page draws.

- Grow a shared part before writing markup, a style or a script for one page.
- Server-render useful HTML first. JavaScript enhances links and forms that work without
  it.
- Layout is computed by CSS (container queries, `:has()`, intrinsic sizing, cascade
  layers, logical properties), never measured and reshaped by a script. Before writing a
  layout mechanism, check how mature design systems and the platform already solve it.
- Add no framework or dependency for what the platform provides.
- Keep interactions immediate, keyboard accessible and responsive. Preserve focus and
  browser history on purpose.
- A part of a page that is fetched, refreshed or polled is [a
  fragment](docs/Design.md#a-read-is-a-fragment).
- A GET has no effect, since pages are [prefetched on
  press](docs/Design.md#moving-between-pages).
- Avoid N+1 queries. Prefetch relation panels, and add a query-budget regression test
  for a projection that can grow with data or plugins.
- Scripts are deferred. Nothing moves once a page is drawn: a script fills space the
  server's HTML already holds.

## Structural checks

- A Ruff rule is switched off only in `pyproject.toml`, with the reason beside it; a
  line-level `# noqa` names its code and says why.
- A `# type: ignore[code]` is for a wrong stub, with the reason.
- A new ast-grep rule is a file of its own, with its reason, in
  `tools/lint/ast-grep/rules`, with its scope in its own `files:` and `ignores:`
  (`sgconfig.yml` there names the scopes), and its cases in `rule-tests/`.
- A piece only one home may use lives in a module of its own, which a `protected`
  contract in `pyproject.toml` lets only that home import (`lint:imports`), never an
  ast-grep rule naming it. The home imports it whole (`from . import idempotency`), so
  it re-exports none of its names.
- Python says a thing the one way HQ already has for it, never by hand:
  - a text cut to a length with an ellipsis is `Truncator(text).chars(n)`;
  - a raised first letter is `labels.capfirst(text)` (`|capfirst` in a template), a
    lowered one `labels.lower_first(text)`; both leave a `Code` or `Quoted` value and an
    acronym as written, so a value that may open a sentence (a key, a hostname,
    someone's words) is handed typed;
  - a list in words is `get_text_list(items, "and")`;
  - a count's words are `ui.counted(n, one, many)` or `ui.agreed`, which agree the verb
    too, never a plural chosen by `n != 1`;
  - an amount is `money(value)`, and a figure with its unit or a share as a percent
    `ui.measured` (`|measured` in a template, never `floatformat`);
  - a moment is `moments.when`, a length of time `moments.Span` ("in the last 3 days" is
    `moments.the_last`), and the days to an expiry `expiry.days_until`;
  - a tally of the states a list's rows stand in is `tone.Tally`, and any other tally
    `collections.Counter`;
  - a hostname compared is `names.normalized_hostname(name)`, and an entity's page is
    addressed through `entity_links`;
  - a commit's short form is `labels.short_commit(sha)`, never a slice;
  - a control that reaches a command says its declared words (`capability_words`), a
    toast that work was asked for says `integration_specs.requested`, and when a reading
    was taken is `freshness.LAST_READ` or `freshness.last_read(at)`;
  - a principal's own write binds through
    `audit_operation(operation=..., principal=...)`, and an ask's post is answered by
    `asks.AskMixin`;
  - a value that must hold something is `RequiredText` or
    `Annotated[<type>, NonEmpty()]` from `command_fields`, never `min_length=1`;
  - an ISO instant or day is read by `moments.moment` or `stamp_day`.
- A docstring says what the thing is and why it exists. How it works lives in the one
  doc or comment that owns the mechanism.
- `lint:structural` fails a new near-duplicate pair outside tests, and its baseline
  never grows to pass ([Structural Gate](docs/Structural-Gate.md)). Index the checkout
  you work in before asking the graph anything.
- The graph has no edge for an extension's use of `hq_sdk`, so a change to an export
  reads as safe here. Search the extension checkouts for it.

## Definition of done

A piece of work is done when `mise run fast` passes on its tip, with the tests its
change touches (`mise run test <labels>`). A change to what a page shows also needs
`mise run dev:look` on each page its templates draw.

The whole-tree runs are GitHub's, on the pushed branch, and none is repeated on your
machine. A shared sheet or part reaches pages the change never named, so read each
catalog entry and page the Visual changes job lists as drawn differently, and see that
none got worse ([Looking at a page](docs/Development.md#looking-at-a-page)).

That branch is ready when `mise run check:release` exits 0 on its pushed commit: every
check GitHub ran on the pull request, the day's advisories, and read-only checks of the
deploy host ([Deployment](docs/Deployment.md)). It exits 3 where nothing verified the
release the host runs.

- Each promise the change makes is held where [Tests](#tests) says: what it accepts,
  what it refuses, and the class of the defect it fixes.
- A change to templates or CSS is walked in a real browser through the workflow it
  serves.
- Docs change when a supported contract changes.
- No private identifier, secret or unrelated edit enters the diff, and no generated
  output but the files a `lint:drift-*` gate holds.
- A push or a deploy waits for an explicit ask.
