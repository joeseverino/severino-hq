#!/usr/bin/env bash
# Runs HQ under severino-hq-web.service through a boot, a crash and a reboot,
# on the host the playbook's scenario set up for the release it records
# (image:verify:playbook runs it there, between the apply and the destroy,
# beside the registry that task runs).
#
#   tools/pipeline/host-boot-drill.sh
#
# A boot starts HQ before its environment is rendered: the unit must wait,
# start nothing, and leave the file's path alone, then come up healthy once
# the file is there. A crash and a reboot must bring it back the same way. A
# release that cannot serve must fail its start, and the previous release
# must come back, as a deploy's rollback brings it back. The unit runs as the
# playbook installed it, with the drop-ins every HQ service shares, so the
# drill proves HQ serves inside its sandbox and comes back however often it
# is started.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck source=tools/lib/local-registry.sh
. "$root/tools/lib/local-registry.sh"

secrets=/run/severino-hq-secrets/web
env_file="$secrets/severino_hq_env"
dropin=/etc/systemd/system/severino-hq-web.service.d
pinned=$(cat /var/lib/severino-hq/release)

fail() {
  echo "::error title=Host boot drill::$1"
  sudo systemctl status --no-pager --lines 30 severino-hq-web.service || true
  exit 1
}

# Wait up to $2 seconds for the unit to be $1.
await() {
  local deadline=$((SECONDS + $2))
  while [ "$SECONDS" -lt "$deadline" ]; do
    [ "$(systemctl show --property ActiveState --value severino-hq-web.service)" = "$1" ] && return 0
    sleep 1
  done
  return 1
}

render() { sudo sh "$root/deploy/ansible/molecule/shared/render"; }

# A boot: /run is empty, and the unit starts before the render.
boot() {
  sudo systemctl stop severino-hq-web.service
  sudo rm -rf "$secrets"
  sudo systemctl start --no-block severino-hq-web.service
  sleep 6
  [ "$(systemctl show --property ActiveState --value severino-hq-web.service)" = activating ] \
    || fail "$1: the unit did not wait for its environment."
  if sudo docker inspect severino-hq >/dev/null 2>&1; then
    fail "$1: a container started without its environment."
  fi
  if sudo test -e "$env_file"; then
    fail "$1: something was made at the environment's path before the render."
  fi
  render
  await active 180 || fail "$1: HQ did not come up once its environment was rendered."
  curl --fail --silent --max-time 5 http://127.0.0.1:8000/health/ready/ >/dev/null \
    || fail "$1: the unit is active but HQ does not answer."
  echo "$1: HQ waited for its environment and came up healthy."
}

# The image's own start period rather than a host's: a release that cannot
# serve fails its start after this, and a healthy one is ready well inside it.
sudo install -d -m 0755 "$dropin"
printf '[Service]\nEnvironment=SEVERINO_HQ_HEALTH_START_PERIOD=20s\n' | sudo tee "$dropin/drill.conf" >/dev/null
sudo systemctl daemon-reload

boot "Boot"

sudo docker kill severino-hq >/dev/null
await activating 30 || await active 1 || fail "Crash: the unit did not notice the container died."
await active 180 || fail "Crash: HQ did not come back."
echo "Crash: the unit brought HQ back."

boot "Reboot"

# A release whose health check fails: the restart onto it fails, then the
# previous release is recorded and comes back.
printf 'FROM %s\nHEALTHCHECK --interval=2s --timeout=2s --retries=1 CMD ["false"]\n' "$pinned" |
  sudo docker build --quiet --tag severino-hq:broken - >/dev/null
broken=$(local_registry_pin severino-hq:broken severino-hq:broken)
printf '%s\n' "$broken" | sudo tee /var/lib/severino-hq/release >/dev/null
if sudo systemctl restart severino-hq-web.service; then
  fail "Rollback: a release that cannot serve started."
fi
printf '%s\n' "$pinned" | sudo tee /var/lib/severino-hq/release >/dev/null
sudo systemctl restart severino-hq-web.service || fail "Rollback: the previous release did not come back."
curl --fail --silent --max-time 5 http://127.0.0.1:8000/health/ready/ >/dev/null \
  || fail "Rollback: the unit is active but HQ does not answer."
echo "Rollback: a release that cannot serve failed its start, and the previous one came back."

# A release that changes the schema, then cannot serve: its boot keeps the
# database before migrating, and a rollback puts that back (as hq-host's
# restoreSchema does) so the previous release runs on the schema it knows.
data=$(sudo docker volume inspect --format '{{.Mountpoint}}' severino-hq_severino_data)
# One number read from the database on the data volume.
query() {
  sudo docker run --rm --mount type=volume,source=severino-hq_severino_data,target=/data \
    --entrypoint python "$pinned" -c 'import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect("/data/severino.sqlite3")) as db:
    print(db.execute(sys.argv[1]).fetchone()[0])' "$1"
}
migrated() { [ "$(query "SELECT count(*) FROM sqlite_master WHERE name = 'drill_schema_change'")" = 1 ]; }
applied() { query "SELECT count(*) FROM django_migrations"; }
context=$(mktemp -d)
latest=$(sudo docker run --rm --entrypoint sh "$pinned" -c 'ls hq/platform/core/migrations | grep -E "^[0-9]{4}_.*\.py$" | sort | tail -n 1')
cat >"$context/9999_drill_schema_change.py" <<EOF
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("core", "${latest%.py}")]
    operations = [migrations.RunSQL("CREATE TABLE drill_schema_change (id integer)")]
EOF
cat >"$context/Dockerfile" <<EOF
FROM $pinned
COPY 9999_drill_schema_change.py hq/platform/core/migrations/
HEALTHCHECK --interval=2s --timeout=2s --retries=1 CMD ["false"]
EOF
sudo docker build --quiet --tag severino-hq:migrating "$context" >/dev/null
rm -rf "$context"
migrating=$(local_registry_pin severino-hq:migrating severino-hq:migrating)
sudo systemctl stop severino-hq-web.service
before=$(applied)
# As Release does: a copy an earlier boot kept (the first boot kept the empty
# database) is not this release's, and restoring it would restore nothing.
sudo rm -f "$data/severino.sqlite3.before-migrate"
printf '%s\n' "$migrating" | sudo tee /var/lib/severino-hq/release >/dev/null
if sudo systemctl restart severino-hq-web.service; then
  fail "Schema rollback: a release that cannot serve started."
fi
sudo systemctl stop severino-hq-web.service
sudo test -f "$data/severino.sqlite3.before-migrate" \
  || fail "Schema rollback: the release migrated without keeping the database first."
migrated || fail "Schema rollback: the release did not migrate, so the drill proves nothing."
sudo mv "$data/severino.sqlite3.before-migrate" "$data/severino.sqlite3"
sudo rm -f "$data/severino.sqlite3-wal" "$data/severino.sqlite3-shm"
if migrated || [ "$(applied)" != "$before" ]; then
  fail "Schema rollback: the database kept before migrating is not the one the release found."
fi
printf '%s\n' "$pinned" | sudo tee /var/lib/severino-hq/release >/dev/null
sudo systemctl restart severino-hq-web.service || fail "Schema rollback: the previous release did not come back."
curl --fail --silent --max-time 5 http://127.0.0.1:8000/health/ready/ >/dev/null \
  || fail "Schema rollback: the unit is active but HQ does not answer."
echo "Schema rollback: a release that migrated and could not serve was undone, schema and all."
