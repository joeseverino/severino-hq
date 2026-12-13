#!/usr/bin/env bash
# Boots an image the way production does and waits for its health check.
#
#   tools/pipeline/image-health.sh IMAGE
#
# Every container is run with the arguments the image's own hq-host gives a
# copy of production (`hq-host drill`, host.Web), so the release phase and the
# web start here exactly as a host starts them, on an empty database.
#
# Exits non-zero if it never reports healthy, with the container's last log
# lines: printed, or written to WITHHELD_DIR when that is set, because the
# composed image's logs describe the extensions and the Actions log is public.
# Used for the host image (CI) and the composed image (Compose), so both are
# held to the same check.
#
# With UPGRADE_FROM naming the release IMAGE follows, it is an upgrade. That
# release writes its example estate (`manage.py seed standard`,
# hq/platform/core/example_estate), which holds a snapshot of every reading kind
# it declares and the rest of what HQ stores, and IMAGE's release phase
# migrates it and loads every stored value through its shapes (`manage.py
# stored_json`), so a shape that tightens refuses here what it would refuse on
# a host. A release that seeds a scaled estate also seeds the database the web
# serves (`manage.py seed scale`, hq/platform/core/bench.py), which IMAGE's
# release phase migrates and its web loads the same way. Restored from
# UPGRADE_ESTATE (a registry repository), where a copy at UPGRADE_SCALE times
# the bench's counts is kept for UPGRADE_FROM's image, it says how long the
# release phase and the start took, failing on neither. Where none is kept, the
# release seeds it at the tests' small scale, which proves the same and times
# nothing. With UPGRADE_ESTATE_PUBLISH the release seeds it at UPGRADE_SCALE
# and pushes it there; `seed` keeps no set its own shapes refuse.
set -euo pipefail

image="${1:?usage: image-health.sh IMAGE}"
root=$(cd "$(dirname "$0")/../.." && pwd)
name="severino-hq-health-$$"
data="$name-data"
examples="$name-examples"
volume=$data
# Under the checkout, which Colima's VM mounts, as it mounts nothing in /tmp.
mkdir -p "$root/var"
scratch=$(mktemp -d "$root/var/image-health.XXXXXX")
# shellcheck disable=SC2329  # invoked by the EXIT trap below
cleanup() {
  docker rm --force --volumes "$name" "$name-release" "$name-estate" >/dev/null 2>&1 || true
  docker volume rm --force "$data" "$examples" >/dev/null 2>&1 || true
  rm -rf "$scratch"
}
trap cleanup EXIT

# The doorbell, which HQ's account rings, and the application environment.
mkdir "$scratch/bell"
chmod 0777 "$scratch/bell"
printf '%s\n' "DJANGO_SECRET_KEY='ci-only-container-key-0123456789abcdef0123456789abcdef'" \
  "DJANGO_ALLOWED_HOSTS='127.0.0.1'" "SEVERINO_LOG_LEVEL='WARNING'" >"$scratch/app.env"
chmod 0644 "$scratch/app.env"

# The docker arguments IMAGE's hq-host gives a web or release phase
# (`web IMAGE` or `release IMAGE [COMMAND...]`) on the database in $volume.
host_run() {
  docker run --rm --network none --entrypoint /app/deploy/bin/hq-host "$image" drill \
    --name "$name" --data "$volume" --run-dir "$scratch/bell" --app-env "$scratch/app.env" "$@" >"$scratch/args"
  run=()
  while IFS= read -r arg; do run+=("$arg"); done <"$scratch/args"
}

# The error, with the last lines of the log of the run that failed.
log="$scratch/log"
failed() {
  local title=$1 said=$2
  if [ -n "${WITHHELD_DIR:-}" ]; then
    mkdir -p "$WITHHELD_DIR"
    tail -n 200 "$log" >"$WITHHELD_DIR/image-health.log"
    echo "::error title=$title::$said Its log is in this run's sealed failure logs."
  else
    echo "::error title=$title::$said"
    tail -n 40 "$log"
  fi
  exit 1
}

