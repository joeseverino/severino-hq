#!/usr/bin/env bash
# Prove a pull request's host is checked against every extension, each from a
# copy of its package, that one failure fails the step only after every one
# ran, and that the public log names none of them. An extension pull
# request's check covers every package its admission admits, the set's or
# not; a host pull request's, exactly the set.
set -euo pipefail

repo_dir="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
bin="$work/bin"
checkout="$work/checkout"
mkdir -p "$bin" "$checkout/tools/pipeline"

# docker run: reads the mounts and the package it was handed, prints what an
# extension's check would (its repository), leaves a mark in its copy, and
# fails for the repository or package TEST_FAILING names. Every call is logged.
cat >"$bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "$*" >>"$TEST_CALLS"
src="" repository="" root=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --volume) case "$2" in *:/src) src=${2%:/src} ;; esac; shift ;;
    --env) case "$2" in PLUGIN_REPOSITORY=*) repository=${2#*=} ;; esac; shift ;;
    --plugin-root) root=$2; shift ;;
  esac
  shift
done
[ -f "$src/${root#/src/}/pyproject.toml" ] || { echo "no package at $root" >&2; exit 3; }
touch "$src/checked"
echo "checking $repository"
case "$TEST_FAILING" in "$repository" | "${root##*/}") exit 1 ;; esac
STUB
chmod +x "$bin/docker"

printf '#!/bin/sh\n' >"$checkout/tools/pipeline/check-plugin.sh"
git -C "$checkout" init -q
git -C "$checkout" add .
git -C "$checkout" -c user.name=example -c user.email=ci@example.com -c commit.gpgsign=false \
  commit --no-verify -qm fixture
for package in extensions/extensions/packages/alpha extensions/extensions/packages/beta \
  extensions/extensions/packages/delta extensions/gamma; do
  mkdir -p "$checkout/$package"
  printf '[project]\nname = "example"\n' >"$checkout/$package/pyproject.toml"
done
printf '%s' '{"extensions": [
  {"id": "example.alpha", "repository": "example/extensions", "path": "packages/alpha"},
  {"id": "example.beta", "repository": "example/extensions", "path": "packages/beta"},
  {"id": "example.gamma", "repository": "example/gamma"}]}' >"$checkout/set.json"

fail() { echo "$1" >&2; cat "$work/out" >&2; exit 1; }
# check <passed|failed> <checks run> <repository or package failing> [the pull request's repository]
check() {
  : >"$work/calls"
  rm -rf "$work/temp" "$work/withheld"
  mkdir "$work/temp"
  local ended=passed
  (cd "$checkout" && PATH="$bin:$PATH" TEST_CALLS="$work/calls" TEST_FAILING="$3" \
    RUNNER_TEMP="$work/temp" WITHHELD_DIR="$work/withheld" \
    "$repo_dir/tools/pipeline/check-extensions.sh" set.json example-installer:test ${4:+"$4"}) >"$work/out" 2>&1 || ended=failed
  [ "$ended" = "$1" ] || fail "with '$3' failing for '${4-}', the step $ended"
  [ "$(grep -c 'example-installer:test' "$work/calls")" -eq "$2" ] || fail "with '$3' failing for '${4-}', not $2 checks ran"
  for name in example/extensions example/gamma example.alpha example.gamma delta; do
    if grep -q "$name" "$work/out"; then fail "with '$3' failing for '${4-}', the public log names $name"; fi
  done
}

check passed 3 ""
[ ! -e "$checkout/extensions/gamma/checked" ] || fail "a check ran in the checked-out extension, not a copy"
if grep -q 'packages/delta' "$work/calls"; then fail "a host pull request checked a package the set does not list"; fi
check failed 3 example/gamma
check failed 3 example/extensions
for id in alpha:extensions beta:extensions gamma:gamma; do
  grep -q "checking example/${id#*:}" "$work/withheld/extension-check-example.${id%:*}.log" ||
    fail "the withheld logs do not hold ${id%:*}'s output"
done

# An extension pull request: its admission admits every package under its
# repository's packages/, so each is checked, the set's other extensions too.
check passed 4 "" example/extensions
[ -s "$work/withheld/extension-check-extensions.packages.delta.log" ] || fail "the unlisted package's check output was not withheld"
check failed 4 delta example/extensions
check passed 3 "" example/gamma
echo "extension check tests passed"
