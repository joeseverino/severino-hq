#!/bin/sh
# Prove dev:look gives each run a database of its own, copied from the kept
# one, and keeps that as the migrations leave it, whatever a run did to its
# own: looks started together share none, and each starts on the same.
set -eu

repo="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
task=mise-tasks/dev/look
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT

fixture="${work}/checkout"
mkdir -p "${fixture}/$(dirname "${task}")" "${work}/bin"
cp "${repo}/${task}" "${fixture}/${task}"
# shellcheck source=tests/shell/task-libraries.sh
. "${repo}/tests/shell/task-libraries.sh"
copy_libraries "${repo}" "${fixture}" "${task}"

# uv stands for the migrations, each run of them a line in the database, and
# for the look: it says which database it was handed and what that held, then
# writes there and is killed or ends with TEST_UV's status.
cat >"${work}/bin/uv" <<'STUB'
#!/bin/sh
case "$*" in
    *" manage.py migrate "*) echo migrated >>"${SEVERINO_DATABASE_PATH}" ;;
    *" manage.py test "*)
        { echo "${SEVERINO_TEST_DATABASE_PATH}"; cat "${SEVERINO_TEST_DATABASE_PATH}"; } >"${TEST_SEEN}"
        echo looked >"${SEVERINO_TEST_DATABASE_PATH}"
        [ "${TEST_UV}" != killed ] || kill -KILL "$$"
        exit "${TEST_UV}"
        ;;
esac
STUB
chmod +x "${work}/bin/uv"

look() { # look <uv behavior>; the task's exit status is its own
    (cd "${fixture}" && env PATH="${work}/bin:${PATH}" TEST_UV="$1" TEST_SEEN="${work}/seen" \
        MISE_CONFIG_ROOT="${fixture}" MISE_TASK_LOCKS=heavy HQ_MEASURED=1 HQ_GATE_SAID=1 \
        usage_pages=example usage_engine=webkit "./${task}") >/dev/null 2>&1 || true
}

fail() { echo "$*" >&2; exit 1; }
handed() { sed -n 1p "${work}/seen"; }

kept="${fixture}/var/dev-look/test.sqlite3"
before=""
for ended in 0 1 killed 0; do
    look "${ended}"
    [ "$(sed 1d "${work}/seen")" = migrated ] || fail "a run started on a database that held $(sed 1d "${work}/seen")"
    [ "$(handed)" != "${kept}" ] || fail "a run was handed the kept database itself, which a run beside it would share"
    [ "$(handed)" != "${before}" ] || fail "two runs were handed one database"
    [ ! -e "$(handed)" ] || fail "the run's own database was left behind: $(handed)"
    [ "$(cat "${kept}")" = migrated ] || fail "a run that ended ${ended} left the kept database holding $(cat "${kept}")"
    before="$(handed)"
done

echo "dev:look: each run has its own database, and the kept one stays as the migrations leave it"
