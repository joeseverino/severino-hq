#!/bin/sh
# A development server in the profile its mise task names (HQ_DEV_PROFILE):
# `secure` for `mise run dev`, `scratch` for `mise run dev:scratch`. The task's
# env says where it listens and what it opens; this refuses what env cannot,
# then serves the production ASGI path, with reload unless `--no-reload` asks
# for the lighter server without the reloader's supervising process.
set -eu
unset CDPATH

root=$(cd -- "$(dirname -- "$0")/../.." && pwd)
cd "$root"
# The extension set this tree can load, said first where one is named.
[ -n "${HQ_LOCAL_PLUGINS:-}" ] || export HQ_EXTENSIONS_SAID=1
# shellcheck source=tools/lib/extension-set.sh
. ./tools/lib/extension-set.sh
compose_extensions

die() {
    echo "$*" >&2
    exit 2
}

profile=${HQ_DEV_PROFILE:?run it as mise run dev or mise run dev:scratch}
host=${UVICORN_HOST:?}
port=${usage_port:-${UVICORN_PORT:?}}
database=${SEVERINO_DATABASE_PATH:?}

# How far an address reaches. Tailscale assigns from 100.64.0.0/10.
reach() {
    case "$1" in
        127.* | ::1 | localhost) echo loopback ;;
        100.6[4-9].* | 100.[7-9][0-9].* | 100.1[01][0-9].* | 100.12[0-7].*) echo tailnet ;;
        *) echo wide ;;
    esac
}

case "$profile" in
    secure)
        [ "$(reach "$host")" != wide ] || die "Refusing to listen on '$host': it reaches past loopback and the tailnet."
        [ "${DJANGO_DEBUG:-}" = 0 ] || die "The proxied server never runs with DEBUG."
        [ "${SEVERINO_ADDRESS#https://}" != "${SEVERINO_ADDRESS:-}" ] || die "SEVERINO_ADDRESS is the https address its proxy serves."
        [ "${SEVERINO_OIDC_ENABLED:-}" = 1 ] || die "The proxied server signs in through single sign-on."
        ;;
    scratch)
        [ "$(reach "$host")" = loopback ] || die "A scratch server listens on loopback only, not '$host'."
        [ "${DJANGO_DEBUG:-}" = 1 ] || die "A scratch server runs with DEBUG on."
        # Its directory is removed by --fresh, so it is this one by name,
        # never a path that only begins with it.
        [ "$(dirname -- "$database")" = "$root/var/dev/scratch" ] \
            || die "A scratch database lives in this checkout's var/dev/scratch, not $database."
        ;;
    *) die "Unknown profile: $profile" ;;
esac

# The automation worker: always beside the long-lived server, so Playbooks
# answers there, and beside a scratch server that asks for it with --runner.
runner=${usage_runner:-false}
[ "$profile" != secure ] || runner=true
# The bridge's socket in a private directory outside the checkout, whose path
# can be longer than a socket's: one per database, which one server serves at
# a time, so the long-lived server and a scratch one in the same checkout keep
# apart, and a server that was killed leaves nothing a later start does not
# reuse.
tmp=${TMPDIR:-/tmp}
bridge="${tmp%/}/hq-bridge-$(printf '%s' "$database" | cksum | cut -d ' ' -f 1)"

# The saved demo, a static site: demo:build rebuilds it only when its sources
# moved, on a database of its own, so the scratch server's env goes first.
if [ "${usage_demo:-false}" = true ]; then
    [ "$runner" != true ] || die "--runner works beside the scratch server; the saved demo is a static site."
    seed=${usage_seed:-showcase}
    site=var/demo
    [ "$seed" = showcase ] || site="var/demo-$seed"
    (
        unset SEVERINO_DATABASE_PATH SEVERINO_MEDIA_ROOT SEVERINO_EXPORTS_ROOT SEVERINO_HQ_PLUGINS PYTHONPATH \
            SEVERINO_INFRASTRUCTURE_ENABLE_PUBLIC_DNS DJANGO_SECRET_KEY
        mise run demo:build "$seed"
    )
    exec uv run python -u -m http.server --bind "$host" --directory "$site" "${usage_port:-0}"
fi

# The list of watched folders is split on spaces, so a path with one is refused
# rather than half-watched.
case "$root${PYTHONPATH:-}" in
    *' '*) die "The checkout or PYTHONPATH holds a path with a space, which the reload list cannot carry: $root:${PYTHONPATH:-}" ;;
esac
# The folders the server's code and templates come from, and each extension's
# sources. Never the checkout whole: the system hands a watcher every change
# under what it watches, and the checkout holds each worktree and test database.
reload_dirs="$root/hq $root/hq_sdk $root/hq_bridge $root/templates"
for dir in $(printf '%s' "${PYTHONPATH:-}" | tr ':' ' '); do
    reload_dirs="$reload_dirs $dir"
done
if [ "${usage_reload:-}" = false ]; then
    serving="without reload: a change takes a restart"
else
    serving="reloading on changes to Python and templates in $reload_dirs"
fi

