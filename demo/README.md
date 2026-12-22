# Demo

HQ's own pages, filled with example data and saved as a static site, published
at the repository's GitHub Pages address. Same templates, CSS, scripts and font
as HQ; no page is made for the demo alone.

## Run it

| Command | What it does |
| --- | --- |
| `mise run demo:build [seed]` | Seeds a throwaway database, signs in, follows every link from the dashboard and saves each page to `var/demo` (another seed: `var/demo-<seed>`). |
| `mise run browser:demo` | Builds, then serves `var/demo` over plain HTTP and checks it in WebKit (below), or in the engine `HQ_BROWSER_ENGINE` names. A leg of the `browser` gate and of CI's Browser job. |
| `mise run dev:scratch --demo [--seed <seed>]` | Builds that seed and serves it on loopback, on a port the system picks; the log names the address. |
| `mise run dev:look --rule survey demo/all` | Builds the showcase if its sources changed, then judges each page `browser:demo` loads with every layout check the browser gates hold, at their widths, served as its static host serves it; `demo/<path>` names one page, `--seed` another set. |
| `mise run dev:look --docs` | Builds the showcase and redraws every screenshot in the docs from it in WebKit, each framed as `SHOTS` in `tools/demo_shots.py` declares, so none shows a real HQ. Run it after a change to a page one shows. |

## Three seeds

| Seed | Built with | What it shows |
| --- | --- | --- |
| Showcase (default) | the example estate | A small homelab that has run for months: every reading present and current, every service set up, every expense with its receipt. Every connection lets HQ make changes and public DNS changes are on, so every action is offered. Advanced HQ Posture is on. |
| Standard | `standard` | The same homelab with Advanced HQ Posture off. |
| Empty | `empty` | A fresh install: one signed-in user and nothing else. What someone sees the first time. |

## The example estate and its crowding

| Estate | Where | What it is for |
| --- | --- | --- |
| The example estate | `hq/platform/core/example_estate/` | The one homelab HQ is shown with: this demo, a dev database (`manage.py seed showcase`, every set named in `hq/platform/core/seeds.py`), the rendered-page and export tests, and the layout gate's realistic pass, which reads every page the navigation reaches. The checks and the demo read the same data. |
| The crowded estate | `crowd()` in `hq/platform/core/tests/crowding.py`, laid on top of the example estate | Long names, many rows, held requests and long histories, added to the example estate so the layout gate tests layouts at their worst. It lives in the test tree, so the demo never loads it. |

The example estate lives in `hq/`, not here, because `seed` and the suite
run inside the image, which `demo/` is not copied into. `seed` refuses a
database that already holds records rather than merging into it.

The example estate holds every state a page can draw, for development and the
tests: failed scans and runs, held requests, findings. The demo's first glance
is a healthy homelab, so `first_glance.py` has the estate's owner settle it
after it is seeded and before a page is saved, through the capabilities and
controller reports HQ's own pages use. It:

- adopts the commit a later Refresh reads;
- declines the agent's held requests except its DNS change, and approves the
  owner's laptop for the assistant that calls from it;
- lets the worker finish the run it holds and what waits, and runs again each
  playbook whose newest run did not finish, each run reporting the tasks and
  taking the time its playbook's runs in the estate do (`ENDS_WELL` in
  `hq/platform/core/example_estate/automation.py`);
- adopts the playbook that applies app updates and has the open app update
  approved, applied and live as a GitHub deployment, each other app's
  release the set puts out applied, and the privileged thumbnailer's Fix
  pressed, its pull request merged and applied;
- runs HQ's own jobs under way or waiting to their end;
- has the controller's next sweep find the machine restarted, room on its
  root, the failing service fixed, the laptop's tailnet key renewed, the
  proxy's unused certificates deleted, the edge certificates renewed, the
  events Worker deployed again with Tailscale's secret, the App's webhook
  answered, the failing branch fixed,
  the deploy that waited on its reviewer live with every check passing, the
  critical alert a release fixes gone with the update to it, and the alert no
  release fixes dismissed on GitHub;
- has the controller's next report find the Cloudflare API token rolled over;
- hears the host's event reader again, and the host health playbook's next
  run on the edge, after its failed update job was started again;
- files the dropped-in receipt against its expense, and writes the handed-down
  gear as costing nothing;
- has the controller read what each read still asked for forces (the event
  reader, heard again, asks for what it may have missed), so no read stands
  under way.

