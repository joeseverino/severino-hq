#!/usr/bin/env bash
# Prove a host is checked against every pinned extension and its own example,
# each from a copy of its package, that one failure fails the step only after
# every one ran, and that the public log names the example alone.
set -euo pipefail

repo_dir="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
bin="$work/bin"
checkout="$work/checkout"
mkdir -p "$bin" "$checkout/tools/pipeline"

# docker run: reads the mounts and the package it was handed, prints what an
# extension's check would (its package), leaves a mark in its copy, and
# fails for the package TEST_FAILING names. Every call is logged.
cat >"$bin/docker" <<'STUB'
#!/usr/bin/env bash
echo "$*" >>"$TEST_CALLS"
src="" root=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --volume) case "$2" in *:/src) src=${2%:/src} ;; esac; shift ;;
    --plugin-root) root=$2; shift ;;
  esac
  shift
done
[ -f "$src/${root#/src/}/pyproject.toml" ] || { echo "no package at $root" >&2; exit 3; }
touch "$src/checked"
name=${root##*/}
[ "$name" != . ] || name=example
echo "checking $name"
[ "$TEST_FAILING" != "$name" ]
STUB
chmod +x "$bin/docker"

printf '#!/bin/sh\n' >"$checkout/tools/pipeline/check-plugin.sh"
mkdir -p "$checkout/examples/extension"
touch "$checkout/examples/extension/pyproject.toml"
git -C "$checkout" init -q
git -C "$checkout" add .
git -C "$checkout" -c user.name=example -c user.email=ci@example.com -c commit.gpgsign=false \
  commit --no-verify -qm fixture
for name in alpha beta gamma; do
  package="$checkout/extensions/packages/$name"
  mkdir -p "$package/src/example_$name"
  printf '[project]\nname = "example-%s"\n' "$name" >"$package/pyproject.toml"
  printf 'plugin = PluginManifest(id="example.%s", distribution="example-%s", django_apps=("example_%s",))\n' \
    "$name" "$name" "$name" >"$package/src/example_$name/plugin.py"
done

fail() { echo "$1" >&2; cat "$work/out" >&2; exit 1; }
# check <passed|failed> <checks run> <package failing>
check() {
  : >"$work/calls"
  rm -rf "$work/temp" "$work/withheld"
  mkdir "$work/temp"
  local ended=passed
  (cd "$checkout" && PATH="$bin:$PATH" TEST_CALLS="$work/calls" TEST_FAILING="$3" \
    RUNNER_TEMP="$work/temp" WITHHELD_DIR="$work/withheld" PYTHONPATH="$repo_dir" \
    EXTENSIONS_REPOSITORY=example/extensions \
    "$repo_dir/tools/pipeline/check-extensions.sh" example-installer:test) >"$work/out" 2>&1 || ended=failed
  [ "$ended" = "$1" ] || fail "with '$3' failing, the step $ended"
  [ "$(grep -c 'example-installer:test' "$work/calls")" -eq "$2" ] || fail "with '$3' failing, not $2 checks ran"
  for name in example/extensions alpha beta gamma; do
    if grep -q "$name" "$work/out"; then fail "with '$3' failing, the public log names $name"; fi
  done
}

check passed 4 ""
[ ! -e "$checkout/extensions/checked" ] || fail "a check ran in the fetched extensions, not a copy"
check failed 4 example
grep -q "checking example" "$work/out" || fail "the public log does not hold the example's output"
check failed 4 beta
grep -q "1 of 3 extensions fail" "$work/out" || fail "the count is not of the pinned extensions"
for name in alpha beta gamma; do
  grep -q "checking $name" "$work/withheld/extension-check-example.$name.log" ||
    fail "the withheld logs do not hold $name's output"
done
rm -r "$checkout/extensions"
check passed 1 ""
echo "extension check tests passed"
