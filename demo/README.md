# Demo

HQ's own pages, filled with example data and saved as a static site, published
at the repository's GitHub Pages address. Same templates, CSS, scripts and font
as HQ; no page is made for the demo alone.

## Run it

| Command | What it does |
| --- | --- |
| `mise run demo:build [seed]` | Seeds a throwaway database, signs in, follows every link from the dashboard and saves each page to `var/demo` (another seed: `var/demo-<seed>`). |
| `mise run browser:demo` | Builds, then serves `var/demo` over plain HTTP and checks it in WebKit, or in the engine `HQ_BROWSER_ENGINE` names. A leg of the `browser` gate and of CI's Browser job. |
| `mise run dev --demo [--seed <seed>]` | Builds that seed and serves it on loopback, on a port the system picks; the log names the address. |
| `mise run dev:look --rule survey demo/all` | Builds the showcase if its sources changed, then judges each page `browser:demo` loads with every layout check the browser gates hold, at their widths, served as its static host serves it; `demo/<path>` names one page, `--seed` another set. |
| `mise run dev:look --docs` | Builds the showcase and redraws every screenshot in the docs from it in WebKit, each framed as `SHOTS` in `tools/demo_shots.py` declares, so none shows a real HQ. Run it after a change to a page one shows. |

## Three seeds

| Seed | Built with | What it shows |
| --- | --- | --- |
| Showcase (default) | the example homelab | One that has run for months: every reading present and current, every service set up, every expense with its receipt. Every connection lets HQ make changes and public DNS changes are on, so every action is offered. Advanced security checks are on. |
| Standard | `standard` | The same homelab with its app updates open, merged and held, and advanced security checks off. |
| Empty | `empty` | A fresh install: one signed-in user and nothing else. What someone sees the first time. |

## The example homelab

The demo shows `hq/platform/core/example_estate/`, the one homelab HQ is shown
with and checked on. The
[crowded homelab](../docs/Development.md#the-two-homelabs) is laid on top of it in
the test tree, so the demo never loads it. `seed` refuses a database that already
holds records.

It is healthy and at rest. What it leaves to do is declared, as
`LEFT_ON_PURPOSE` in `hq/platform/core/example_estate/__init__.py`, beside the
agent's held DNS change, the one request the demo's dashboard opens with. A state
worth testing and not worth showing belongs in the crowded homelab, a part's
`example`, or the seed whose workflow draws it.

For the showcase, `first_glance.py` carries three changes to their end, through
the capabilities and controller reports HQ's own pages use, and has every read
still asked for made. It dismisses nothing, and a build whose notifications hold
anything but what is left on purpose stops.

Everything in the seeds is `example.*` and private address ranges; tailnet
addresses are derived from the range HQ declares, never written out.

## How a page is built

Pages are asked for the way production answers them: over HTTPS, from a tailnet
laptop through the proxy, signed in with single sign-on only, with demo data
switched on (`as_production()` in the example homelab), with static files
collected and named by content as the image build does, so a new build is never
read from a stale cache. A static host
cannot do some things HQ relies on, and each is handled here, never in HQ:

- **Partial page loads** send an `X-Fragment` header. The build saves each
  response under `__fragments__/`, what a press
  places among them (a Map card's details, a notification's panel), and
  `demo.js` serves it from there.
- **Addresses with a query** (a filter, a calendar day, a search, a page of a
  list) are answered by HQ's server. The build saves a copy of each one a page
  links or a filter offers, the first six pages of a list, and a search for each
  word the command center offers, under `__q/` and `__fragments__/`. Each page
  holds the copies of its own address, and `demo-theme.js` opens the copy before
  the page draws.
- **Forms** have nowhere to post. `demo.js` answers every press itself. The
  theme is the one thing it keeps, in localStorage, which Reset demo in the
  user menu clears.

`demo.js` is the one place an answer is decided. What the build saved is
served. Anything else gets one of three sentences, in HQ's own message:

| When | It says |
| --- | --- |
| A press would change something, or have HQ read or work | This is a demo, so nothing was changed. |
| An address with a query has no saved copy (a sort, a page past the sixth, a search within a list, a further day) | The demo has no saved answer for that, so it shows what it has. |
| A link leads to an address the example data made up | That address is an example, so there is nothing to open. |

A static host also cannot do these:

- **Downloads** as attachments. Each is saved as a file, one with a query under
  `__downloads/`, and every link to it carries `download` with HQ's name for it.
- **An address with no file** is answered by GitHub Pages with `404.html`,
  which is HQ's own not-found page.
- **Response headers.** Each page carries HQ's CSP as a meta tag, so the browser
  enforces it, and the headers HQ sent are saved for the connection panel, which
  says they were recorded at build time.

What HQ says about the reader's own connection describes the laptop the demo was
rendered for, so `as_production()` sets `SEVERINO_RENDERED_COPY`, and HQ marks
each of those places as an example connection. The same setting puts About the
demo in the corner of every page.

## What the checks hold

Each test in `tools/demo_check.py` is named for what it holds: every address a
page names opens a saved copy, every press is answered, no page loads anything
from another site or draws a console error, and the first glance is a healthy
homelab with one thing waiting.

## Publishing

`.github/workflows/demo.yml`, on each push to `main`, every Monday (so the
saved date and every age on the pages stay current while nothing lands), and
by hand (`workflow_dispatch`): builds the demo and uploads it to GitHub Pages.
`browser:demo` checked it on the pull request. The custom domain is set in the
repository's Pages settings. `demo/` is not copied into the Docker image.

## Files

| Path | What it is |
| --- | --- |
| `build.py` | The crawl (a test, so it gets its own database). |
| `first_glance.py` | The homelab settled for a first-time visitor, and the things it leaves to do on purpose. |
| `demo.js` | The script the demo adds to each page. |
| `demo-theme.js` | Runs first: the chosen theme, and the saved copy of an address with a query. |
| `serve.py` | The built demo served over plain HTTP, as a static host serves it, for `browser:demo` and `dev:look`. |
| `../tools/demo_shots.py` | The docs' screenshots, each declared in `SHOTS` and drawn from the built showcase (`dev:look --docs`). |
| `examples.py` | A page's own markup apart from the examples it draws in shadow roots, which the build never follows or saves. |
| `tests/` | Each data set the demo is built from settles; fast and `lint:source` run it on a checkout. |
| `../tools/demo_check.py` | The checks; plain unittest, no Django. |
| `../tools/demo_pages.py` | What a reader sees on a saved page, as the checks read it. |