It dismisses nothing. What is left is left on purpose, declared by the
estate beside the records that raise it, each by the key its finding's rule
gives it: a `LEFT_ON_PURPOSE` in each example estate module that seeds such a
record, gathered in `hq/platform/core/example_estate/__init__.py`; and, in
`first_glance.py`, the agent's held DNS change, the one request the
dashboard opens with. A build whose queue holds anything else, or lacks one
of these, stops, so a finding the estate raises shows in the demo once its
declaration sits beside its records.

History stays: a failed run is still in Jobs and on its machine. Only the showcase and standard sets
are settled, and only in the demo build.

Everything in the seeds is `example.*` and private address ranges; tailnet
addresses are derived from the range HQ declares, never written out.

## How a page is built

Pages are asked for the way production answers them: over HTTPS, from a tailnet
laptop through the proxy, signed in with single sign-on only, with demo data
switched on (`as_production()` in the example estate), with static files
collected and named by content as the image build does, so a new build is never
read from a stale cache. A static host
cannot do four things HQ relies on, and each is handled here, never in HQ:

- **Partial page loads** send an `X-Fragment` header. The build saves each
  response under `__fragments__/` and `demo.js` serves it from there.
- **Addresses with a query** (a filter, a calendar day, Show all, a search,
  a page of a list, a Map node's details) are answered by HQ's server. The
  build saves each one a page links, each choice a filter offers (a checkbox,
  a select's options), the first six pages of a list, each address a script
  reads, and a search for each word of the name of everything the command
  center offers (read from the declarations it searches), each word its box
  suggests and each word of the pages' names, under `__q/` and
  `__fragments__/`, and
  once more each address with a query those copies and the command
  center's answers link (the months either side of today, a command a
  search found), each page they link being crawled too (`_COPY_DEPTH`).
  A static host answers an address with a query with the page at the
  address without it, so each page holds the copies of its own address
  with a query, and `demo-theme.js` opens the copy before the page draws or
  asks for anything. Further
  out, a day says only the days around today are saved. The command
  center asks for the same searches as it is typed into. A word with no
  saved search is answered as the nearest saved word, or, with none near, by
  saying the demo has no search for the word typed, where HQ would say
  nothing matches; the search page's own box is answered the same way as it
  is typed into. Sorts are not
  saved. A list's filter sends the order the list is drawn in with it, which
  the build records for each list, so a filter keyed with that order opens
  the same copy. A search within any other list is not saved: typing in it
  says so and reloads nothing. On a page whose query has no copy, `demo.js`
  says which kind it was ("The demo can't sort"). Each page
  carries the policy HQ sends for its own route, so the API reference loads.
- **Forms** have nowhere to post. Dismissals are kept in the browser's
  localStorage, and Needs you is drawn with them: each dismissed row from a
  copy the build saves with every row dismissed, under its Dismissed fold.
  A read command's form (a lookup) says the demo can't run it,
  any other form shows "Demo only: nothing was saved" as an HQ message, and
  a post a script sends (a page asking for its readings as it opens) is
  answered with nothing changed. Reset demo, in the user menu, clears
  localStorage. The Demo data switch is locked on.
- **Downloads** are sent by HQ as attachments, a header a static host can't
  send. Each is saved as a file, one with a query (a year's export) under
  `__downloads/`, and every link to it carries `download` with the name HQ
  sends it under.
- **An address with no file** is answered by GitHub Pages with `404.html`,
  which is HQ's own not-found page.
- **Response headers** cannot be set on GitHub Pages. Each page carries HQ's CSP
  as a meta tag, so the browser enforces it, and the headers HQ sent are saved
  for the connection panel, which says they were recorded at build time.

What HQ says about the reader's own connection (the connection panel, the
dashboard's connection reading, the user menu's Connection line) describes the
laptop the demo was rendered for. `as_production()` sets HQ's
`SEVERINO_RENDERED_COPY`, a setting only code can turn on, and HQ's own
`partials/_example_connection.html` then marks each of those places as an
example connection. The wording lives in HQ; the demo only says it is a copy.

The same setting puts About the demo in the bottom left corner of every
page, a control that opens a dialog drawn by `partials/_demo_about.html`:
what the demo is, links to the pages worth trying, links into this
repository, who made it and the day the pages were saved. Without script the control is
a link to this README. The API reference names the example HQ as its server,
so Scalar does not offer GitHub Pages as one.

## What the checks hold (`tools/demo_check.py`)

- Every address a page links or a script reads is a file in the demo, the
  examples the Design page draws in shadow roots included, and so is every
  address an example's form would send a press to.
- Next and Prev under a list, filtered or not, open a saved copy, up to the
  sixth page.
- Every address with a query a page links opens a saved copy, and so does
  each one those copies and the command center's answers link.
- A row's Refresh and the dashboard's say the demo can't read it again,
  never that the request failed or that something was saved. No page outside
  the Design page draws work under way.
- A filter ticked in a list's toolbar opens its saved copy, ticked, and
  typing in the list's own search says the demo can't, leaving the page and
  what was typed in place.
- Every page that draws a class or script hook no earlier page drew (so
  each template is loaded at least once), and the main pages, load with no
  console error and nothing from another site. On the main pages
  Reset demo is in the user menu and the Demo data switch is locked on.
- Every page is drawn in the reader's color scheme.
- Every script on every page is a same-origin file its policy runs: a static
  page carries HQ's policy without the nonce and `'strict-dynamic'`, since a
  nonce saved into HTML is the same on every visit, and no tag carries one.
- The first glance is healthy: no alarm on the dashboard, every control on
  the connection panel passing, and only the things left to do on purpose,
  each offering a way to do it, and nothing else waiting on Needs you or
  dismissed there. No page draws anything else the estate raises. The
  dashboard's Needs you holds one row, the agent's change to
  photos.example.com: anything else the estate raises there is settled in
  `first_glance.py`.
- Playbooks and Jobs show no warning, error or failed scan, and a playbook
  Playbooks links has a run a person approved that finished, each task's
  outcome beside it.
- Every expense has its receipt.
- Every place that describes the reader's connection says it is an example.
- No line ends in a separator with nothing after it.
- The agents page shows an agent seen recently and a refusal counted, and the
  queue holds the change it asked for.
- The dashboard keeps its readings once it settles, and no reading's caption
  runs past it at 402 and 1360px.
- A machine's addresses read as one list that fits.
- A dismissal survives a reload until Reset demo clears it.
- About the demo stays in the bottom left corner at 390, 402, 820 and
  1360px, the dashboard, a list and the queue end with room for it so no
  control is left under it, and it opens the dialog by keyboard, which
  Escape closes. The dialog is read whole without scrolling on a 1360 by
  800 window and a 402px phone. Each thing to try in it is a page of the
  demo and each other link a file in this repository or its author, and it
  says the day the pages were saved, as HQ writes a day.
- The command center opens from About the demo and from ⌘K with what it
  offers, finds each thing it offers by the first word of its name and
  each word its box suggests as it is typed, and answers a word the demo
  has no search for by saying so about that word, in the palette and on the
  search page, whose own box answers as it is typed into.
- The page at an address with a query opens its copy before it asks for
  anything.
- A read's form says the demo can't run it, a write's that nothing was
  saved, and neither is left sending.
- Each export on Reports downloads under HQ's name for it.
- `404.html` is HQ's not-found page, and the API document names a server.

HQ's own suite holds the other side: a running HQ with demo data on draws
the plain mark and no About control or dialog
(`hq/platform/application/tests/test_demo.py`).

## Publishing

`.github/workflows/demo.yml`, on each push to `main`, every Monday (so the
saved date and every age on the pages stay current while nothing lands), and
by hand (`workflow_dispatch`): runs `browser:demo` and uploads the folder it
checked to GitHub Pages. The custom domain is set in the
repository's Pages settings. `demo/` is not copied into the Docker image.

## Files

| Path | What it is |
| --- | --- |
| `build.py` | The crawl (a test, so it gets its own database). |
| `first_glance.py` | The estate settled for a first-time visitor, and the things it leaves to do on purpose. |
| `demo.js` | The script the demo adds to each page. |
| `demo-theme.js` | Runs first: the chosen theme, and the saved copy of an address with a query. |
| `serve.py` | The built demo served over plain HTTP, as a static host serves it, for `browser:demo` and `dev:look`. |
| `../tools/demo_shots.py` | The docs' screenshots, each declared in `SHOTS` and drawn from the built showcase (`dev:look --docs`). |
| `examples.py` | A page's own markup apart from the examples it draws in shadow roots, which the build never follows or saves. |
| `tests/` | Each estate the demo is built from settles; fast and `lint:source` run it on a checkout. |
| `../tools/demo_check.py` | The checks above; plain unittest, no Django. |
| `../tools/demo_pages.py` | What a reader sees on a saved page, as the checks read it. |
