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
# the file is there. The setup started HQ already, so this boot is a reboot. A
# crash must bring it back. A restart must refuse no request, and a reload must
# hand HQ to another container. A release that only adds to the schema must
# take over with no request refused, or leave the one before serving, and one
# that changes it and cannot serve must be undone, schema and all. The unit
# runs as the playbook installed it, with the drop-ins every HQ service shares,
# so the drill proves HQ serves inside its sandbox and comes back however often
# it is started. A controller pass must read the host's units inside its own.
set -euo pipefail

root=$(cd "$(dirname "$0")/../.." && pwd)
# shellcheck source=tools/lib/local-registry.sh
. "$root/tools/lib/local-registry.sh"

secrets=/run/severino-hq-secrets/web
env_file="$secrets/severino_hq_env"
dropin=/etc/systemd/system/severino-hq-web.service.d
pinned=$(cat /var/lib/severino-hq/release)

# A step starts here: one that fails shows what the unit said since.
begins() { since=$(date '+%Y-%m-%d %H:%M:%S'); }

fail() {
  echo "::error title=Host boot drill::$1"
  sudo docker ps --all --format 'table {{.Names}}\t{{.CreatedAt}}\t{{.Status}}\t{{.Image}}' || true
  sudo systemctl status --no-pager --lines 0 severino-hq-web.service || true
  sudo journalctl --no-pager --unit severino-hq-web.service --since "$since" || true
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

# One number read from the database on the data volume.
query() {
  sudo docker run --rm --mount type=volume,source=severino-hq_severino_data,target=/data \
    --entrypoint python "$pinned" -c 'import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect("/data/severino.sqlite3")) as db:
    print(db.execute(sys.argv[1]).fetchone()[0])' "$1"
}

# Ask HQ a few times a second, on a connection of the request's own and in a
# POST on one kept open as a proxy keeps it, each wait bounded past any restart,
# and keep how each that was not answered ended, until `answered`.
asks() {
  begins
  misses=$(mktemp)
  going=$(mktemp)
  served=$(mktemp)
  python3 - "$going" 2>"$misses" >"$served" <<'EOF' &
import http.client
import os
import sys
import time


def connection():
    return http.client.HTTPConnection("127.0.0.1", 8000, timeout=120)


kept = connection()
while os.path.exists(sys.argv[1]):
    for method, asked in (("GET", connection()), ("POST", kept)):
        began = time.monotonic()
        try:
            asked.request(method, "/health/ready/")
            answer = asked.getresponse()
            answer.read()
            # HQ refuses a POST with no token, which is an answer.
            if answer.status != 200 and (method == "GET" or answer.status >= 500):
                raise OSError(f"answered {answer.status}")
            print(f"{time.monotonic() - began:.3f}", flush=True)
        except (OSError, http.client.HTTPException) as error:
            print(time.strftime("%X"), method, repr(error), file=sys.stderr, flush=True)
            asked.close()
        if method == "GET":
            asked.close()
    time.sleep(0.2)
EOF
  asking=$!
}

# End the requests, and fail what $1 names if any was refused or failed.
answered() {
  sleep 1
  rm "$going"
  wait "$asking"
  [ -s "$served" ] || fail "$1: no request was answered, so the drill proves nothing."
  if [ -s "$misses" ]; then
    cat "$misses"
    fail "$1: a request was refused or failed."
  fi
  echo "$1: each of $(wc -l <"$served") requests was answered, the slowest in $(sort -n "$served" | tail -n 1)s."
}

render() { sudo sh "$root/deploy/ansible/molecule/shared/render"; }

# A boot: /run is empty, and the unit starts before the render.
boot() {
  begins
  # The drill is the one renderer here, whenever the timer next comes round.
  sudo systemctl stop severino-hq-secrets.timer severino-hq-secrets.service
  # Gone first, so a request the held port queues starts nothing on it.
  sudo rm -rf "$secrets"
  sudo systemctl stop severino-hq-web.service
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
printf '[Service]\nEnvironment=SEVERINO_HQ_HEALTH_START_PERIOD=10s\n' | sudo tee "$dropin/drill.conf" >/dev/null
sudo systemctl daemon-reload

boot "Boot"

# A pass in the sandbox its unit ships asks systemd for each unit on the system
# bus, and what it read reaches HQ on its bridge. What else of the pass this
# host has nothing for (a tailnet, a provider) may fail it, so a reading taken
# since is what is judged. HQ is asked for that reading, which it is else due
# only by its clock, and what starts a pass is held, so the first start here
# waits out one under way and the second is a pass that knows of the ask.
passes() {
  local from starters=(severino-hq-controller.timer severino-hq-ring@controller.path)
  sudo systemctl stop "${starters[@]}"
  sudo systemctl start severino-hq-controller.service || true
  from=$(date -u '+%Y-%m-%d %H:%M:%S')
  sudo docker exec --interactive severino-hq python manage.py hq_call >/dev/null <<'EOF' || fail "$1: HQ was not asked for a reading."
{"tool": "execute_capability", "arguments": {"name": "infrastructure.controller.refresh", "payload": {"kinds": ["host.unit"]}}}
EOF
  sudo systemctl start severino-hq-controller.service || true
  if [ "$(query "SELECT count(*) FROM control_plane_providerinventory AS held, json_each(held.records) AS unit
    WHERE held.kind = 'host.unit' AND held.reachable AND held.read_at >= '$from'
    AND json_extract(unit.value, '\$.unit') = 'severino-hq-web.service'
    AND json_extract(unit.value, '\$.active') = 'active'")" != 1 ]; then
    sudo journalctl --no-pager --lines 60 --unit severino-hq-controller.service || true
    fail "$1: HQ holds no reading of the running web unit."
  fi
  sudo systemctl start "${starters[@]}"
  echo "$1: the controller's unit read the host's units from systemd."
}
passes "Pass"

begins
sudo docker kill severino-hq >/dev/null
await activating 30 || await active 1 || fail "Crash: the unit did not notice the container died."
await active 180 || fail "Crash: HQ did not come back."
echo "Crash: the unit brought HQ back."

# systemd holds the port, so what comes while HQ restarts waits for it.
asks
sudo systemctl restart severino-hq-web.service || fail "Restart: HQ did not come back."
answered "Restart"

# The same process hands HQ over to another container, and nothing waits on it.
serving() { sudo docker inspect --format '{{.Id}}' severino-hq; }
supervisor() { systemctl show --property MainPID --value severino-hq-web.service; }
first=$(serving)
supervised=$(supervisor)
asks
sudo systemctl reload severino-hq-web.service || fail "Reload: HQ was not handed over."
answered "Reload"
[ "$(serving)" != "$first" ] || fail "Reload: the same container serves."
[ "$(supervisor)" = "$supervised" ] || fail "Reload: the unit's process was replaced."
[ "$(sudo docker ps --all --quiet --filter 'name=^/?severino-hq(-next|-retiring)?$' | wc -l)" = 1 ] \
  || fail "Reload: more than HQ's one container is left."

# Releases of the drill's, each the running one with one more migration and the
# runner this host's tree pins. Each is switched to by the code a deploy runs,
# its rollback included (hq-host replace), told what a rehearsal would say.
# drilled NAME OPERATION [LINE]: the digest of a release whose migration
# OPERATION makes the table core_NAME, with one more LINE of its Dockerfile.
drilled() {
  local context latest
  context=$(mktemp -d)
  latest=$(sudo docker run --rm --entrypoint sh "$pinned" -c 'ls hq/platform/core/migrations | grep -E "^[0-9]{4}_.*\.py$" | sort | tail -n 1')
  cat >"$context/9999_$1.py" <<EOF
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "${latest%.py}")]
    operations = [$2]
EOF
  cp /usr/local/lib/severino-hq/deploy/automation/image "$context/runner"
  cat >"$context/Dockerfile" <<EOF
FROM $pinned
COPY 9999_$1.py hq/platform/core/migrations/
COPY runner deploy/automation/image
${3:-}
EOF
  sudo docker build --quiet --tag "severino-hq:$1" "$context" >/dev/null
  rm -rf "$context"
  local_registry_pin "severino-hq:$1" "severino-hq:$1"
}
adds() { echo "migrations.CreateModel(\"$1\", [(\"id\", models.BigAutoField(primary_key=True))])"; }
broken='HEALTHCHECK --interval=2s --timeout=2s --retries=1 CMD ["false"]'

