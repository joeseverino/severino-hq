#!/usr/bin/env bash
# Every pinned extension's own checks (tools/pipeline/check-plugin.sh), and the
# host's example extension's, run against this checkout's host.
#   tools/pipeline/check-extensions.sh INSTALLER
# The packages are those tools/pipeline/pinned_extensions.py fetched, each
# checked in a copy. INSTALLER is the image the checks run in, holding none of
# the job's credentials. Every extension is checked before this fails, so one
# run names all that broke.
#
# The checks run at once, up to one per CPU: each is a single-threaded type
# check and test run, so more would only queue.
#
# This runs in a public log: each pinned extension's output goes to
# $WITHHELD_DIR/extension-check-<id>.log, which is sealed, and the log counts,
# once every check has finished. The example is this repository's, checked
# with no private name in reach, so the log names it and shows why it failed.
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

pinned="$scratch/pinned"
python3 -m tools.pipeline.pinned_extensions list >"$pinned"

# check N LOG SOURCE PACKAGE: the Nth extension's verdict goes to result-N, so
# the counts keep the list's order whichever finishes first.
check() {
  local work="$scratch/check-$1" result=failed repository="" part=""
  # The production image runs the pinned extensions' tests, and holds no example.
  [ "$1" = example ] || { repository=${EXTENSIONS_REPOSITORY:?}; part=--composed; }
  cp -a "$3" "$work"
  chmod -R a+rwX "$work"
  docker run --rm --network bridge --user 10001:10001 \
    --env HOME=/tmp --env UV_PYTHON_DOWNLOADS=never --env PLUGIN_REPOSITORY="$repository" \
    --volume "$host:/host" --volume "$work:/src" \
    --entrypoint sh "$installer" \
    /host/tools/pipeline/check-plugin.sh --plugin-root "/src/$4" ${part:+"$part"} \
    >"$2" 2>&1 && result=passed
  echo "$result" >"$scratch/result-$1"
}
export -f check
export scratch host installer
{
  awk -v kept="$withheld/extension-check-" '{ print NR, kept $1 ".log", "extensions", $2 }' "$pinned"
  echo "example $scratch/example.log examples/extension ."
} | xargs -n 4 -P "$(getconf _NPROCESSORS_ONLN)" bash -c 'check "$@"' check

verdict() { cat "$scratch/result-$1" 2>/dev/null || echo failed; }
failed=0
total=$(grep -c . "$pinned" || true)
for ((n = 1; n <= total; n++)); do
  result=$(verdict "$n")
  echo "extension $n: $result"
  [ "$result" = passed ] || failed=$((failed + 1))
done
example=$(verdict example)
echo "example extension: $example"

if [ "$example" != passed ]; then
  cat "$scratch/example.log"
  echo "::error title=The example extension fails this host::Its output is in this step's log, and mise run test:plugin-check reruns it."
fi
if [ "$failed" -gt 0 ]; then
  echo "::error title=An extension fails this host::$failed of $total extensions fail their checks against this host. Which, and why, is in this run's sealed failure logs."
fi
[ "$failed" -eq 0 ] && [ "$example" = passed ]
