#!/bin/sh
# One extension package's contract check against this host, as its CI runs
# it. Run by path where there is no mise (the installer image, the reusable
# workflow); `mise run plugin:check` is the same program.
#   tools/pipeline/check-plugin.sh [--plugin-root PATH] [--own]
# With --own it ends at the package's own lint, types and tests: what a landing
# asks, where CI also walks the host's checks over it and installs its wheel.
# The plugin reference and Django app are read from the package
# (tools/pipeline/plugin_identity.py), where they are declared once.
set -eu
unset CDPATH

usage() {
    echo "usage: $0 [--plugin-root PATH] [--own]" >&2
    exit 2
}

plugin_root=.
own=""
while [ "$#" -gt 0 ]; do
    case "$1" in
        --plugin-root) [ "$#" -ge 2 ] || usage; plugin_root=$2; shift 2 ;;
        --own) own=1; shift ;;
        *) usage ;;
    esac
done

hq_root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$plugin_root"
identity=$(PYTHONPATH="$hq_root" python3 -P -m tools.pipeline.plugin_identity . ${PLUGIN_REPOSITORY:+--repository "$PLUGIN_REPOSITORY"})
plugin_reference=$(printf '%s\n' "$identity" | sed -n 's/^plugin-reference=//p')
django_app=$(printf '%s\n' "$identity" | sed -n 's/^django-app=//p')

# The check runs again under the host's gate verdict (tools/gate/verdict.py),
# whose last line names each failed test and the file under the host's
# var/gate that keeps them whole, with their tracebacks, under the package
# checkout's tree. It imports only its stdlib helpers beside it, run as a
# module from the host's root, so the host is on that one process's path and
# on no path the check below inherits.
if [ -z "${HQ_PLUGIN_CHECK_VERDICT:-}" ]; then
    plugin_root=$(pwd)
    cd "$hq_root"
    exec env HQ_PLUGIN_CHECK_VERDICT=1 HQ_GATE_TREE="$plugin_root" python3 -m tools.gate.verdict "plugin-check:$django_app" \
        "$hq_root/tools/pipeline/check-plugin.sh" --plugin-root "$plugin_root" ${own:+--own}
fi
if ! grep -q '^\[tool\.mypy\]' pyproject.toml; then
    echo "pyproject.toml declares no [tool.mypy]: every extension declares its type check there (docs/Plugins.md)." >&2
    exit 1
fi

# The host's structural rules for a test's read
# of a table cell, of a word a page lacks or of a shared part's markup
# (page-read-by-what-it-says), and a queue item that does not
# say why it is urgent (attention-item-says-why) or, raised by a threshold, not what clears it
# (threshold-says-what-clears-it), and a query added to an address by hand
# (query-added-by-with-query), hold the package's source as they
# hold the host's: each rule's scope reaches src/, read from the package root.
# The host's spelling check reads the package's project whole. Each tool is the
# host's pin, which mise installs where it is missing (an extension's CI sets
# up only uv), or the one on the PATH where mise has no pin. They run here,
# since a scope is read from where it runs.
pinned() { mise -C "$hq_root" which "$1" 2>/dev/null; }
host_tool() {
    pinned "$1" || { mise -C "$hq_root" install --quiet "$1" 2>/dev/null && pinned "$1"; } || command -v "$1" || {
        echo "$1 is not installed: \`mise -C $hq_root install $1\` installs the host's pin, or says why it cannot." >&2
        exit 1
    }
}
ast_grep=$(host_tool ast-grep)
typos=$(host_tool typos)
"$ast_grep" scan -c "$hq_root/tools/lint/ast-grep/sgconfig.yml" --filter '^(cell-read-by-its-text|absent-text-read-from-the-text|page-read-by-what-it-says|attention-item-says-why|threshold-says-what-clears-it|query-added-by-with-query)$' \
    --error=unused-suppression --report-style medium src
"$typos" --config "$hq_root/_typos.toml" .

work=$(mktemp -d "${TMPDIR:-/tmp}/hq-plugin-check.XXXXXX")
trap 'rm -rf -- "$work"' EXIT HUP INT TERM
host_requirements=$work/host-requirements.txt
# The runtime requirements, and the group of what the host's source tests
# import beyond them: the tests below run in this environment.
uv export --project "$hq_root" --locked --no-default-groups --group source-tests --no-emit-project \
    --output-file "$host_requirements" > /dev/null