host=/usr/local/lib/severino-hq/deploy/bin/hq-host
migrated() { [ "$(query "SELECT count(*) FROM sqlite_master WHERE name = 'core_$1'")" = 1 ]; }
applied() { query "SELECT count(*) FROM django_migrations"; }
runs() { [ "$(sudo docker inspect --format '{{.Config.Image}}' severino-hq)" = "$1" ] && [ "$(cat /var/lib/severino-hq/release)" = "$1" ]; }
# said ANSWER: a release phase since $since judged its migrations so.
said() { grep -q "^overlap=$1" <<<"$(sudo journalctl --no-pager --output cat --unit severino-hq-web.service --since "$since")"; }

# A release that only adds to the schema and cannot serve: the web before it
# serves throughout, and after.
image=$(drilled refused "$(adds refused)" "$broken")
supervised=$(supervisor)
asks
if sudo "$host" replace --overlap yes "$image"; then
  fail "Refused release: a release that cannot serve was kept."
fi
answered "Refused release"
migrated refused || fail "Refused release: it did not migrate, so the drill proves nothing."
said yes || fail "Refused release: its release phase does not say it may overlap."
runs "$pinned" || fail "Refused release: the previous release does not serve."
[ "$(supervisor)" = "$supervised" ] || fail "Refused release: HQ was restarted."

