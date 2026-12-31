#!/usr/bin/env bash
# Go formatting, the generated-code check, the vendor slicer, golangci-lint and the advisory guard:
# the controller's static half, lint:controller. Its race tests are test:controller.
set -euo pipefail
cd "$(dirname "$0")/.."

# lint:controller --fix writes what the first three checks below would refuse, then checks the rest.
fix="${usage_fix:-}"
if [ "$fix" = true ]; then
    gofmt -w .
    go fix ./...
fi

echo "==> gofmt"
# gofmt itself, over every file: golangci-lint fmt never walks a testdata,
# vendor or dot directory, whatever its config says.
out=$(gofmt -l .)
if [ -n "$out" ]; then
    echo "Files need formatting:"
    echo "$out"
    exit 1
fi

echo "==> go fix"
# The toolchain's own modernizers: what go fix would rewrite is code written in
# an older idiom than the pinned Go.
fixdiff=$(go fix -diff ./... 2>/dev/null || true)
if [ -n "$fixdiff" ]; then
    printf '%s\n' "$fixdiff" | sed -n 's/^+++ \(.*\) (new)$/\1/p' >&2
    echo "go fix would change the files above. Run: go fix ./... (in controller/)" >&2
    exit 1
fi

echo "==> generated types match their specs"
# Regenerate in a copy of every file git sees, as they stand, and compare with
# the checkout, so a regenerated file not yet committed passes and only what
# generate changes or writes anew is stale. A check never writes the checkout:
# a gate beside it (the structural bar's graph) reads these files as it runs.
# A generated file git does not track fails too, since CI's checkout would not
# have it.
if [ -z "$(git ls-files '*.gen.go')" ]; then
    echo "no *.gen.go found under controller/." >&2
    exit 1
fi
checkout=$(git rev-parse --show-toplevel)
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
cp "$(git rev-parse --git-path index)" "$scratch/index"
GIT_INDEX_FILE=$scratch/index git add --all
mkdir "$scratch/tree"
git -C "$checkout" archive "$(GIT_INDEX_FILE=$scratch/index git write-tree)" | tar -x -C "$scratch/tree"
(cd "$scratch/tree/controller" && go generate ./...)
drift=$(cd "$scratch/tree" && find controller -name '*.gen.go' | while IFS= read -r generated; do
    cmp -s "$generated" "$checkout/$generated" || printf '%s\n' "$generated"
done)
# Only a file that differs is written: go test runs again each package that reads one written since.
if [ "$fix" = true ]; then
    printf '%s' "$drift" | while IFS= read -r generated || [ -n "$generated" ]; do
        cp "$scratch/tree/$generated" "$checkout/$generated"
    done
elif [ -n "$drift" ]; then
    printf '%s\n' "$drift" >&2
    echo "Generated files differ from their specs. Run: go generate ./... (in controller/) and commit the result." >&2
    exit 1
fi
untracked=$(git ls-files --others --exclude-standard -- '*.gen.go')
if [ -n "$untracked" ]; then
    printf '%s\n' "$untracked" >&2
    echo "Generated files git does not track. Run: git add them." >&2
    exit 1
fi

echo "==> vendor slicer regressions"
python3 api/vendor/test_slice.py

echo "==> golangci-lint"
# Its govet runs every analyzer go vet does, so vet has no step of its own;
# .golangci.yml names the linters.
golangci-lint run ./...

echo "All controller lint checks passed."
