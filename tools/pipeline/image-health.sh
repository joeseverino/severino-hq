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
# a host. That release then loads what IMAGE stores the same way, as a rollback
# by hand has it do. It also seeds the database the web serves (`manage.py seed
# scale`, hq/platform/core/bench.py), which IMAGE's release phase migrates and
# its web loads the same way.
set -euo pipefail

image="${1:?usage: image-health.sh IMAGE}"
root=$(cd "$(dirname "$0")/../.." && pwd)
name="severino-hq-health-$$"
data="$name-data"
examples="$name-examples"
back="$name-back"
volume=$data
# Under the checkout, which Colima's VM mounts, as it mounts nothing in /tmp.
mkdir -p "$root/var"
scratch=$(mktemp -d "$root/var/image-health.XXXXXX")
# shellcheck disable=SC2329  # invoked by the EXIT trap below
cleanup() {
  docker rm --force --volumes "$name" "$name-release" >/dev/null 2>&1 || true
  docker volume rm --force "$data" "$examples" "$back" >/dev/null 2>&1 || true
  rm -rf "$scratch"
}
trap cleanup EXIT

# The doorbell, which HQ's account rings, and the application environment.
mkdir "$scratch/bell"
chmod 0777 "$scratch/bell"
printf '%s\n' "DJANGO_SECRET_KEY='ci-only-container-key-0123456789abcdef0123456789abcdef'" \
  "SEVERINO_LOG_LEVEL='WARNING'" >"$scratch/app.env"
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

  # And back: a rollback by hand keeps this release's database, so what this
  # release stores, each certificate's report among it, loads there too.
  volume=$back
  host_run release "$image" python manage.py seed standard --owner drill
  docker "${run[@]}" >"$log" 2>&1 || failed "Not seeded" "This release did not write its example estate."
  host_run release "$UPGRADE_FROM" python manage.py stored_json
  docker "${run[@]}" >"$log" 2>&1 ||
    failed "Not gone back on" "$UPGRADE_FROM refuses a value this release's example estate stored, so HQ would fail after a rollback by hand. Store it where that release does not look."
  volume=$data

  # The scale the bench's own tests seed at, which takes seconds.
  host_run release "$UPGRADE_FROM" python manage.py seed scale --owner drill --scale 0.05
  docker "${run[@]}" >"$log" 2>&1 || failed "Not seeded" "$UPGRADE_FROM did not seed its database."
fi

# As a host starts it: the release phase migrates in a container of its own,
# and the web serves only a database it migrated.
host_run release "$image"
docker "${run[@]}" >"$log" 2>&1 || failed "Image not migrated" "The release phase failed."
if [ -n "${UPGRADE_FROM:-}" ]; then
  # The web then starts on it as `hq-host restore` leaves an archive's database.
  host_run release "$image" python manage.py release --restored
  docker "${run[@]}" >"$log" 2>&1 || failed "Not restored" "The release phase did not ready $UPGRADE_FROM's database as a restore does."
fi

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
docker exec "$name" python manage.py stored_json ||
  failed "Stored values refused" "A value $UPGRADE_FROM stored does not load through this release's shapes."
echo "The upgrade from $UPGRADE_FROM migrated and came up healthy, every stored value loading."
