# tools

The programs that develop, check and release HQ: what mise tasks, CI and the
operator's machine run. None of it is in the image (`Dockerfile.dockerignore`
admits nothing from here, and `image:verify:no-dev` fails an image that
carries any of it). So code that `hq` and `tools/` both use lives under `hq`,
and an import contract in `pyproject.toml` (`lint:imports`) refuses an
import of `tools` from outside it.

| Folder | What it holds |
| --- | --- |
| `browser/` | the browser gate (`mise run browser`): the real-browser tests over the example and stress estates, the probes and the survey that judge a page, and the gate that serves it; what HQ's own tests read too stays in `hq/platform/core/tests/browser/` |
| `dev/` | the development server, the local config examples to copy, and the vendoring of the API reference bundle |
| `fonts/` | the source font and the subset of it HQ serves (`mise run fix`) |
| `look/` | `dev:look`, its shots and verdicts, a look against a base, its shares, and `audit:css-usage`'s look over the same pages |
| `gate/` | the inner-loop gate, `check`, `test`'s runs by label and at a ref, and the list of shell files the shell gate checks |
| `lib/` | shell libraries the file tasks source: the heavy-gate lock, the tree export, the composed set, the source URL, the worker's environment |
| `perf/` | `mise run perf` and `audit:mcp`: what HQ costs per page, in memory, at a cold start and in an MCP client, read against a base |
| `audit/` | the ast-grep rules `audit:ast` counts, which report and never fail |
| `pipeline/` | CI and release programs: reports, composition, image checks, the release rehearsals |
| `structural/` | the structural bar and its baseline |
| `lint/` | the locked lint tools (axe-core, browser-compat-data, ESLint, Redocly, Stylelint), installed by `setup:lint-tools`, the browser floor Stylelint and `audit:bcd` hold the stylesheet to, and the import contract that counts the modules in a cycle (`import_cycles.py`) |
| `tests/` | the tests of the top-level modules and of the browser gate |

Each top-level module is one task's program, a derived file's writer, or a
piece several tools read the same way (`task.py`), and its docstring's first
line says which: `head -n 2 tools/*.py` reads them all, and
`mise tasks info <task>` shows what a task runs.

Language: shell (POSIX sh) for a short pipeline of other programs; Python for
anything with logic, run through `uv run`, or plain stdlib at the runner's
floor Python where no toolchain is installed; Node only where the subject is
an npm package. Go lives in `controller/`.
