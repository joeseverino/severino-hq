#!/usr/bin/env bash
# Runs the test suite inside a composed image and prints what is safe to publish.
#   tools/pipeline/composed-suite.sh IMAGE
# Extension tests name their models, routes and fixtures, and this repository's
# Actions logs are public. The log gets the totals, the ids of failing host tests
# and a count of failing extension tests; the full output goes to WITHHELD_DIR,
# which Compose seals for the operator (tools/pipeline/seal-failure-logs.sh).
# Run from the host checkout: a test id is the host's when its package is here.
set -euo pipefail

image="${1:?usage: composed-suite.sh IMAGE}"
if [ -n "${WITHHELD_DIR:-}" ]; then
  mkdir -p "$WITHHELD_DIR"
  output="$WITHHELD_DIR/composed-suite.log"
else
  output="$(mktemp)"
  trap 'rm -f "$output"' EXIT
fi
full="the full output is in this run's sealed failure logs (mise run failure-logs ${GITHUB_RUN_ID:-RUN_ID})"

status=0
# CI goes in where it is set, since the suite's heavy tests stop anywhere else.
docker run --rm --entrypoint python --env CI \
  --env DJANGO_SECRET_KEY=ci-only-composition-key-0123456789abcdef0123456789abcdef \
  --env DJANGO_ALLOWED_HOSTS=localhost \
  --env SEVERINO_LOG_LEVEL=CRITICAL \
  "$image" manage.py test --verbosity 1 --parallel auto >"$output" 2>&1 || status=$?

grep -E '^(Composed with extensions:|Ran [0-9]+ tests? in|OK|FAILED)' "$output" | sed 's/^/composed suite: /' || true
[ "$status" -eq 0 ] && exit 0

# Each failed test once, by the label that reruns it: a test, the class of a
# class fixture, or a module that did not import. What follows the id on the
# line (a subtest's subject) can name an extension, so it stays in the log.
extension=0
labels=()
while read -r label; do
  if [ -d "${label%%.*}" ]; then
    labels+=("$label")
  else
    extension=$((extension + 1))
  fi
done < <(sed -nE 's/^(FAIL|ERROR): [^ ]+ \((unittest\.loader\._FailedTest\.)?([^ )]+)\)( .*)?$/\3/p' "$output" | awk '!seen[$0]++')

# Worded as a gate's annotation is (tools/gate/verdict.py).
if [ "${#labels[@]}" -gt 0 ]; then
  named="$(printf '%%0A%s' "${labels[@]:0:10}")"
  [ "${#labels[@]}" -le 10 ] || named="$named%0Aand $((${#labels[@]} - 10)) more"
  echo "::error title=Composed suite::Rerun: mise run test --composed ${labels[*]:0:10}$named"
fi
if [ "$extension" -gt 0 ]; then
  echo "::error title=Composed suite::${extension} extension test(s) failed; ${full}."
fi
if ! grep -qE '^Ran [0-9]+ tests? in' "$output"; then
  # Only the exception's type: its message can name an extension's app or model.
  raised="$(grep -E '^[A-Za-z_.]+(Error|Exception|Configured)\b' "$output" | tail -1 | cut -d: -f1 || true)"
  # Django says how many tests it found before it runs the first.
  if grep -qE '^Found [0-9]+ test' "$output"; then
    echo "::error title=Composed suite stopped::The composed suite stopped before its result: ${raised:-no error was printed}; ${full}."
  else
    echo "::error title=Composed suite did not run::The composed suite did not run: ${raised:-the image did not start it}; ${full}."
  fi
fi
exit "$status"
