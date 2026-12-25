#!/usr/bin/env bash
# Every pinned extension's own checks (tools/pipeline/check-plugin.sh), run
# against this checkout's host.
#   tools/pipeline/check-extensions.sh INSTALLER
# The packages are those tools/pipeline/pinned_extensions.py fetched, each
# checked in a copy. INSTALLER is the image the checks run in, holding none of
# the job's credentials. Every extension is checked before this fails, so one
# run names all that broke.
#
# The checks run at once, up to one per CPU: each is a single-threaded type
# check and test run, so more would only queue.
#
# This runs in a public log: each check's output goes to
# $WITHHELD_DIR/extension-check-<id>.log, which is sealed, and the log counts,
# once every check has finished.
set -euo pipefail

[ "$#" -eq 1 ] || { echo "usage: $0 INSTALLER" >&2; exit 2; }
installer=$1
scratch="${RUNNER_TEMP:-${TMPDIR:-/tmp}}"
withheld="${WITHHELD_DIR:-$scratch}"
mkdir -p "$withheld"

host="$scratch/host"
mkdir -p "$host"
git archive HEAD | tar -x -C "$host"
chmod -R a+rwX "$host"

checks="$scratch/checks"
python3 -m tools.pipeline.pinned_extensions list >"$checks"

# check N ID PACKAGE: the Nth extension's verdict goes to result-N, so the
# counts keep the list's order whichever finishes first.
check() {
  local work="$scratch/check-$1" result=failed
  cp -a extensions "$work"
  chmod -R a+rwX "$work"
  docker run --rm --network bridge --user 10001:10001 \
    --env HOME=/tmp --env UV_PYTHON_DOWNLOADS=never --env PLUGIN_REPOSITORY="${EXTENSIONS_REPOSITORY:?}" \
    --volume "$host:/host" --volume "$work:/src" \
    --entrypoint sh "$installer" \
    /host/tools/pipeline/check-plugin.sh --plugin-root "/src/$3" \
    >"$withheld/extension-check-$2.log" 2>&1 && result=passed
  echo "$result" >"$scratch/result-$1"
}
export -f check
export scratch withheld host installer
awk '{ print NR "\t" $0 }' "$checks" | xargs -r -n 3 -P "$(getconf _NPROCESSORS_ONLN)" bash -c 'check "$@"' check

failed=0
total=$(grep -c . "$checks" || true)
for ((n = 1; n <= total; n++)); do
  result=$(cat "$scratch/result-$n" 2>/dev/null || echo failed)
  echo "extension $n: $result"
  [ "$result" = passed ] || failed=$((failed + 1))
done

if [ "$failed" -gt 0 ]; then
  echo "::error title=An extension fails this host::$failed of $total extensions fail their checks against this host. Which, and why, is in this run's sealed failure logs."
  exit 1
fi
