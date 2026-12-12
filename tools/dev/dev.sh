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
# The extension set this tree can load, said first.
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
        [ "${DJANGO_BEHIND_TLS_PROXY:-}" = 1 ] || die "The proxied server runs behind its TLS proxy."
        [ "${SEVERINO_OIDC_ENABLED:-}" = 1 ] || die "The proxied server signs in through single sign-on."
        ;;
    scratch)
        [ "$(reach "$host")" = loopback ] || die "A scratch server listens on loopback only, not '$host'."
        [ "${DJANGO_DEBUG:-}" = 1 ] || die "A scratch server runs with DEBUG on."
        # Its directory is removed at each start, so it is this one by name,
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
    exec uv run python -u -m http.server --bind "$host" --directory "$site" "$port"
fi

# The checkout and each extension's sources are watched for changes, but for
# what this server never runs: other worktrees, the environment, var/. The
# list is split on spaces, so a path with one is refused rather than
# half-watched.
case "$root${PYTHONPATH:-}" in
    *' '*) die "The checkout or PYTHONPATH holds a path with a space, which the reload list cannot carry: $root:${PYTHONPATH:-}" ;;
esac
reload_dirs="$root"
for dir in $(printf '%s' "${PYTHONPATH:-}" | tr ':' ' '); do
    reload_dirs="$reload_dirs $dir"
done
reload_skipped="$root/.claude/worktrees $root/.venv $root/var"
if [ "${usage_reload:-}" = false ]; then
    serving="without reload: a change takes a restart"
else
    serving="reloading on changes to Python and templates in $reload_dirs, but for $reload_skipped"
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

# A server already on this database would lose it to --fresh or a new scratch
# run, and two servers on one database answer as one estate that is two.
pidfile="$database.pid"
if [ -f "$pidfile" ] && kill -0 "$(cat "$pidfile")" 2>/dev/null; then
    die "A server already runs on $database (pid $(cat "$pidfile")). Stop it first."
fi

state=$(dirname -- "$database")
if [ "$profile" = scratch ] && [ "${usage_keep:-false}" != true ]; then
    rm -rf -- "$state"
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
elif [ ! -f "$state/secret.env" ]; then
    # A throwaway key in the file the scratch tasks load, so a session
    # `mise run dev:session` mints validates here. Worth nothing past this database.
    (umask 077 && printf 'DJANGO_SECRET_KEY=%s\n' "$(openssl rand -hex 32)" > "$state/secret.env")
    DJANGO_SECRET_KEY=$(sed -n 's/^DJANGO_SECRET_KEY=//p' "$state/secret.env")
    export DJANGO_SECRET_KEY
fi

if [ "$profile" = scratch ] && [ ! -f "$state/login" ]; then
    # A new database: migrated, its operator signed up and the data set
    # written in one process, with the settings the set is shown under.
    password=$(openssl rand -hex 12)
    DJANGO_SUPERUSER_PASSWORD=$password uv run python manage.py seed "${usage_seed:-empty}" \
        --owner "${HQ_DEV_ACCOUNT:?}" --env-file "$state/seed.env" --verbosity 0
    (umask 077 && echo "$HQ_DEV_ACCOUNT $password" > "$state/login")
    echo "${usage_seed:-empty}" > "$state/seed"
else
    [ -z "${usage_seed:-}" ] || die "--seed fills a new database, and --keep keeps the last one as it was seeded."
    uv run python manage.py migrate --noinput --verbosity 0
fi
if [ "$profile" = scratch ]; then
    set -a
    # Written by `manage.py seed` at the first start, so there is nothing to follow here.
    # shellcheck source=/dev/null
    . "$state/seed.env"
    set +a
    echo "Sign in as: $(cat "$state/login")" >&2
    # The data set, which the server's closing lines name when it is empty;
    # unknown for a database kept from before it was recorded.
    HQ_DEV_SEED=$(cat "$state/seed" 2>/dev/null || :)
    export HQ_DEV_SEED
fi

# Uvicorn watches with watchfiles (the dev group), the reloader that reads
# --reload-dir and --reload-exclude.
set --
if [ "${usage_reload:-}" != false ]; then
    set -- --reload
    for dir in $reload_dirs; do
        set -- "$@" --reload-dir "$dir"
    done
    # Uvicorn reads an exclude that is no directory as a pattern, which an
    # absolute path cannot be.
    for dir in $reload_skipped; do
        if [ -d "$dir" ]; then
            set -- "$@" --reload-exclude "$dir"
        fi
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
