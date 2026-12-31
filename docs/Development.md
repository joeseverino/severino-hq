# Development

How to set up, run, check and look at HQ on your machine.

Read [`AGENTS.md`](../AGENTS.md) before a change: it is the engineering
contract, with where each change belongs and the definition of done. How agents
work on HQ is in [AI](AI.md).

## Setup

Install [mise](https://mise.jdx.dev) and a `python3`, then run README's lines
under [Working on it](../README.md#working-on-it). `mise install` brings the
pinned tools, and `mise run dev` serves this checkout and prints an `Open:` link
that signs you in.

- **Lazy tools.** A tool only a heavier gate needs is `lazy` in `mise.toml`: its
  first use installs it, checked against `mise.lock`. The audit sandbox refuses
  that install, so an `audit:` task names each lazy tool it runs to
  `setup:sandbox`, which installs it first.
- **Go.** Its release is `go.mod`'s `toolchain` line, which `mise.toml` reads.
- **Python packages.** They come from `uv.lock`. `mise.toml` sets `UV_LOCKED`,
  so `uv run` refuses a lock that `pyproject.toml` has moved past. `uv lock` and
  `uv add` honor it too: change the lock outside a mise task, or with
  `UV_LOCKED=0`. Which groups a sync installs is in
  [Dependencies](Dependencies.md#pins).
- **Settings.** Nothing reads a `.env` file. Production's configuration is in
  [Deployment](Deployment.md#configuration).

## Tasks

Every gate and server is a mise task.
[AGENTS.md](../AGENTS.md#start-here) says which to start from and how to list
the rest, and `mise tasks info <task>` says what one takes.

### Proving a test fails without the fix

`mise run test --at <fix>^ <label>` runs this tree's test files on the code
before the fix. The closing line names each support file laid over that replaced
the ref's own. A pass with one may have tested this tree's code, so run it again
with `--keep <path>`, which keeps the ref's copy. Keep only what holds the fix.

### Audits

The `audit:` tasks measure and write nothing tracked, so a read-only auditor may
run any of them. mise runs each in its OS sandbox (the `audit` template in
`mise.toml`). `audit:findings --path` reads a real database through a copy it
makes. `audit:memory` also writes `var/perf`.

### Watching a resource

`mise run watch <address>` prints a line each time HQ stores a change to a
resource, so a session waits on HQ instead of polling GitHub.
`mise run watch pull_requests example.app.12` follows one pull request's checks.

It reads two values from `mise.local.toml`: `HQ_WATCH_URL`, and
`HQ_WATCH_CLIENT`, an identity provider client with the `own_device` permission
and the redirect URI `http://localhost:8977/callback`. The first run opens the
browser to sign in. `hq/platform/watch.py` says how it works.

## Development servers

| Server | For |
| --- | --- |
| `dev` | a throwaway server on this checkout's scratch database, holding the example homelab, on loopback at port 8020 |
| `dev --port 0` | one beside another checkout's server, on any free port |
| `dev --fresh --seed <seed>` | a new database filled with that set; without `--fresh`, a start opens the database as the last one left it |
| `dev --no-reload` | one process instead of three, when it only needs to answer |
| `dev --runner` | one with [the automation worker](#the-automation-worker-beside-a-development-server) beside it |
| `dev:live` | the long-lived server on real data behind a TLS proxy, with the worker always beside it. The gitignored `dev.local.toml` configures it: copy `tools/dev/dev.local.example.toml` |
| `dev:live --sign-in-key` | prints what `dev:live`'s client registers at the identity provider ([Single sign-on](Single-Sign-On.md)) |

- **It runs the production ASGI path.** It reloads on a change to a Python file
  or a template of HQ or of a composed extension, and never on a test module.
- **It migrates itself,** at each start and each reload
  (`hq/config/dev_asgi.py`), so a new migration needs no restart.
- **No controller runs beside it.** A page shows the readings its database
  holds, and a reading HQ asks for stays asked.
- **One server to a database.** Each checkout has its own scratch database, so
  servers of different worktrees run side by side, each on its own port. A
  second server on one database is refused.
- **Where it may listen.** `dev` takes loopback alone. `dev:live` refuses a
  bind past loopback and the tailnet, and refuses a linked worktree.
- **The `Open:` link signs in once,** within 10 minutes, from loopback only
  (`hq/platform/core/dev_sign_in.py`). Each start and reload prints a new one.
  The account has no password.
- **Two servers at `localhost` share cookies** whatever their ports, so signing
  in to the second signs the first out. Open the second's link with `127.0.0.1`.

`hq/config/trial.py` makes the scratch database, its key and its account. The
image runs the same code as `hq-trial`, README's line to try HQ
([The trial](Security.md#the-trial)).

### The automation worker beside a development server

`dev:live` always serves the bridge and runs the real worker (`hq_runner`).
`dev --runner` does the same for a scratch server, where a scan or a run
otherwise stays queued.

Walk a workflow to its end on the `empty` set, since the commit and the machine
a run needs come from the worker as it starts. The showcase names a commit no
repository holds. Start `mise run dev --fresh --seed empty --runner`, then:

1. On Playbooks, the local commit waits for adoption: press Adopt all.
2. Run "Report a mount's use" on `scratch-host`. Its run page goes from Running
   to Done, with its tasks and what it found.
3. Ask for a change as an agent, as below. Notifications holds its ask to run
   "Write a note": press Approve and follow the run.
4. Run "Report a mount's use" on the mount `/missing`. Its run page shows
   Failed at the task that failed, with Run again.

`tools/dev/scratch_automation.py` stands where the host's automation units
stand. It starts the worker with the server, on each automation doorbell, and 15
minutes after the last one ended. A reload starts no second one, and each new
worker runs the code as it then stands. Its environment is `var/runner/venv`,
which `smoke:runner` shares.

What it holds to:

- **The bridge** is a Unix socket in a private directory under `$TMPDIR`,
  removed with the server.
- **Its environment** is its own `HQ_AUTOMATION_*` variables. It gets nothing of
  HQ's, and no token or credential.
- **Its repository** is `tools/dev/scratch_playbooks/`, committed beside the
  database at each start. The same files are always the same commit, and
  `tools/pipeline/tests/test_check_playbooks.py` holds that HQ would adopt them.
- **Its one login** is to the machine HQ's inventory says the server runs on.
  A scratch server with none declares `scratch-host` in its own database;
  `dev:live` declares nothing, and its worker then has no login. Every play
  connects locally, so a run acts on this computer alone.
- **Its one change,** `example.note_write`, writes a file in the run's own
  temporary directory, which goes as the run ends.

What it cannot show:

- GitHub's word on a commit's signature: the worker reports each commit it scans
  as verified;
- the renderer's real connections and identities;
- the egress table and container confinement the host gives the worker.

An agent's call is made on the same server with `hq_call --agent`, which reads
one MCP tool call from stdin:

```sh
echo '{"tool": "execute_capability", "arguments": {"name": "automation.example.note_write.run", "payload": {"hosts": ["scratch-host"], "parameters": {"text": "hello"}, "idempotency_key": "walk-1"}}}' \
  | mise run manage --scratch -- hq_call --agent example-claude --grant read,manage_infrastructure
```

It runs only with DEBUG on, on a server that serves loopback names alone. The
agent holds the permissions named and no more, and is admitted and held as one
calling `/api/mcp/` is. So the change above answers `awaiting_approval` until a
person approves it.

## The gates

A gate is a task named `<job>:<gate>`: `mise run lint:mypy` runs one. Each is
declared in its job's file in `mise-tasks/`, or in the folder beside it when its
body is a script. A CI job reaches its gates through a wildcard, so a new gate
needs no change to a workflow.

A task outside `mise.toml` names no file in its env, since mise reads an env
path from the folder of the file that declares the task (`GateReferenceTests`).

### What a pull request runs

Every gate runs on every pull request, except `lint:audit`, which runs where a
lock it reads moved. The **Ready** job fails when any other did not pass
(`VerdictNeedsTests`), and is the one check the `main` ruleset requires.

Open the pull request as a draft at the first push, and read its runs with
`gh pr checks --watch --fail-fast`. A draft runs everything a ready one does,
and a newer push cancels the older run. A merge runs no gate again:
Deploy signs the images the pull request proved
([Checked once](Deployment.md#checked-once)).

### Reading a verdict

`fast`, `check`, `lint`, `test`, `browser`, the composed suite and an
extension's check end on one line that names each failed task and test, and the
command that reruns just those (`tools/gate/verdict.py`).

| File | Holds |
| --- | --- |
| `var/gate/<name>.txt` | the verdict, each failed test's traceback and each failed task's last lines |
| `var/gate/<name>.log` | everything the run printed; follow one in progress with `tail -f` |
| `<name>.prev.txt`, `<name>.prev.log` | the run before |
| `var/gate/look-survey-<engine>.txt` | the last `dev:look --rule survey` without `--css`, with the pages and widths it judged |

A verdict opens on `tree <hash>`, the tree a commit of the checkout's files
would hold. A pass holds for a commit whose `git rev-parse <commit>^{tree}` is
that hash, which is how an agent's hand-back proves its gates. `tree -` means the
checkout changed during the run, so it judged no one tree.

`mise tasks history` says how long each task took, and `mise tasks log <task>`
what one printed.

### What `fast` runs

`mise run fast [BASE]` says whether a change is worth pushing. It reads the
change against the merge base with `BASE` (or `$CHECK_BASE`), else with the
branch HEAD lands on (`landing` in `tools/gate/landing.py`), and runs:

- `lint:files`, the checks that read one file at a time (`hk.pkl`), on the
  changed files, or on every file where a pin or a check's own rules changed;
- the other quick gates: each task tagged `fast` or `fix` whose `sources` hold a
  changed file;
- the test modules the change edits;
- for each changed module, the one named for it in the same package's tests:
  `test_foo.py` for `foo.py`.

It works out nothing else, and leaves out tests tagged `walk` or `heavy`. So a
pass never proves a change: GitHub's run on the pushed branch does. Run any other
test by name with `mise run test <label>`.

The fixes run first, and the verdict names the files they rewrote, which are
left uncommitted. A failure does not stop the rest, so one run names every one.

### Running tests

- **Quiet by default.** A run prints its failures alone. Add
  `--no-buffer -v 1` to see everything.
- **Workers.** One to a core, or to a performance core on Apple silicon.
  `DJANGO_TEST_PROCESSES` sets another count. Add `--parallel 1` when a failure
  looks like it depends on order, or to use `breakpoint()` or `--pdb`.
- **A slow test.** `mise run test <label> --profile` before you change anything:
  it ends on each class's costliest frames and keeps the profiles in
  `var/profile/`. Set `HYPOTHESIS_PROFILE=ci` to compare two runs of a random
  walk, since that draws the same steps.
- **Go.** Go's test cache reruns a package once a file its tests read changes.
  On GitHub `test:controller` runs uncached, under the race detector.
- **A test tagged `source`** reads the repository's files. It runs in
  `mise run lint:source <label>` alone.

A source test that reads the whole tree keeps the parsing out of the test
worker, which would hold every tree it parsed:

| The check | Where it goes |
| --- | --- |
| is one match | a rule in `tools/lint/ast-grep/rules`, with its cases in `rule-tests/` |
| judges facts across files | `scan(rules, *paths)` in `hq/platform/application/tests/facts.py`, in a test tagged `source` |
| has to stay a Python walk | `apart(walk, *args)` in `hq/platform/application/tests/apart.py`, which runs it in a process that exits |

Wording rules are Vale's, in `tools/lint/vale`, and each swaps one word or
character for another. A rule that would ask for a rewrite is a line in
[Design](Design.md#rules).
`uv run python -m hq.platform.core.plain_words <paths>` prints every finding in
those paths, template attributes included. A word that must stand in one file is
disabled for that file in `.vale.ini`, with the reason.

### What `check` runs

`mise run check` runs what CI's gate jobs run, one task at a time, and goes on
past a failure to name every gate that failed.

| Job | What it runs |
| --- | --- |
| `lint` | every `lint:*` gate, the controller's static half and the derived files among them |
| `test` | the suite with production's settings (`DJANGO_DEBUG` unset), the controller's tests and the other `test:*` gates |
| `browser` | [the browser gates](#browser-layout) |
| `build` | builds the images, then runs each `image:verify:*` check |
| `scan` | no secret in the history; in CI also no open code scanning alert |

`mise run check:release` says whether the pushed `HEAD` may be released: GitHub's
checks on its pull request, the day's advisories, and the deploy host, read-only
([Deployment](Deployment.md)). It keeps its verdict in
`var/gate/check-release.txt`.

`mise run fuzz` searches for new inputs outside every gate, as the weekly Fuzz
workflow does. A Go parser of input from across a privilege boundary has a
`Fuzz` target in its package's tests. An input that fails is kept in that
package's `testdata/fuzz` with its fix, and runs as a plain test from then on.
The workflow also draws new orders of the events that move a workflow
(`WorkflowTests` under `HYPOTHESIS_PROFILE=search`).

### Derived files

A file generated from a source is declared once, by the `lint:drift-*` gate that
holds it (`mise-tasks/lint.toml`). The gate is tagged `derived`, and its
`vars.writes` names each file it writes whole. List them with
`mise tasks -x --hidden --tag derived`.

- `mise run fix` rewrites them all and then formats. A failing gate names the
  command that rewrites its file alone.
- A rebase conflict in one is settled by `mise run fix`, never by hand.
- To add one, write its writer and its gate. `.gitattributes` then marks it
  generated, and `tools/tests/test_drift_sources.py` holds the declaration.
- A hand-written Git attribute goes in a `.gitattributes` in its own directory.
- `connections_reference` writes one table into README.md. The rest of README is
  written by hand, so no gate names the file.

### The extension set

Run `mise run setup:extensions <checkout>...` once per machine, in the main
checkout. It names the set in the gitignored `mise.local.toml`:
`HQ_LOCAL_PYTHONPATH` lists each package's `src`, and `HQ_LOCAL_PLUGINS` the
manifests. `mise doctor project` checks that the set imports, with the fix for
each gap.

A worktree Claude Code makes gets a copy of that file. In one made with plain
`git worktree add`, run `mise run setup:worktree`.

A value already in the environment wins, so an extension worktree is composed
by naming its sources, joined by `:`:

```sh
HQ_LOCAL_PYTHONPATH=<worktree>/packages/<name>/src mise run test --composed
```

Every step that composes the set picks it in one place, `pick` in
`tools/dev/extension_set.py`, for the host tree it runs:

| The extensions' repository | What is composed |
| --- | --- |
| has a branch of the name this host tree lands on, other than its default | that branch: its worktree as it stands, else its commit |
| requires the host's plugin API in every package | the checkouts named, as they stand |
| requires another API | its newest commit that requires the host's, made before the host moved on |
| has no such commit | nothing: the step runs the host alone |

A commit is unpacked under `var/extensions/`. The step's first line says what it
composed and why. It also says when a checkout stands behind its upstream, with
the command that brings it up, and never moves the checkout itself.

`mise run test --composed` runs the suite as the image does: on the files the
image holds, with `DEBUG` off and only the runtime dependencies. A test that
reads a file the image leaves out fails here. It runs the extensions' tests, and
the host tests that read what is installed
(`hq/platform/core/tests/composed.py`). `image:verify:tree` holds its copy of the
files to the built image.

CI composes the commit the tree pins, whatever this machine composes. So push an
extension's change, then pin it with `mise run extensions:pin <checkout>`
([Composition](Plugins.md#composition)).

`mise.local.toml` holds this machine's other values, each written with
`mise set --file mise.local.toml NAME=value`:

| Value | What it is |
| --- | --- |
| `SEVERINO_HQ_DEPLOY_HOST` | the SSH destination `check:release` checks |
| `SEVERINO_FAILURE_LOG_IDENTITY` | the age identity that opens a failed run's sealed logs (`mise run failure-logs`): a password manager reference, or a file path |
| `HQ_HEAVY=github` | leaves heavy runs to GitHub, as below |

### What runs at once

`mise run test` runs one at a time on the machine, whichever checkout asked,
since suites side by side push an 8 GB computer into swap. Every other gate
starts when asked.

A test tagged `heavy` takes a CI runner two minutes or more. With
`HQ_HEAVY=github`, a run that holds one exits 2 before it begins, as do the
whole of `test`, `browser` and `check`, and `dev:look` on every page
(`hq/platform/core/heavy.py`). `mise run test --yes` runs a test all the same,
and one share of a sweep (`HQ_SHARD=1/4`) always runs.

### What the gates need

mise supplies the pinned tools ([Dependencies](Dependencies.md)). Beyond those:

- **An account that is not root,** and a checkout it can write.
- **`ssh-keygen`, `sqlite3` and `zstd`** for the shell suites.
- **A container runtime** for `build` and `perf --image`. On a Mac those tasks
  start colima's VM when no daemon answers, and stop the one they started.
- **The network,** the first time each tool is used.

`mise run build` also builds the automation worker's image. The host image pins
the worker's digest only when `--push-runner` pushed it, as CI does.

## Browser layout

`mise run browser` runs the package `tools.browser` in the WebKit the locked
Playwright pins, since HQ is read in Safari. It draws HQ's pages over synthetic
data at phone through desktop widths, with JavaScript off and on, and checks what
a reader would lose:

- nothing escapes the page sideways, and nothing is out of reach;
- no text runs out of its box or over other text;
- a table fits its region at every width, its rows open;
- text and controls keep their contrast;
- [axe-core](https://github.com/dequelabs/axe-core)'s WCAG A and AA rules and its
  best practices hold, less those `LEFT_OUT` names with why
  (`tools/browser/probes/axe.py`);
- in Chromium, each page's Cumulative Layout Shift stays within 0.1.

Taste (evenness, placement, row height) is judged by eye, by
[Design](Design.md#held-by-eye).

### When a browser test fails

One layout defect fails once, however many classes, engines, widths and shares
found it (`hq/platform/core/verdicts.py`). The verdict names the rule, what a
reader sees broken, the Part that draws it and that Part's file, every place it
was found, and the `dev:look` that draws it again. Work with that look; the full
run stays the judge. In CI, the Browser results job says the verdicts of every
leg.

A failed subtest saves a screenshot named for its page, width and rule under
`var/browser-failures/<task>/`, which that task's next run replaces. A Playwright
trace (`.zip`) beside it holds what the test did: open it with
`uv run --group browser playwright show-trace <file>`. CI uploads the folder.

A test that fails only sometimes is a race a reader can meet. Reproduce it by
taking the reader's steps back to back, and wait on the state the page settles
in, never on a longer timer.

### Adding a check

- **Declare it beside its probe,** as an entry of its module's `CHECKS`
  (`tools/browser/probes/__init__.py` says what an entry holds). The survey
  collects it from there.
- **Give it examples:** markup it must find (`plants`) and markup it must pass
  (`clear`). One test walks them all (`tools/browser/plants.py`), so a check needs
  no test of its own. `dev:look plant/cells/1` draws one.
- **Select markup through `SELECTORS`**
  (`hq/platform/core/tests/browser/selectors.py`), which fails where a selector
  matches nothing. One that some pages lack is declared `optional`, and is held
  on its part's catalog entry.

### The two homelabs

- **The example homelab** (`hq/platform/core/example_estate/`) is what the demo
  shows. `tools/browser/estate.py` reads every page the navigation declares and a
  record's page of each kind. Its values have the shapes and lengths real
  providers give, and are invented: `lint:files` fails on a private host name, and
  on an address outside the ranges set aside for examples.
- **The crowded homelab** lays long names, many rows and long histories on top
  (`crowd()` in `hq/platform/core/tests/crowding.py`), in the test tree so the
  demo never loads them.

Every list page is also filled from its own model with the longest value each
field holds, so a new list is measured at its worst with nothing to add:
`mise run dev:look derived/<app>/<name>`. The widths each gate reads are in
`tools/browser/widths.py`.

### Engines and legs

| To run | Command |
| --- | --- |
| the legs named | `mise run browser <leg>...` (`webkit`, `catalog`, `demo`) |
| another engine | `HQ_BROWSER_ENGINE=chromium` before the command |
| a Playwright channel of that engine | `HQ_BROWSER_CHANNEL=<channel>` before the command |
| one share of a leg, as CI's matrix does | `HQ_SHARD=2/4 mise run browser:webkit` |
| one browser test | `mise run test <label>`, which installs the engine first |

WebKit is the judge. Chromium is a second opinion that runs in CI alone
(`browser:chromium`): the catalog before any script, the example homelab, and
layout shift. CI also walks the catalog on macOS, whose fonts are wider than
Linux's, so a part can fit on Linux and wrap in Safari.

### Policy, fonts and stalls

Every page a gate serves runs under the content security policy HQ sends. A
policy refusal, a console error or an uncaught script error fails the test and
names the page.

A test that stops making progress fails with `Stalled` and says where, and the run
goes on (`hq/platform/core/stalls.py`):

- Progress is a test, a class fixture or a subtest starting, a subtest ending, or
  CPU spent by the process and everything under it. So a loaded machine never
  stalls a test.
- The bound is `HQ_TEST_STALL_SECONDS`, 300 by default. Set `0` to disable it for
  a debugger.
- The report holds every thread's and greenlet's stack, and in a browser gate the
  end of Playwright's log.
- A test that does not stop within 30 seconds more ends its process, which stops
  the run.
- A loop that spins spends CPU, so the watch keeps it. A gate therefore waits on a
  page only through Playwright's own waits, held to a timeout (`bounded` in
  `tools/browser/reading.py`). A spin anywhere else ends at its job's
  `timeout-minutes`.

## Looking at a page

`mise run dev:look <page>...` draws pages in the gates' own browser for you to
look at. `mise run dev:look --help` says how to name a page and what each flag
does, with commands to copy. This section says how a look behaves.

- A catalog entry (`part/notice`) has no server behind it, so it is the quickest
  way to see a change to a shared part.
- A record's page must be of a record the seed holds.
- An unknown page, rule, probe or seed is refused before anything is drawn, with
  exit 64 and the command that looks at the nearest names instead.
- An extension's page needs `--composed`.
- A page that answers anything but 200 fails the run, except a `post:` name, which
  must answer the status its entry declares.
- The page's clock is frozen as the run begins, and shots are taken with
  animations finished.

### What a look keeps

Each run has its own folder, `var/look/<when it began>/`, which its last line
names. Folders older than a day are removed, beyond the newest five.

| File | Holds |
| --- | --- |
| `<page>-<width>.png` | the whole page |
| `<page>-<width>.band-01.png` on | a tall page, one window at a time |
| `<page>-<width>.popover-<id>.png` | one popover of each kind, with `--open` |
| `<page>-<width>.failed.png` | a page that could not be looked at, as it stood |
| `<page>-<width>.txt`, `report.txt` | what the rule found, by page and in all |
| `<page>-<width>.eval.txt`, `.probe.txt` | what `--eval` returned and `--probe` found |
| `base/`, `changed/` | the base's shots, and each pair that differs |

The migrated test database is kept in `var/dev-look/`, so a second run migrates
nothing. Each run works on its own copy.

### Judging a page

`--rule survey` runs every check the gates hold, at the widths and with the folds
and rows open that the page's own gate uses. So what it finds on a page the gates
read is what they fail on. Console errors, script errors and policy refusals
count as findings.

A run that judges takes no screenshots unless you add `--shots`, `--base` or
`--eval`.

`--eval` prints what a script returns. An element in the answer prints as its tag,
id and classes, with the shot that shows it.

### Comparing with a base

`--base <ref>` looks at the same pages at `<ref>`, in a temporary worktree with
the base's own code and data and this checkout's probes. Both sides draw on one
machine, engine and clock, so a shot that holds still is the same file byte for
byte.

- Each shot that differs is copied to `changed/` as `<shot>.before.png` and
  `<shot>.after.png`, with `summary.md` listing them. `--only-shots` makes that
  list the whole report.
- Only new findings fail the run. A finding matches the base's by page, width,
  check and its words, with ids and row numbers taken out and sizes kept to a
  power of four. So one that moved a row or grew a few pixels is not new, and one
  many times larger is.
- A page the base cannot draw is judged here alone, and named.
- A base that cannot be looked at is said in one line, and every finding then
  counts.

The Visual changes job (`browser:changes`) runs this on every pull request, over
every catalog entry and page at 390, 1000 and 1435 pixels. The job's summary holds
the list, and links the pairs in its `layout-changes` artifact. A shot that differs
fails nothing, so read the summary before you call layout work done: open each
pair, and fix each one that got worse.

## Measuring performance

`mise run perf <pages>...` measures how light and fast HQ is, page by page, and
gates nothing. `mise tasks info perf` gives its flags.

| Measured | Numbers |
| --- | --- |
| on the server | time, queries, HTML size and the rows drawn |
| in Chromium | bytes, requests, first and largest contentful paint, script time, long tasks and layout shift |
| of the server | memory and cold start |

- `page q` is the first of each SQL statement a page sends, and `row q` every
  repeat (N+1), which grows with its rows. `page KB` is the HTML outside the rows,
  and `B/row` the bytes of one.
- **Memory** is what the server allocated: its footprint on macOS, its
  proportional set size with swap on Linux, and an image's cgroup `anon`, as a
  release's page shows for production. `docker stats` counts mapped files too, so
  it reads higher.
- **`--base <ref>`** keeps both servers up and asks each page of both in turn. A
  page whose difference is past its own spread is marked moved, and the closing
  line counts those.
- **Extensions:** each side composes the set its own commit can load. Where either
  can load none, both are measured alone, and the closing line says why.
- **A page that answers anything but 200** fails the run, except one the base
  lacks, which is measured here alone.

Each run is kept in `var/perf/`: `<run>.json` has every number, `<run>.txt` the
summary, `<run>.table` every page, and `<run>.<side>.log` a server's output.

To time a page against a base over a few years of records, add `--seed scale`:
an empty database hides a cost that grows with rows. Read the counts before the
times, since load on the machine moves a time and never a count.

For the counts alone, with no browser or base, ask
`mise run manage --scratch -- page_costs <address>`: a page's queries, its repeats,
its rows and its HTML bytes. It counts an ask that derives nothing. A page that
never settles names the derivation that kept running, and what moved it.

Tests hold the counts, and no gate holds a time:

| Held | By |
| --- | --- |
| a page's queries are the same at any size of data, none is sent twice, and a second visit derives nothing | `test_page_budgets` |
| an action's queries are the same at any size | `test_action_budgets` |
| the bytes of a table's row, and of a page with no rows | `test_table_contract` |

`hq/platform/core/bench_requests.py` finds the pages in the URL configuration. A
new route that takes an argument needs an entry in its `SAMPLES`, the seeded record
the route is asked with.

## Tracing

A request, the capability it runs and a worker's pass can be read as traces in
otel-tui, a terminal viewer `mise.toml` pins. Start the viewer in one terminal and
the server in another:

```sh
otel-tui --host 127.0.0.1
OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:4318 mise run dev
```

- The same variable on `mise run smoke:runner` sends the worker's pass.
- Unset, as in every image, nothing of OpenTelemetry loads.
- A web or MCP request is one trace whose id is its request id, with a span for
  each capability it runs. Work it queues continues the trace, as it stays one
  chain in the audit log (`hq/platform/core/tracing.py`).
- A worker's pass is a trace of its own (`hq_runner/tracing.py`).
- No span carries who acted.

## Repository layout

HQ is a Django application managed by uv, and the Go controller is a module of its
own.

```text
hq/
  config/                 settings, URLs and the ASGI entrypoint
  platform/
    application/          use cases, authorization and integration contracts
    core/                 platform persistence, rendering and authentication
    api/                  HTTP adapter and the derived OpenAPI description
    mcp/                  MCP adapter
    search_index/         shared search persistence
  domains/                domain apps, models, commands, declarations and migrations
hq_sdk/                   the supported Python surface for extensions
hq_runner/                the automation worker, an image of its own
hq_bridge/                what HQ and the worker share, in both images
controller/               Go: the controller, hq-host, hq-secrets and hq-edge
templates/  static/       shared and domain templates, authored assets
deploy/                   systemd units, tmpfiles rule, remote targets, host.json shape
composition/              the composed image
demo/                     the static demo site built from HQ's own pages
worker/                   the Cloudflare Worker that verifies providers' webhooks (docs/Security.md)
tools/                    development and CI programs, never in the image (tools/README.md)
mise-tasks/               the tasks outside mise.toml, a file and a folder per CI job
tests/                    synthetic extension fixtures, the SDK consumer, property and shell suites
var/                      ignored local runtime state
```

Tests and migrations sit beside the app they verify. App labels, URL namespaces and
capability names do not follow package paths: `hq.domains.projects` owns the
`projects` app label and its tables.

### Runtime state

HQ refuses to start without `SEVERINO_DATABASE_PATH` and `DJANGO_SECRET_KEY`. Every
mise task that runs Django sets both, so run `manage.py` through one:

| Command | Its database |
| --- | --- |
| `mise run manage --scratch -- <command>` | this checkout's scratch database, in `var/dev/scratch/` |
| `mise run manage -- <command>` | a new empty one in a folder of its own, removed as it ends (`hq/config/sandbox.py`) |

Media, exports and static files default to `var/media`, `var/exports` and
`var/static`. `SEVERINO_MEDIA_ROOT`, `SEVERINO_EXPORTS_ROOT` and
`DJANGO_STATIC_ROOT` override them.

To move a database, stop the application, back it up with its WAL contents, and
check the copy before you point HQ at it.

### Extension environments

Never run `uv sync` over an environment that holds extension wheels: it removes
what the host's lock does not name. Export the runtime dependencies with
`uv export --locked --no-default-groups --no-emit-project`, and install that export
over it. The composed suite installs no extension: it imports their sources through
`PYTHONPATH`.