if [ "${usage_plan:-false}" = true ]; then
    # Before any secret is read or any file touched, so the plan holds neither.
    env | grep -E '^(DJANGO_|SEVERINO_|UVICORN_|HQ_DEV_|PYTHONPATH=)' | grep -Ev '^[A-Z_]*(SECRET_KEY|_SECRET)=' | sort
    echo "serve: $host:$port, $serving"
    echo "controller: none (docs/Development.md, Development servers)"
    if [ "$runner" = true ]; then
        echo "automation: the bridge at $bridge/automation.sock, the worker from var/runner/venv on each doorbell, scanning tools/dev/scratch_playbooks"
    fi
    exit 0
fi

if [ "${usage_sign_in_key:-false}" = true ]; then
    # The key beside this database, made there first if there is none. The
    # command signs no session, so the signing key is a placeholder.
    DJANGO_SECRET_KEY=unused-by-sign-in-key exec uv run python manage.py sign_in_key
fi

if [ "$profile" = secure ] \
    && [ "$(git rev-parse --path-format=absolute --git-dir)" != "$(git rev-parse --path-format=absolute --git-common-dir)" ]; then
    die "The proxied server runs from the main checkout, never a linked worktree. Use mise run dev:scratch."
fi

# A server already on this database would lose it to --fresh, and two servers on one database answer as one estate that is two.
# The system hands a stopped server's number to another program, so the number
# counts only while the program that holds it is the server.
pidfile="$database.pid"
if [ -f "$pidfile" ] && ps -o command= -p "$(cat "$pidfile")" | grep -q 'tools[./]dev[./]'; then
    die "A server already runs on $database (pid $(cat "$pidfile")). Stop it first."
fi

state=$(dirname -- "$database")
# The set a kept scratch database was filled with, "" where none is whole
# (hq/config/trial.py writes seed.env last).
kept=
if [ "$profile" = scratch ]; then
    [ "${usage_fresh:-false}" = true ] || kept=$(sed -n 's/^HQ_DEV_SEED=//p' "$state/seed.env" 2>/dev/null) || kept=
    [ -z "$kept" ] || [ "${usage_seed:-$kept}" = "$kept" ] \
        || die "The scratch database already holds the $kept set. --fresh deletes it, and --seed fills the new one."
    [ -n "$kept" ] || rm -rf -- "$state"
elif [ "${usage_fresh:-false}" = true ]; then
    rm -f -- "$database" "$database-wal" "$database-shm"
fi
mkdir -p "$state"
echo $$ > "$pidfile"

if [ "$profile" = secure ]; then
    # HQ_DEV_OP is the reading command with its arguments, such as `op`.
    # shellcheck disable=SC2086
    DJANGO_SECRET_KEY=$($HQ_DEV_OP read "${HQ_DEV_SECRET_REF:?}")
    export DJANGO_SECRET_KEY
fi

if [ "$profile" = scratch ] && [ -z "$kept" ]; then
    echo "Making a scratch database with the ${usage_seed:-empty} set." >&2
    # The trial the image runs, on this checkout's database.
    uv run python -m hq.config.trial make "$state" "${usage_seed:-empty}" --owner "${HQ_DEV_ACCOUNT:?}"
else
    [ -z "$kept" ] || echo "Opening the scratch database as the last start left it (--fresh deletes it for a new one)." >&2
    uv run python manage.py migrate --noinput --verbosity 0
fi
if [ "$profile" = scratch ]; then
    set -a
    # Written as the database was made (hq/config/trial.py), so there is nothing to follow here.
    # shellcheck source=/dev/null
    . "$state/secret.env"
    # shellcheck source=/dev/null
    . "$state/seed.env"
    set +a
fi

# Uvicorn watches with watchfiles (the dev group), the reloader that reads --reload-dir.
set --
if [ "${usage_reload:-}" != false ]; then
    set -- --reload
    for dir in $reload_dirs; do
        set -- "$@" --reload-dir "$dir"
    done
fi
# The environment's own interpreter, which uv has synced by now: `uv run`
# would stay on as a parent process holding memory of its own.
python=$(uv run python -c 'import sys; print(sys.executable)')
if [ "$runner" = true ]; then
    # The server refuses a directory that is not this account's alone. The
    # watcher outlives every reload, since it watches the reloader's own
    # process, this one once it execs; it starts the worker on each doorbell
    # and removes the directory once this server has stopped
    # (tools/dev/scratch_automation.py).
    (umask 077 && mkdir -p "$bridge")
    SEVERINO_BRIDGE_SOCKET="$bridge/bridge.sock"
    SEVERINO_AUTOMATION_BRIDGE_SOCKET="$bridge/automation.sock"
    export SEVERINO_BRIDGE_SOCKET SEVERINO_AUTOMATION_BRIDGE_SOCKET
    # shellcheck source=tools/lib/runner-environment.sh
    . ./tools/lib/runner-environment.sh
    "$python" -m tools.dev.scratch_automation watch "$$" "$root/$runner_venv/bin/python" &
fi
# Uvicorn on both loopback stacks (tools/dev/serve.py). The migration above
# made the database file before any server opens it; the factory applies what
# a reload brings before the new worker serves.
exec "$python" -m tools.dev.serve --host "$host" --port "$port" "$@"