if [ -n "${UPGRADE_FROM:-}" ]; then
  volume=$examples
  host_run release "$UPGRADE_FROM" python manage.py seed standard --owner drill
  docker "${run[@]}" >"$log" 2>&1 || failed "Not seeded" "$UPGRADE_FROM did not write its example estate."
  host_run release "$image"
  docker "${run[@]}" >"$log" 2>&1 || failed "Image not migrated" "The release phase failed on $UPGRADE_FROM's example estate."
  # Each refusal names its table, row, field and the shape's errors: the seed's
  # synthetic rows, never a person's.
  host_run release "$image" python manage.py stored_json
  docker "${run[@]}" >"$log" 2>&1 ||
    failed "Stored values refused" "A value $UPGRADE_FROM's example estate stored does not load through this release's shapes."
  volume=$data

  scale="${UPGRADE_SCALE:?UPGRADE_SCALE says how many times the bench counts to seed}"
  host_run release "$UPGRADE_FROM" python manage.py seed --help
  case "$(docker "${run[@]}" 2>/dev/null)" in
    *--scale*)
      # The kept copy, by the release's image ID, which names the same image
      # by any tag or digest it was pulled by.
      release_id=$(docker image inspect --format '{{.Id}}' "$UPGRADE_FROM")
      estate="${UPGRADE_ESTATE:?UPGRADE_ESTATE names the registry repository the seeded databases are kept in}:${release_id/:/-}-x$scale"
      # The volume's files as tar writes and reads them, by the release's own
      # tar, as root so each keeps its owner.
      mkdir "$scratch/estate"
      volume_tar() {
        docker run --rm --network none --user 0 --entrypoint tar \
          --mount "type=volume,source=$data,target=/data" --mount "type=bind,source=$scratch/estate,target=/estate" \
          "$UPGRADE_FROM" "$@"
      }
      if [ -n "${UPGRADE_ESTATE_PUBLISH:-}" ]; then
        started=$SECONDS
        host_run release "$UPGRADE_FROM" python manage.py seed scale --owner drill --scale "$scale"
        docker "${run[@]}" >"$log" 2>&1 || failed "Not seeded" "$UPGRADE_FROM did not seed its database."
        volume_tar -cpf /estate/estate.tar -C /data .
        printf 'FROM scratch\nCOPY estate.tar /\n' | docker build --quiet --tag "$estate" --file - "$scratch/estate" >/dev/null
        docker push --quiet "$estate" >/dev/null
        echo "$UPGRADE_FROM seeded its database at ${scale}x the bench's counts in $((SECONDS - started))s, kept for each release after it to drill on: $estate"
        exit 0
      elif docker pull --quiet --platform linux/amd64 "$estate" >/dev/null 2>&1; then
        docker create --name "$name-estate" "$estate" none >/dev/null
        docker cp "$name-estate:/estate.tar" "$scratch/estate/estate.tar"
        docker rm "$name-estate" >/dev/null
        volume_tar -xpf /estate/estate.tar -C /data
        echo "$UPGRADE_FROM's database at ${scale}x the bench's counts, as it seeded it once: $estate"
      else
        # The scale the bench's own tests seed at, which takes seconds.
        host_run release "$UPGRADE_FROM" python manage.py seed scale --owner drill --scale 0.05
        docker "${run[@]}" >"$log" 2>&1 || failed "Not seeded" "$UPGRADE_FROM did not seed its database."
        untimed="no timing was taken, since no database at ${scale}x the bench's counts is kept for $UPGRADE_FROM at $estate"
      fi
      ;;
    *)
      echo "$UPGRADE_FROM seeds no scaled estate, so its example estate alone is drilled."
      scale=""
      ;;
  esac
fi

# As a host starts it: the release phase migrates in a container of its own,
# and the web serves only a database it migrated.
started=$SECONDS
host_run release "$image"
docker "${run[@]}" >"$log" 2>&1 || failed "Image not migrated" "The release phase failed."
migrated=$((SECONDS - started))

started=$SECONDS
host_run web "$image"
docker "${run[@]}" >/dev/null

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
# The web's own log, if it fails from here.
docker logs "$name" >"$log" 2>&1
[ -n "$healthy" ] || failed "Image not healthy" "The container did not report healthy within 90 seconds, or exited."

if [ -z "${UPGRADE_FROM:-}" ]; then
  echo "the image came up healthy in ${healthy}s"
  exit 0
fi
if [ -z "$scale" ]; then
  echo "The upgrade from $UPGRADE_FROM loaded every value its example estate stored, and came up healthy in ${healthy}s."
  exit 0
fi
docker exec "$name" python manage.py stored_json ||
  failed "Stored values refused" "A value $UPGRADE_FROM stored does not load through this release's shapes."
if [ -n "${untimed:-}" ]; then
  said="The upgrade from $UPGRADE_FROM migrated and came up healthy, every stored value loading; $untimed."
else
  said="The upgrade from $UPGRADE_FROM migrated in ${migrated}s and came up healthy in ${healthy}s, every stored value loading."
fi
echo "$said"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then echo "$said" >>"$GITHUB_STEP_SUMMARY"; fi
