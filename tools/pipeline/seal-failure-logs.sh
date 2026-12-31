#!/usr/bin/env bash
# Seals a failed run's private output for the operator alone.
#   tools/pipeline/seal-failure-logs.sh DIR OUT
# DIR holds what the public log withheld. OUT is DIR as a tarball encrypted to
# failure-log-recipients.txt, and to FAILURE_LOG_CONTROLLER_RECIPIENT where the
# workflow sets it: an artifact anyone can download and only the holder of a
# matching identity can open (`mise run failure-logs`, or HQ's controller,
# which says why the job failed). Prints nothing from DIR, except where the job
# read no extension (COMPOSES_HOST_ALONE, tools/pipeline/pinned_extensions.py):
# what is withheld there is this repository's own, so the log shows it and
# nothing is sealed.
set -euo pipefail

dir="${1:?usage: seal-failure-logs.sh DIR OUT}"
out="${2:?usage: seal-failure-logs.sh DIR OUT}"
recipients=tools/pipeline/failure-log-recipients.txt

if [ -z "$(find "$dir" -type f -size +0 -print -quit 2>/dev/null)" ]; then
  echo "nothing withheld from this run's log"
  exit 0
fi

if [ "${COMPOSES_HOST_ALONE:-}" = true ]; then
  find "$dir" -type f -size +0 -print -exec cat {} \;
  exit 0
fi

# age is one of the pinned tools (mise.toml); the workflow installs it.
command -v age >/dev/null || { echo "age is not installed (mise install age)." >&2; exit 1; }

tarball="$(mktemp)"
trap 'rm -f "$tarball"' EXIT
(cd "$dir" && find . -type f -size +0 -print0) | tar -czf "$tarball" -C "$dir" --null -T -

# The controller's recipient is optional, so a key age refuses beside the
# operator's (a classic one beside the post-quantum one) costs only the
# controller's copy: the operator's is sealed either way.
controller="${FAILURE_LOG_CONTROLLER_RECIPIENT:-}"
if [ -n "$controller" ] && ! refused="$(age --encrypt --recipients-file "$recipients" --recipient "$controller" --output "$out" "$tarball" 2>&1)"; then
  echo "::warning::Sealed for the operator alone: age refused FAILURE_LOG_CONTROLLER_RECIPIENT ($(printf '%s\n' "$refused" | head -n 1)). Make the controller's key with age-keygen -pq."
  controller=""
fi
if [ -z "$controller" ]; then
  age --encrypt --recipients-file "$recipients" --output "$out" "$tarball"
fi
echo "sealed $(find "$dir" -type f -size +0 | wc -l | tr -d ' ') withheld log(s)"
