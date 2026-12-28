#!/bin/sh
# A scratch start told to begin anew removes its database's directory, so a server refuses a
# scratch database anywhere but var/dev/scratch, one that climbs out of it too.
set -eu

repo_dir="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
shell="${SHELL_UNDER_TEST:-/bin/sh}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# The server's plan alone, which it ends on before reading a secret or touching a file.
plan() {
    env -i PATH="$PATH" TMPDIR="$work" HQ_DEV_PROFILE=scratch UVICORN_HOST=127.0.0.1 UVICORN_PORT=8000 \
        SEVERINO_DATABASE_PATH="$repo_dir/$1" DJANGO_DEBUG=1 usage_plan=true \
        "$shell" "$repo_dir/tools/dev/dev.sh" >"$work/out" 2>&1
}

plan var/dev/scratch/db.sqlite3 || { cat "$work/out" >&2; exit 1; }
for outside in var/dev/scratch/../../db.sqlite3 var/dev/db.sqlite3; do
    if plan "$outside"; then echo "a scratch server accepted the database $outside" >&2; exit 1; fi
done
