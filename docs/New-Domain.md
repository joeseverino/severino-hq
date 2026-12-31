# New Domain

A new host domain is its own Django app (such as `hq/domains/expenses/`) plus one
`DomainDescriptor` in `HOST_DOMAINS` (`hq/platform/application/host_sections.py`), the
one platform file it touches. The `expenses` descriptor there is the worked example. A
domain that belongs outside the host is an [extension](Plugins.md).

| The descriptor's | Holds |
| --- | --- |
| `apps`, `mounts` | the apps to install, and the prefix each urlconf is mounted at |
| `navigation` | its items in the menu. Any other page names the page it opens from in its view's `page_trail`, or draws one record of a resource whose `web_route` lists it. HQ refuses to start with a page that has no place (`hq.E120`) |
| `integration` | what an extension declares too ([The integration](Plugins.md#the-integration)): resources and other commands (`<app>/specs.py`), finding rules (`<app>/findings.py`), dashboard cards (`<app>/dashboard.py`), connections and calendars |
| `records` | a plain record domain, as below |
| `permissions` | the `security.Capability` values only it needs, beside those its `records` derive |
| `optional=True` | that a person enables its menu group before it is there |
| `panel` | what it draws on the dashboard beside the calendar, a `page_body.Section` |
| `traffic` | what each hostname it measures served, which pages read through `domains.host_traffic` |
| `swept` | what it derives from a controller sweep just stored, called with the reading kinds the sweep held |

An optional domain that is disabled reads as an extension that is not installed. Its
pages, commands, resources, findings and permissions go together, and its records stay.
A field elsewhere that names its records (`Names`) goes with it, and an
`entity_links.NodeKind` of it names its `section`.

## Records

A domain of one model, created, updated and deleted by command, declares `records`. The
command and its save are in `<app>/services.py`. The descriptor names them by string,
since the platform imports nothing of a domain's commands (`lint:imports`). It yields:

- the commands `<noun>.create` (unless `create=False`), `<noun>.update` and
  `<noun>.delete`, with deletion itself;
- the `write_<resource>` and `delete_<resource>` permissions. An operator holds them,
  and an agent only where its grant names them;
- with `repository`, the field holding the GitHub repository a record is, each record
  joined to what HQ reads of that repository (`domains.by_repository`).

Its web views take `RecordFormMixin` (create, update) and `RecordDeleteMixin` from
`hq/platform/core/writes.py`, and name only their model. The form is the create
command's own, so a field added to the command is on the form. Its label is the field's
name or `title`, its help the field's `Describe`, and its limits and choices the
command's schema. A short text written in sentences says `format: textarea` on its
command field.

Every door saves through the same command, and the save runs the model's `full_clean`.
So put a field's rule on the model (a validator or a constraint), never on the form or
the service.

## Rules

What a new domain must pass is held by tests, each class's docstring the rule it holds:

- `test_architecture.py`, `test_architecture_pages.py`,
  `test_architecture_primitives.py`, `test_architecture_styles.py` and
  `test_view_writes.py` in `hq/platform/application/tests/`;
- `hq/platform/core/tests/test_speculation.py`, that a GET writes nothing.

Commit the domain's migrations, and regenerate the API document (`mise run fix`). Its
tests go in its `tests/` package, and only for [what no shared walk
holds](../AGENTS.md#tests).
