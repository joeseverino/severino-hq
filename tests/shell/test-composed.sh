#!/bin/sh
# Prove test:composed removes its copy of the checkout however the suite ends,
# fails when the suite fails, touches no other run's copy, and runs it in
# what the image admits alone.
set -eu

repo="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
task=mise-tasks/test/composed
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT

# A checkout with what the task reads: the image admits manage.py, not notes/,
# and admits built/ only for a stage that is not /app's.
fixture="${work}/checkout"
mkdir -p "${fixture}/$(dirname "${task}")" "${fixture}/tools/gate" "${fixture}/notes" "${fixture}/built" "${fixture}/deploy" "${work}/bin" "${work}/tmp"
cp "${repo}/${task}" "${fixture}/${task}"
cp -R "${repo}/tools/lib" "${repo}/tools/__init__.py" "${fixture}/tools/"
cp "${repo}/tools/gate/__init__.py" "${repo}/tools/gate/landing.py" "${repo}/tools/gate/tree.py" "${repo}/tools/gate/verdict.py" "${fixture}/tools/gate/"
# The picker the extension set passes through, and the plugin API the host speaks.
mkdir -p "${fixture}/tools/dev" "${fixture}/tools/pipeline" "${fixture}/hq/platform/application"
cp "${repo}/tools/dev/__init__.py" "${repo}/tools/dev/extension_set.py" "${fixture}/tools/dev/"
cp "${repo}/tools/pipeline/__init__.py" "${repo}/tools/pipeline/plugin_identity.py" "${fixture}/tools/pipeline/"
echo 'PLUGIN_API_VERSION = 1' >"${fixture}/hq/platform/application/plugins.py"
printf '*\n!built/\n!deploy/\n!manage.py\n' >"${fixture}/Dockerfile.dockerignore"
printf 'FROM scratch\nCOPY --exclude=built . /app\n' >"${fixture}/Dockerfile"
: >"${fixture}/manage.py"
: >"${fixture}/built/main.go"
# A name git quotes in a list of lines, as systemd's escaping writes a unit's.
: >"${fixture}/deploy/run\x2dname.mount"
: >"${fixture}/notes/private.md"
git -C "${fixture}" init -q
git -C "${fixture}" remote add origin https://example.com/hq.git
git -C "${fixture}" add -A
git -C "${fixture}" -c user.name=test -c user.email=test@example.com -c commit.gpgsign=false commit -q --no-verify -m fixture

# uv runs the gate's verdict as it is, from where it was asked to run; the
# suite it runs records where it ran, then ends as TEST_UV says: an exit
# status, or a signal to the task while the suite is still running.
cat >"${work}/uv-run" <<'STUB'
[ "$1" = run ] && shift
while :; do
    case "$1" in
        --directory) cd "$2"; shift 2 ;;
        --*) shift ;;
        *) break ;;
    esac
done
case "$*" in
    "python -m tools.gate.verdict "*) shift 3; exec python3 -m tools.gate.verdict "$@" ;;
    "python -c "*) shift; exec python3 "$@" ;;
esac
STUB
{ echo '#!/bin/sh'; cat "${work}/uv-run"; } >"${work}/bin/uv"
cat >>"${work}/bin/uv" <<'STUB'
pwd >"${TEST_SEEN}"
case "${TEST_UV}" in
    term) kill -TERM "${PPID}" ;;
    *) exit "${TEST_UV}" ;;
esac
STUB
chmod +x "${work}/bin/uv"

# Another run's copy, which this one must leave alone.
other="${work}/tmp/hq-run-other"
mkdir "${other}"

run() { # run <uv behavior> [NAME=value...]; prints the task's exit status
    behavior="$1"
    shift
    status=0
    # Run as mise runs a file task: in its config root, named by
    # MISE_CONFIG_ROOT. No extension set unless a case names one.
    (cd "${fixture}" && env PATH="${work}/bin:${PATH}" TMPDIR="${work}/tmp" \
        TEST_UV="${behavior}" TEST_SEEN="${work}/seen" MISE_CONFIG_ROOT="${fixture}" \
        HQ_LOCAL_PLUGINS= HQ_LOCAL_PYTHONPATH= HQ_EXTENSIONS_SAID= "$@" "./${task}") >/dev/null 2>&1 || status=$?
    echo "${status}"
}

fail() { echo "$*" >&2; exit 1; }

for case in 0:0 3:1 term:143; do
    behavior="${case%%:*}"
    want="${case#*:}"
    rm -f "${work}/seen"
    got="$(run "${behavior}")"
    [ "${got}" = "${want}" ] || fail "uv ${behavior}: the task exited ${got}, not ${want}"
    seen="$(cat "${work}/seen")"
    case "${seen}" in "${work}/tmp/hq-run-"*) ;; *) fail "the suite ran in ${seen}, not a copy" ;; esac
    [ ! -e "${seen}" ] || fail "uv ${behavior}: the copy ${seen} was left behind"
    [ -d "${other}" ] || fail "uv ${behavior}: another run's copy was removed"
done

# The copy holds what the image admits and only that.
rm -f "${work}/seen"
{ echo '#!/bin/sh'; cat "${work}/uv-run"; } >"${work}/bin/uv"
cat >>"${work}/bin/uv" <<'STUB'
[ -f manage.py ] && [ -f 'deploy/run\x2dname.mount' ] && [ ! -e notes ] && [ ! -e built ] && [ ! -e .git ]
STUB
[ "$(run 0)" = 0 ] || fail "the copy does not hold exactly what the image admits"

echo "test:composed tests passed"
