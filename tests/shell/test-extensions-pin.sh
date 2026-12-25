#!/usr/bin/env bash
# Prove a pin takes back nothing that shipped: it moves only to a pushed commit
# that holds the extensions' main as it stands on their remote, whatever this
# checkout last fetched, and the commit pinned before.
set -euo pipefail

repo_dir="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=example GIT_AUTHOR_EMAIL=dev@example.com
export GIT_COMMITTER_NAME=example GIT_COMMITTER_EMAIL=dev@example.com

ext="$work/extensions" other="$work/other" host="$work/host"
git init -q --bare -b main "$work/origin.git"
git clone -q "$work/origin.git" "$ext" 2>/dev/null
commit() { git -C "$1" -c commit.gpgsign=false commit --no-verify -q --allow-empty -m "$2"; }
commit "$ext" first
git -C "$ext" push -q origin main
mkdir -p "$host/composition"
printf '{"commit": ""}\n' >"$host/composition/extensions.json"

pin() { (cd "$host" && usage_checkout="$ext" "$repo_dir/mise-tasks/extensions/pin") >"$work/out" 2>&1; }
fail() { echo "$1" >&2; cat "$work/out" >&2; exit 1; }
pins() { [ "$(jq -r .commit "$host/composition/extensions.json")" = "$(git -C "$ext" rev-parse "$1")" ]; }

pin || fail "a pushed commit was not pinned"
pins HEAD || fail "another commit was pinned"

git -C "$ext" switch -q -c work
commit "$ext" change
if pin; then fail "a commit nobody pushed was pinned"; fi
git -C "$ext" push -q origin work

# Another change ships meanwhile, which this checkout has not fetched.
git clone -q "$work/origin.git" "$other"
commit "$other" shipped
git -C "$other" push -q origin main
if pin; then fail "a commit without what the extensions' main holds was pinned"; fi
pins main || fail "a refused pin moved"

git -C "$ext" -c commit.gpgsign=false rebase -q origin/main
git -C "$ext" push -q --force origin work
pin || fail "a commit that holds the extensions' main was not pinned"

git -C "$ext" switch -q -C apart origin/main
commit "$ext" apart
git -C "$ext" push -q origin apart
if pin; then fail "a commit without the one pinned now was pinned"; fi
echo "extension pin tests passed"
