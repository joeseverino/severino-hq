# shellcheck shell=sh
# The test database a look starts on, as the migrations leave it, taken in one
# line before the look:
#   . ./tools/lib/look-database.sh
#   ... manage.py test ... ${keep}
# It is kept between runs (Django's --keepdb reads it as it stands), so a run
# migrates only what is new. Each run looks on a copy of its own, which it
# never hands back, so the kept one holds no row a look wrote or emptied and
# starts a look as a fresh one does. `kept_set` names a set of its own (a
# composed look's holds the extensions' tables).
kept="${MISE_CONFIG_ROOT}/var/dev-look${kept_set:-}"
mkdir -p "${kept}"
# What a run that was killed left behind.
find "${kept}" -maxdepth 1 -name 'run.*' -mmin +120 -exec rm -rf {} +
own="$(mktemp -d "${kept}/run.XXXXXX")"
trap 'rm -rf "${own}"' EXIT
# Each migration as it is now, and as the kept database ran it. Django records
# a migration by its name alone, so one edited or renumbered since then starts
# the database afresh.
git ls-files -z -c -o --exclude-standard -- '*/migrations/*.py' | xargs -0 cksum 2>/dev/null | LC_ALL=C sort >"${own}/migrated"
if [ -f "${kept}/test.sqlite3" ] && [ -f "${kept}/migrated" ] && [ -z "$(LC_ALL=C comm -23 "${kept}/migrated" "${own}/migrated")" ]; then
    cp "${kept}/test.sqlite3" "${own}/test.sqlite3"
fi
# Kept by a rename, so looks started together never share a database.
if [ ! -f "${own}/test.sqlite3" ] || ! cmp -s "${kept}/migrated" "${own}/migrated"; then
    SEVERINO_DATABASE_PATH="${own}/test.sqlite3" uv run --group browser python manage.py migrate -v 0 --skip-checks
    cp "${own}/test.sqlite3" "${own}/kept.sqlite3"
    mv -f "${own}/kept.sqlite3" "${kept}/test.sqlite3"
    mv -f "${own}/migrated" "${kept}/migrated"
fi
SEVERINO_TEST_DATABASE_PATH="${own}/test.sqlite3"
export SEVERINO_TEST_DATABASE_PATH
# shellcheck disable=SC2034 # read by the task that sources this
keep=--keepdb
