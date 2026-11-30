#!/usr/bin/env bash
# Boots an image the way production does and waits for its health check.
#
#   tools/pipeline/image-health.sh IMAGE [ENV=VALUE ...]
#
# Exits non-zero if it never reports healthy, with the container's last log
# lines: printed, or written to WITHHELD_DIR when that is set, because the
# composed image's logs describe the extensions and the Actions log is public.
# Used for the host image (CI) and the composed image (Compose), so both are
# held to the same check.
#
# With UPGRADE_FROM naming the release IMAGE follows, it is an upgrade: that
# release migrates the database and seeds it at UPGRADE_SCALE times the bench's
# counts (`manage.py seed scale`, hq/platform/core/bench.py), IMAGE's release phase migrates what it
# left, and once IMAGE serves, every stored value loads through its shapes
# (`manage.py stored_json`). It says how long the release phase and the start
# took, and fails on neither.
set -euo pipefail

image="${1:?usage: image-health.sh IMAGE [ENV=VALUE ...]}"
shift
name="severino-hq-health-$$"
data="$name-data"
# shellcheck disable=SC2329  # invoked by the EXIT trap below
cleanup() {
  docker rm --force "$name" "$name-release" "$name-seed" >/dev/null 2>&1 || true
  docker volume rm --force "$data" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# The error, with the last log lines of the container that failed.
failed() {
  local title=$1 said=$2 container=$3
  if [ -n "${WITHHELD_DIR:-}" ]; then
    mkdir -p "$WITHHELD_DIR"
    docker logs --tail 200 "$container" >"$WITHHELD_DIR/image-health.log" 2>&1
    echo "::error title=$title::$said Its log is in this run's sealed failure logs."
  else
    echo "::error title=$title::$said"
    docker logs --tail 40 "$container" 2>&1
  fi
  exit 1
}

env_args=(
  --env DJANGO_SECRET_KEY=ci-only-container-key-0123456789abcdef0123456789abcdef
  --env DJANGO_ALLOWED_HOSTS=127.0.0.1
  --env SEVERINO_LOG_LEVEL=WARNING
  --mount "type=volume,source=$data,target=/data"
)
for pair in "$@"; do env_args+=(--env "$pair"); done

if [ -n "${UPGRADE_FROM:-}" ]; then
  scale="${UPGRADE_SCALE:?UPGRADE_SCALE says how many times the bench counts to seed}"
  started=$SECONDS
  docker run --name "$name-seed" "${env_args[@]}" "$UPGRADE_FROM" \
    python manage.py seed scale --owner drill --scale "$scale" >/dev/null 2>&1 ||
    failed "Not seeded" "$UPGRADE_FROM did not seed its database." "$name-seed"
  echo "$UPGRADE_FROM seeded its database at ${scale}x the bench's counts in $((SECONDS - started))s"
fi

# As a host starts it: the release phase migrates in a container of its own,
# and the web serves only a database it migrated.
started=$SECONDS
docker run --name "$name-release" "${env_args[@]}" "$image" python manage.py release >/dev/null 2>&1 ||
  failed "Image not migrated" "The release phase failed." "$name-release"
migrated=$((SECONDS - started))

started=$SECONDS
docker run --detach --name "$name" \
  --publish 127.0.0.1::8000 \
  --health-interval 2s --health-timeout 3s --health-retries 5 --health-start-period 1s \
  "${env_args[@]}" "$image" >/dev/null

# Unhealthy is not final: Docker reports healthy again once a later check
# passes. Only the deadline, or a container that exited, ends it.
deadline=$((started + 90))
healthy=""
while [ "$SECONDS" -lt "$deadline" ]; do
  case "$(docker inspect --format '{{.State.Status}} {{.State.Health.Status}}' "$name")" in
    *" healthy") healthy=$((SECONDS - started)); break ;;
    exited*|dead*) break ;;
  esac
  sleep 2
done
[ -n "$healthy" ] ||
  failed "Image not healthy" "The container did not report healthy within 90 seconds, or exited." "$name"

if [ -z "${UPGRADE_FROM:-}" ]; then
  echo "the image came up healthy in ${healthy}s"
  exit 0
fi
# Each refusal names its table, row, field and the shape's errors: the seed's
# synthetic rows, never a person's.
docker exec "$name" python manage.py stored_json ||
  failed "Stored values refused" "A value $UPGRADE_FROM stored does not load through this release's shapes." "$name"
said="The upgrade from $UPGRADE_FROM migrated in ${migrated}s and came up healthy in ${healthy}s, every stored value loading."
echo "$said"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then echo "$said" >>"$GITHUB_STEP_SUMMARY"; fi
