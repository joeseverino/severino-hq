# New Domain

A new host domain is its own Django app (such as `hq/domains/expenses/`) plus one
`DomainDescriptor` in `HOST_DOMAINS` (`hq/platform/application/host_sections.py`), the one
platform file it touches: its finding rules, dashboard figures and specs live in
the app. The descriptor carries:

- `apps` and `mounts`: `hq/config/settings.py` installs the apps and `hq/config/urls.py`
  mounts each urlconf at its prefix.
- `navigation`: the bar. A page is in it, names the page it opens from in its
  view's `page_trail`, or draws one record of a resource whose `web_route` lists
  it; HQ refuses to start with a page that has no place (`hq.E120`).
- `integration`: providers for its resources (`<app>/specs.py`), other commands,
  finding rules (`<app>/findings.py`, as an extension declares them,
  [Findings](Plugins.md#the-integration)), dashboard cards (`<app>/dashboard.py`),
  connections and calendars.
- `panel`: what it draws on the dashboard beside the calendar, a
  `page_body.Section` its app builds.
- `permissions`: the `security.Capability` values that are only for it, beside
  those its `records` derive.
- `optional=True` where an HQ may do without it. It is then disabled until a
  person enables its menu group on HQ's own page, and disabled it reads as an
  extension that is not installed: `plugins.composition()` leaves it out, so
  its pages, commands, resources, findings and permissions go together, and
  its records stay. A field elsewhere that names its records (`Names`) goes
  with it, and an `entity_links.NodeKind` of it names its `section`.
- `records`, for a plain record domain: one model created, updated and deleted
  by command ([Records](#records)), the command and its save in
  `<app>/services.py`, which the descriptor names by string, so the platform
  imports none of it (`lint:imports`). Its `repository` names the field holding
  the GitHub repository a record is, and `domains.by_repository` joins every
  such record to what HQ reads of its repository.
- `traffic`, for a domain that measures hosts: what each hostname served, which
  the machine, service and topology pages read through `domains.host_traffic`.
- `swept`, for a domain that derives records from what a controller sweep
  stores: called with the reading kinds the sweep held.

The `expenses` descriptor is the worked example.

### Records

A `records` declaration yields:

- the commands `<noun>.create` (unless `create=False`), `<noun>.update` and
  `<noun>.delete`;
- the `write_<resource>` and `delete_<resource>` permissions, which operators
  hold, and MCP under its write and delete switches;
- deletion itself (`hq.platform.application.records.commands.deleter`) and its count on
  the health reading.

Its web views take `RecordFormMixin` (create, update) and `RecordDeleteMixin`
from `hq/platform/core/writes.py` and name only their model. The form
is the create command's own (`command_forms.command_form_class`), the one the
command's page draws, opened on a record as its update keeps it, so a field
added to the command is on the form with no form of its own to edit. A label
is the field's name, or its title where the command declares one, a help text
its `Describe`, and its limits and choices are what the command's schema
states, the model column's included. A short text written in sentences says
so with `format: textarea` on its command field.

The form sends its values to the domain's create or update capability
through `run_posted`, as every other door does, and the save runs the model's
`full_clean`. So put a field rule on the model (a validator or a constraint),
never on the form or the service.

## Rules

What a new host domain has to do before the gate passes, and what holds for
every change. Each rule is a test class, and the class docstring is the rule:

- `hq/platform/application/tests/test_domains.py`: the declaration alone,
  and no second roster of sections;
- `test_architecture.py`, `test_architecture_pages.py`,
  `test_architecture_primitives.py` and `test_architecture_styles.py` there:
  delivery, pages, the shared primitives and the stylesheet;
- `hq/platform/application/tests/test_view_writes.py` and
  `hq/platform/core/tests/test_speculation.py`: what a view may write, and
  that a GET writes nothing.

The lint gates hold the rest, each rule with its reason in its own file:
`lint:ast-grep` (`tools/lint/ast-grep/rules`), `lint:imports` (the contracts
in `pyproject.toml`'s `[tool.importlinter]`), `lint:js`, `lint:css`,
`lint:prose` and `lint:deptry`. An extension takes its own path:
[Extensions](Plugins.md).

Outside these, `mise run check` also needs the domain's migrations committed
(`makemigrations --check`), the API document regenerated (`manage.py
api_openapi`; `api_openapi --check`), and its tests in its `tests/` package.
