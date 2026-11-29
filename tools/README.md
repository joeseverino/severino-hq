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
| `pipeline/` | CI and release programs: reports, composition, image checks, the release rehearsals |
| `structural/` | the structural bar and its baseline |
| `lint/` | the locked lint tools (axe-core, browser-compat-data, ESLint, Redocly, Stylelint), installed by `setup:lint-tools`, and the browser floor Stylelint and `audit:bcd` hold the stylesheet to |
| `tests/` | the tests of the top-level modules and of the browser gate |

The top level holds what the dev tools read the same way (`task.py`: a task's parsed flags, the pages a tool is asked for, a throwaway checkout of a ref), the built demo's check (`demo_check.py`, `browser:demo`), the credential minting (`credentials.py`) and the
permission lists it and its tests read, `audit:image`'s reader of a built
image (`audit_image.py`), `audit:supports`'s asker of the gates' engines
(`audit_supports.py`), `audit:fact-values`'s reader of every fact value a
template writes (`audit_fact_values.py`), `lint:sdk-breaking`, which holds `hq_sdk` to
its base's extensions (`sdk_breaking.py`), `lint:file-lines`, which holds each
source file to the line ceiling (`file_lines.py`), `lint:lazy-imports`, which
holds each `lazy from` import to a name its module defines (`lazy_imports.py`), `lint:source-scans`, which
refuses a command form that breaks something in any tracked text file
(`source_scans.py`), `lint:drift-secret-words`, which writes the automation
worker's copy of HQ's secret words (`secret_words.py`), and the check-or-write every
derived file's writer outside Django runs as its `lint:drift-*` gate
(`derived.py`).

Language: shell (POSIX sh) for a short pipeline of other programs; Python for
anything with logic, run through `uv run`, or plain stdlib at the runner's
floor Python where no toolchain is installed; Node only where the subject is
an npm package. Go lives in `controller/`.
