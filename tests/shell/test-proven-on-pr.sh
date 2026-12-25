#!/usr/bin/env bash
# Prove a push is promoted only on full proof, and checked in full otherwise.
# Proof covers the host image, the automation worker's image and the
# composition alike.
set -euo pipefail

repo_dir="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
bin="$work/bin"
mkdir -p "$bin"

tree="0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f"
commit="fedcba9876543210fedcba9876543210fedcba98"
head_sha="0123456789abcdef0123456789abcdef01234567"
digest="sha256:$(printf 'a%.0s' $(seq 64))"
runner_digest="sha256:$(printf 'b%.0s' $(seq 64))"
composed_digest="sha256:$(printf 'c%.0s' $(seq 64))"

cat >"$bin/gh" <<'STUB'
#!/bin/sh
case "$2" in
  */pulls) [ -n "$TEST_PR" ] && echo "$TEST_PR $TEST_HEAD" || echo "null null" ;;
  */git/commits/*) echo "$TEST_COMMIT_TREE" ;;
  */runs*) echo "$TEST_CONCLUSION" ;;
esac
STUB
# The worker's image is ghcr.io/example/hq/runner; each answer is its own.
cat >"$bin/docker" <<'STUB'
#!/bin/sh
case "$*" in
  */runner*Manifest.Digest*) [ -n "$TEST_RUNNER_DIGEST" ] && echo "$TEST_RUNNER_DIGEST" || exit 1 ;;
  */composition:pr-"$TEST_HEAD"*Manifest.Digest*) [ -n "$TEST_COMPOSED_DIGEST" ] && echo "$TEST_COMPOSED_DIGEST" || exit 1 ;;
  *Manifest.Digest*) [ -n "$TEST_DIGEST" ] && echo "$TEST_DIGEST" || exit 1 ;;
  */composition@*.Image*) printf '{"config":{"Labels":{"dev.severino.hq.tree":"%s"}}}\n' "$TEST_COMPOSED_TREE" ;;
  */runner*.Image*) printf '{"config":{"Labels":{"dev.severino.hq.tree":"%s"}}}\n' "$TEST_RUNNER_TREE" ;;
  *.Image*) printf '{"config":{"Labels":{"dev.severino.hq.tree":"%s"}}}\n' "$TEST_TREE" ;;
esac
STUB
cat >"$bin/cosign" <<'STUB'
#!/bin/sh
signed=$TEST_SIGNED_PR workflow=ci.yml
case "$*" in
  */runner@*) signed=$TEST_RUNNER_SIGNED_PR ;;
  */composition@*) signed=$TEST_COMPOSED_SIGNED_PR workflow=$TEST_COMPOSED_SIGNER ;;
esac
case "$*" in
  *"/workflows/$workflow@refs/pull/$signed/merge --certificate-github-workflow-repository example/hq --certificate-github-workflow-ref refs/pull/${TEST_CALLED_BY-$signed}/merge "*) exit 0 ;;
esac
exit 1
STUB
chmod +x "$bin/gh" "$bin/docker" "$bin/cosign"

proof() {
  (cd "$repo_dir" && PATH="$bin:$PATH" GITHUB_REPOSITORY=example/hq GITHUB_SHA="${SHA-$commit}" \
    GITHUB_STEP_SUMMARY="$work/summary" \
    TEST_PR="${PR-176}" TEST_HEAD="$head_sha" TEST_CONCLUSION="${CONCLUSION-success}" \
    TEST_COMMIT_TREE="${COMMIT_TREE-$tree}" \
    TEST_COMPOSED_DIGEST="${COMPOSED_DIGEST-$composed_digest}" TEST_COMPOSED_TREE="${COMPOSED_TREE-$tree}" \
    TEST_COMPOSED_SIGNED_PR="${COMPOSED_SIGNED-176}" TEST_COMPOSED_SIGNER="${COMPOSED_SIGNER-compose.yml}" \
    TEST_DIGEST="${DIGEST-$digest}" TEST_TREE="${TREE-$tree}" TEST_SIGNED_PR="${SIGNED-176}" \
    TEST_RUNNER_DIGEST="${RUNNER_DIGEST-$runner_digest}" TEST_RUNNER_TREE="${RUNNER_TREE-$tree}" \
    TEST_RUNNER_SIGNED_PR="${RUNNER_SIGNED-176}" \
    tools/pipeline/proven-on-pr.sh 2>/dev/null)
}
expect_unproven() {
  if [ -n "$(proof)" ]; then echo "promoted without proof: $1" >&2; exit 1; fi
}

[ "$(proof)" = "pr=176
digest=ghcr.io/example/hq@$digest
runner=ghcr.io/example/hq/runner@$runner_digest
composition=ghcr.io/example/hq/composition@$composed_digest" ] || { echo "full proof was not promoted" >&2; exit 1; }
[ ! -e "$work/summary" ] || { echo "a proven push says it was checked in full" >&2; exit 1; }
PR="" expect_unproven "no merged pull request"
grep -q "in full: no merged pull request" "$work/summary" || { echo "the run's summary does not say why a push is checked in full" >&2; exit 1; }
CONCLUSION=failure expect_unproven "the pull request's CI failed"
CONCLUSION="" expect_unproven "the pull request's CI has not finished"
DIGEST="" expect_unproven "no image in the registry"
TREE=0000000000000000000000000000000000000000 expect_unproven "a different tree"
SIGNED=999 expect_unproven "signed by another pull request's run"
RUNNER_DIGEST="" expect_unproven "no worker image in the registry"
RUNNER_TREE=0000000000000000000000000000000000000000 expect_unproven "a worker image from a different tree"
RUNNER_SIGNED=999 expect_unproven "a worker image signed by another pull request's run"
COMPOSED_DIGEST="" expect_unproven "no composition in the registry"
COMPOSED_TREE=0000000000000000000000000000000000000000 expect_unproven "a composition of a different tree"
COMPOSED_SIGNED=999 expect_unproven "a composition signed for another pull request"
COMPOSED_SIGNER=ci.yml expect_unproven "a composition signed by another workflow than Compose"
TEST_CALLED_BY=999 expect_unproven "signed by a workflow another pull request's run called"
COMMIT_TREE="" expect_unproven "a commit whose tree GitHub does not say"
SHA=ffff expect_unproven "a commit that is not a full SHA"
echo "proven-on-pr promotion tests passed"
