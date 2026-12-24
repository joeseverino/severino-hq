#!/usr/bin/env bash
# Pushes an image to its registry, and prints it by the digest the push
# reported (NAME@sha256:…), which is what gets signed. Scorecard reads a
# workflow as one that publishes by `docker` and `push` on one line of a step
# (lint:scorecard).
#   tools/pipeline/docker-image.sh push TAG
#   tools/pipeline/docker-image.sh promote PROVEN TAG...
# push sends the local image TAG names. promote puts PROVEN, an image already
# in the registry named by its digest, under each TAG byte for byte: from one
# source, `imagetools create --prefer-index=false` pushes the bytes it fetched
# by digest, an index or a single manifest alike, where the default wraps a
# single manifest in a new index. It fails unless each push reports that digest.
#
# Every digest is the push's own report, since GHCR may not yet answer a read
# of a tag it has just accepted. The pushes' output goes to stderr.
set -euo pipefail

if [ "${1:-}" = push ] && [ "$#" -eq 2 ]; then
  tag=$2
  digest=$(docker push "$tag" | tee /dev/stderr \
    | sed -n 's/.*digest: \(sha256:[0-9a-f]\{64\}\).*/\1/p' | tail -n 1)
  echo "${tag%:*}@${digest:?the push of $tag reported no digest}"
elif [ "${1:-}" = promote ] && [ "$#" -ge 3 ]; then
  proven=$2
  shift 2
  report=$(mktemp)
  trap 'rm -f "$report"' EXIT
  for tag do
    docker buildx imagetools create --prefer-index=false \
      --metadata-file "$report" --tag "$tag" "$proven" >&2
    pushed=$(jq -r '."containerimage.descriptor".digest' "$report")
    if [ "$pushed" != "${proven#*@}" ]; then
      echo "::error::$tag was pushed as $pushed, not ${proven#*@}" >&2
      exit 1
    fi
  done
  echo "$proven"
else
  echo "usage: $0 push TAG | promote PROVEN TAG..." >&2
  exit 2
fi