# A reload that is refused, which no deploy rolls back, leaves the web before it
# all of HQ, the sockets the controller reaches it by among them.
echo "$image" | sudo tee /var/lib/severino-hq/release /var/lib/severino-hq/overlaps >/dev/null
asks
if sudo systemctl reload severino-hq-web.service; then
  fail "Refused reload: HQ was handed to a web that cannot serve."
fi
answered "Refused reload"
sudo rm /var/lib/severino-hq/overlaps
echo "$pinned" | sudo tee /var/lib/severino-hq/release >/dev/null
runs "$pinned" || fail "Refused reload: the previous release does not serve."
passes "Refused reload"

# One that only adds and serves is handed HQ, and the next starts from it.
image=$(drilled handed "$(adds handed)")
asks
sudo "$host" replace --overlap yes "$image" || fail "Handover: the release was not kept."
answered "Handover"
runs "$image" || fail "Handover: the release does not serve."
migrated handed || fail "Handover: the release did not migrate, so the drill proves nothing."
[ "$(supervisor)" = "$supervised" ] || fail "Handover: HQ was restarted."
pinned=$image

# One that rewrites data and cannot serve: HQ stops first, what is asked
# meanwhile waits, and the release before comes back on the schema it knows.
image=$(drilled undone 'migrations.RunSQL("CREATE TABLE core_undone (id integer)")' "$broken")
before=$(applied)
asks
if sudo "$host" replace --overlap no:data-rewritten "$image"; then
  fail "Schema rollback: a release that cannot serve was kept."
fi
answered "Schema rollback"
said no:data-rewritten || fail "Schema rollback: it did not migrate, or does not say it may not overlap."
runs "$pinned" || fail "Schema rollback: the previous release does not serve."
if migrated undone || [ "$(applied)" != "$before" ]; then
  fail "Schema rollback: the database is not the one the release found."
fi
