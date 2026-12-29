#!/usr/bin/env bash
# Whether the pull request a commit on main merged already proved its tree.
#   tools/pipeline/proven-on-pr.sh [COMMIT] >> "$GITHUB_OUTPUT"
# COMMIT is the pushed commit, GITHUB_SHA by default. Prints `pr=`, `digest=`,
# `runner=` and `composition=` when the merged pull request's last CI run passed
# (every gate and CodeQL are jobs of that run) and its host image, the
# automation worker's image and its composition were each signed by that run,
# at a merge commit whose tree is this one. The tree pins the extensions'
# commit (composition/extensions.json), so the composition of a tree is one. A
# leg that run left out is one its change cannot reach (tools/pipeline/legs.py),
# which main ran before it. Otherwise it prints nothing and says why on stderr
# and in the run's summary, and the push is checked and composed in full. A squash merge of a branch that
# was current with main is that tree; anything else, a main that moved
# underneath it included, is not.
#
# The certificate names the commit whose workflow ran, and that commit's tree is
# the one compared, so what built and signed the image is what was merged. An
# earlier run of the same pull request, whose workflow may have been another,
# signs at another commit. What an image says of itself decides nothing. Needs GH_TOKEN able to read the
# repository's pull requests and runs, a registry login and cosign.
set -euo pipefail

commit="${1:-$GITHUB_SHA}"
repo="$GITHUB_REPOSITORY"
not_proven() {
  echo "checked in full: $1" >&2
  [ -z "${GITHUB_STEP_SUMMARY:-}" ] || echo "Checked and composed in full: $1." >>"$GITHUB_STEP_SUMMARY"
  exit 0
}

[[ "$commit" =~ ^[0-9a-f]{40}$ ]] || not_proven "the commit is not a full SHA"
merged="$(gh api "repos/$repo/commits/$commit/pulls" \
  --jq '[.[] | select(.merged_at != null and .base.ref == "main")][0] | "\(.number) \(.head.sha)"' 2>/dev/null || true)"
read -r pr head <<<"$merged" || true
[[ "${pr:-}" =~ ^[0-9]+$ && "${head:-}" =~ ^[0-9a-f]{40}$ ]] || not_proven "no merged pull request carries this commit"

tree="$(gh api "repos/$repo/git/commits/$commit" --jq .tree.sha 2>/dev/null || true)"
[[ "$tree" =~ ^[0-9a-f]{40}$ ]] || not_proven "the commit's tree could not be read"

# GitHub's record of the run names the commit it called Compose at: the merge
# commit it ran on, which the pull request's head is not.
run="$(gh api "repos/$repo/actions/workflows/ci.yml/runs?event=pull_request&head_sha=$head&per_page=1" \
  --jq '.workflow_runs[0] | "\(.conclusion) \([.referenced_workflows[] | select(.path | contains("/compose.yml@"))][0].sha)"' 2>/dev/null || true)"
read -r conclusion built <<<"$run" || true
[ "${conclusion:-}" = success ] || not_proven "#$pr's CI did not pass on its last commit"
[[ "${built:-}" =~ ^[0-9a-f]{40}$ ]] || not_proven "the commit #$pr's CI ran on could not be read"
[ "$(gh api "repos/$repo/git/commits/$built" --jq .tree.sha 2>/dev/null || true)" = "$tree" ] \
  || not_proven "#$pr's CI ran on a different tree"

# Sets pinned to the image TAG holds, by digest, once it is proven signed by
# Compose for this pull request, at the commit whose tree this is.
prove() {
  local tag=$1 what=$2 digest
  digest="$(docker buildx imagetools inspect "$tag" --format '{{.Manifest.Digest}}' 2>/dev/null || true)"
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || not_proven "#$pr's $what is not in the registry"
  pinned="${tag%:*}@$digest"
  # The workflow file, and the run that called it: a reusable workflow's
  # certificate names the ref and the commit it was called at, whoever called
  # it. One signature that holds to all of this is enough, among any others.
  cosign verify \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    --certificate-identity "https://github.com/$repo/.github/workflows/compose.yml@refs/pull/$pr/merge" \
    --certificate-github-workflow-repository "$repo" \
    --certificate-github-workflow-ref "refs/pull/$pr/merge" \
    --certificate-github-workflow-sha "$built" \
    "$pinned" >/dev/null 2>&1 || not_proven "#$pr's $what was not signed by the CI run on this tree"
}
prove "ghcr.io/$repo:sha-${head::12}" image
image=$pinned
prove "ghcr.io/$repo/runner:sha-${head::12}" "worker image"
runner=$pinned
prove "ghcr.io/$repo/composition:pr-$head" composition

echo "pr=$pr"
echo "digest=$image"
echo "runner=$runner"
echo "composition=$pinned"