# An environment of this run's own: a sync makes an environment exactly the
# package's lock, so in the package's shared .venv one run's sync would strip
# the host requirements another run is checking against.
export UV_PROJECT_ENVIRONMENT="$work/dev"
uv sync --quiet --locked --group dev
python=$(uv run --no-sync python -c 'import sys; print(sys.executable)')
uv pip install --quiet --python "$python" --require-hashes -r "$host_requirements"
"$python" -m ruff check src
"$python" -m ruff format --check src
# What the package's source may import, whatever its own Ruff config selects.
"$python" -m ruff check --no-cache --config "$hq_root/tools/pipeline/extension-imports.toml" src

export DJANGO_DEBUG=true
# Each template read once, as the host's gates and production read them.
export DJANGO_TEMPLATE_CACHE=1
export DJANGO_SETTINGS_MODULE=hq.config.settings
# A check never opens the host checkout's own database.
export SEVERINO_DATABASE_PATH="$work/check.sqlite3"
# The settings refuse to load without a signing key. A check signs nothing, and
# this one exists for its processes alone.
DJANGO_SECRET_KEY="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')"
export DJANGO_SECRET_KEY
# The settings name no key holder outside a host's own start. A check signs
# in nowhere, so it names the file holder, which makes a key only when asked.
export SEVERINO_CLIENT_KEY=file
export PYTHONPATH="$hq_root"
# The package's templates are held to the host's declarations, and each of
# its files to the host's file rules, read from this host's tree with no
# extension installed: -P keeps the package root off
# the path, so nothing the package ships can stand in for the host's.
SEVERINO_HQ_PLUGINS='' "$python" -P -m hq.platform.core.plugin_validation src
export SEVERINO_HQ_PLUGINS="$plugin_reference"
# The package's own mypy against the host's typed hq_sdk; its django-stubs
# settings are hq.config.settings_typecheck, with this package installed.
# django-stubs keys mypy's cache on INSTALLED_APPS alone, so a cache kept
# beside the package still names a host model module that has since moved;
# a cache of this run's own costs what a warm one does.
# django-stubs loads the settings while mypy starts, and mypy reports an
# error there only as its own crash; the traceback names the real cause.
MYPYPATH="$hq_root" "$python" -m mypy --show-traceback --cache-dir "$work/mypy"
"$python" "$hq_root/manage.py" check
"$python" "$hq_root/manage.py" makemigrations --check --dry-run "$django_app"
if [ -n "$own" ]; then
    "$python" "$hq_root/manage.py" test "$django_app"
    exit
fi
# The template checks read every template Django loads, so they hold the
# plugin's wording and markup as they hold the host's; the view checks read
# every routed view's source, the plugin's included, and the POST walk holds
# each routed view that takes a post to the shared write views, and the index
# check every model's indexes. A package keeps no copy
# of any of them. Its pages and routes are read where it reaches the host's
# (installed_pages), the host's own crawl being the host suite's.
"$python" "$hq_root/manage.py" test "$django_app" hq.platform.application.tests.test_plugins hq.platform.application.tests.installed_pages \
    hq.platform.application.tests.test_action_words.DeclaredWordsTests \
    hq.platform.application.tests.test_architecture_pages.PageReadCapabilityTests.test_a_page_that_takes_a_post_names_the_commands_it_runs \
    hq.platform.application.tests.test_architecture_primitives.FragmentPrimitiveTests \
    hq.platform.application.tests.test_action_words.CallSiteWordsTests \
    hq.platform.application.tests.test_view_writes.ViewWriteTests.test_no_view_writes_outside_the_runner \
    hq.platform.application.tests.test_architecture.DeliveryAdapterArchitectureTests.test_no_page_paginates_a_list_of_its_own \
    hq.platform.core.tests.test_indexes

# Production installs admitted wheels with --no-deps. Recreate that exact
# dependency boundary in an isolated environment so an undeclared host pin
# fails here instead of after composition. Installing the package directory
# builds and installs its wheel, as `uv build` would.
uv venv --python "$python" "$work/venv"
uv pip install --quiet --python "$work/venv/bin/python" --require-hashes -r "$host_requirements"
uv pip install --quiet --python "$work/venv/bin/python" --no-deps .
uv pip check --python "$work/venv/bin/python"
"$work/venv/bin/python" "$hq_root/manage.py" check
