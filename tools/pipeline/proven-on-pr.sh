#!/usr/bin/env bash
# Whether the pull request a commit on main merged already proved its tree.
#   tools/pipeline/proven-on-pr.sh [COMMIT] >> "$GITHUB_OUTPUT"
# COMMIT is the pushed commit, GITHUB_SHA by default. Prints `pr=`, `digest=`,
# `runner=` and `composition=` when the merged pull request's last CI run passed
# (every gate and CodeQL are jobs of that run) and its host image, the
# automation worker's image and its composition were each built from this exact
# tree and signed by that pull request's run. The tree pins the extensions'
# commit (composition/extensions.json), so the composition of a tree is one. A
# leg that run left out is one its change cannot reach (tools/pipeline/legs.py),
# which main ran before it. Otherwise it prints nothing and says why on stderr
# and in the run's summary, and the push is checked and composed in full. A squash merge of a branch that
# was current with main is that tree; anything else, a main that moved
# underneath it included, is not.
#
# The workflow that built the image is part of the tree compared, so what ran
# on the pull request is what was merged. Needs GH_TOKEN able to read the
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

conclusion="$(gh api "repos/$repo/actions/workflows/ci.yml/runs?event=pull_request&head_sha=$head&per_page=1" \
  --jq '.workflow_runs[0].conclusion // ""' 2>/dev/null || true)"
[ "$conclusion" = success ] || not_proven "#$pr's CI did not pass on its last commit"

# Sets pinned to the image TAG holds, by digest, once it is proven built from
# this tree and signed by WORKFLOW for this pull request.
prove() {
  local tag=$1 workflow=$2 what=$3 digest built
  digest="$(docker buildx imagetools inspect "$tag" --format '{{.Manifest.Digest}}' 2>/dev/null || true)"
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || not_proven "#$pr's $what is not in the registry"
  pinned="${tag%:*}@$digest"
  built="$(docker buildx imagetools inspect "$pinned" --format '{{json .Image}}' 2>/dev/null \
    | jq -r '.config.Labels["dev.severino.hq.tree"] // ""' || true)"
  [ "$built" = "$tree" ] || not_proven "#$pr's $what was built from a different tree"
  # The workflow file, and the run that called it: a reusable workflow's
  # certificate names the ref it was called at, whoever called it.
  cosign verify \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com \
    --certificate-identity "https://github.com/$repo/.github/workflows/$workflow@refs/pull/$pr/merge" \
    --certificate-github-workflow-repository "$repo" \
    --certificate-github-workflow-ref "refs/pull/$pr/merge" \
    "$pinned" >/dev/null 2>&1 || not_proven "#$pr's $what was not signed by its own CI run"
}
prove "ghcr.io/$repo:sha-${head::12}" ci.yml image
image=$pinned
prove "ghcr.io/$repo/runner:sha-${head::12}" ci.yml "worker image"
runner=$pinned
prove "ghcr.io/$repo/composition:pr-$head" compose.yml composition

echo "pr=$pr"
echo "digest=$image"
echo "runner=$runner"
echo "composition=$pinned"
