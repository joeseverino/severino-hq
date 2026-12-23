#!/bin/sh
# tools/gate/check.py, what `mise run check` runs, against a fixture repository, a fake GitHub and a fake
# deploy host reached through a fake ssh: with --release, exit 0 only when every
# gate ran and passed. What the host half checks is hq-host check's, held by
# controller/host/check_test.go; here, that it is built from HEAD for the
# host's platform, and its exit read.

set -eu
# Hermetic: none of what the gates are asked for comes from the caller.
unset SEVERINO_HQ_DEPLOY_HOST \
    TEST_FAIL_CI TEST_HOST_EXIT TEST_UNAME TEST_HOST_REFUSES TEST_PROGRAM_PAD

repo_dir="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT HUP INT TERM
failures=0
fail() { echo "FAIL $1" >&2; failures=$((failures + 1)); }

# The fixture repository: the real task and its verdict helper, CI's
# workflow, and hq-host's source.
repo="${work}/repo"
mkdir -p "${repo}/tools/gate" "${repo}/tools/pipeline" "${repo}/controller/cmd/hq-host" "${repo}/.github/workflows"
cd "${repo_dir}"
cp .gitignore "${repo}/"
cp .github/workflows/ci.yml "${repo}/.github/workflows/"
cp go.mod go.sum "${repo}/"
cp controller/cmd/hq-host/main.go "${repo}/controller/cmd/hq-host/"
cp tools/__init__.py tools/task.py "${repo}/tools/"
cp tools/gate/__init__.py tools/gate/check.py tools/gate/host.py tools/gate/tree.py tools/gate/verdict.py "${repo}/tools/gate/"
cp tools/pipeline/__init__.py tools/pipeline/ci_timings.py "${repo}/tools/pipeline/"
# Hermetic: the fixture is a throwaway repository, so no signing and no hooks.
git_() {
    git -C "${repo}" -c user.name=test -c user.email=test@example.com \
        -c commit.gpgsign=false -c core.hooksPath=/dev/null "$@"
}
git_ init -q
git_ add -A
git_ commit -q -m main
git_ update-ref refs/remotes/origin/main HEAD
printf '// the release\n' >>"${repo}/controller/cmd/hq-host/main.go"
git_ add -A
git_ commit -q -m release

bin="${work}/bin"
mkdir -p "${bin}"
# The deploy host: it names its platform, then unpacks what it is handed,
# lists it, and exits as TEST_HOST_EXIT says hq-host check did.
cat >"${bin}/ssh" <<'EOF'
#!/bin/sh
echo "ssh $*" >>"${TEST_LOG}"
case "$*" in
    *" uname -s -m") echo "${TEST_UNAME-Linux x86_64}"; exit 0 ;;
esac
if [ -n "${TEST_HOST_REFUSES-}" ]; then
    echo "mktemp: ${TEST_HOST_REFUSES}" >&2
    exit 1
fi
dir="$(mktemp -d)"
tar -x -C "${dir}" || exit 70
(cd "${dir}" && find . -type f | LC_ALL=C sort) >"${TEST_PAYLOAD}"
cp "${dir}/hq-host" "${TEST_PAYLOAD}.program"
rm -rf "${dir}"
echo "ok      the fake host"
exit "${TEST_HOST_EXIT:-0}"
EOF
# go build writes, as the program, the hq-host source it was given, in a module alone.
cat >"${bin}/go" <<'EOF'
#!/bin/sh
echo "go $* GOOS=${GOOS-} GOARCH=${GOARCH-} CGO_ENABLED=${CGO_ENABLED-}" >>"${TEST_LOG}"
[ -f go.mod ] || { echo "go: go.mod file not found in current directory or any parent directory" >&2; exit 1; }
while [ "$#" -gt 0 ] && [ "$1" != -o ]; do shift; done
cp "$3/main.go" "$2"
# Padded past any pipe buffer, so a host that stops reading breaks the pipe.
if [ -n "${TEST_PROGRAM_PAD-}" ]; then dd if=/dev/zero bs=1024 count=4096 2>/dev/null >>"$2"; fi
EOF
cat >"${bin}/mise" <<'EOF'
#!/bin/sh
echo "mise $*" >>"${TEST_LOG}"
case "$*" in
    # The host's half is the real task's program, reaching the fake ssh.
    "run check:host") exec python3 -m tools.gate.host ;;
    *) exit "${TEST_FAIL_CI:-0}" ;;
esac
EOF
chmod 0755 "${bin}/ssh" "${bin}/go" "${bin}/mise"
TEST_LOG="${work}/log"
TEST_PAYLOAD="${work}/payload"
export TEST_LOG TEST_PAYLOAD

run_check() {
    : >"${TEST_LOG}"
    rm -f "${TEST_PAYLOAD}"
    status=0
    # From the fixture, so `-m` imports its copy of the gate.
    (cd "${repo}" && PATH="${bin}:${PATH}" SEVERINO_HQ_DEPLOY_HOST="${SEVERINO_HQ_DEPLOY_HOST-deploy.example.test}" \
        env "$@" python3 -m tools.gate.check) >"${work}/out" 2>&1 || status=$?
    return "${status}"
}
expect() { # expect <status> <why> [the task's usage_* flags]: a release run
    want="$1"
    why="$2"
    shift 2
    status=0
    run_check usage_release=true "$@" || status=$?
    [ "${status}" -eq "${want}" ] || fail "${why}: exit ${status}, expected ${want}
$(cat "${work}/out")"
}
says() { grep -qF -- "$1" "${work}/out" || fail "output lacks '$1'"; }
logged() { grep -qF -- "$1" "${TEST_LOG}" || fail "$2"; }

# 0. A plain run is every gate CI runs, one at a time, and nothing past them:
#    no committed tree asked for, no composed suite, no host.
GATES="mise run -c -j 1 lint ::: test ::: browser ::: build ::: scan"
printf '// not committed\n' >>"${repo}/controller/cmd/hq-host/main.go"
status=0
run_check || status=$?
[ "${status}" -eq 0 ] || fail "a plain run whose gates pass: exit ${status}
$(cat "${work}/out")"
grep -qx "${GATES}" "${TEST_LOG}" || fail "a plain run did not run the pipeline's gates"
if grep -q "composed\|^ssh" "${TEST_LOG}"; then fail "a plain run went past the gates"; fi
[ -f "${repo}/var/gate/check.txt" ] || fail "a plain run kept no verdict"
export TEST_FAIL_CI=1
status=0
run_check || status=$?
[ "${status}" -eq 1 ] || fail "a plain run whose gate fails: exit ${status}"
grep -qF "[check] FAILED in" "${work}/out" || fail "a plain run's failure is not its own verdict"
unset TEST_FAIL_CI
git_ checkout -q -- controller/cmd/hq-host/main.go

# 1. A current host and passing gates: ready, every gate required, the host
#    checked by the release's own hq-host.
expect 0 "a ready release"
says "READY"
grep -qx "${GATES}" "${TEST_LOG}" || fail "the pipeline's gates did not run"
if grep -q "composed" "${TEST_LOG}"; then fail "a release run ran the composed suite, which its pull request's Composition runs"; fi
[ -f "${repo}/var/gate/check-release.txt" ] || fail "a release run's verdict is not kept apart from a plain run's"
logged "mise run check:host" "the host was not reached through check:host"
logged "ssh -o BatchMode=yes deploy.example.test uname -s -m" "the host was not asked its platform"
logged "GOOS=linux GOARCH=amd64 CGO_ENABLED=0" "the check was not built for the host's platform"
logged '/hq-host" check;' "the host did not run hq-host check"
grep -qx "./hq-host" "${TEST_PAYLOAD}" || fail "the host was not handed hq-host"
git_ show HEAD:controller/cmd/hq-host/main.go | cmp -s - "${TEST_PAYLOAD}.program" ||
    fail "hq-host was not built from HEAD"

# Built from HEAD, never from the working tree.
printf '// not committed\n' >>"${repo}/controller/cmd/hq-host/main.go"
expect 1 "an uncommitted change"
says "FAILED   committed tree"
git_ show HEAD:controller/cmd/hq-host/main.go | cmp -s - "${TEST_PAYLOAD}.program" ||
    fail "hq-host was built from the working tree"
git_ checkout -q -- controller/cmd/hq-host/main.go

# 2. Skipping the host is loud and never a pass.
expect 2 "a skipped host" usage_skip_host=true
says "SKIPPED  deploy host (--skip-host)"
says "HOST NOT VERIFIED"
if grep -q '^ssh' "${TEST_LOG}"; then fail "--skip-host still reached the host"; fi
# Assigned and reset around each call: an assignment prefixed to a shell
# function persists after it returns.
SEVERINO_HQ_DEPLOY_HOST=""
expect 1 "an unset deploy host"
says "SEVERINO_HQ_DEPLOY_HOST is not set"
unset SEVERINO_HQ_DEPLOY_HOST

# 3. The host's verdict is the check's exit; a platform it cannot build for
#    fails rather than guessing.
export TEST_HOST_EXIT=1
expect 1 "a host fault"
says "FAILED   deploy host deploy.example.test"
export TEST_HOST_EXIT=3
expect 2 "a release the host cannot verify"
says "UNKNOWN  deploy host deploy.example.test, read-only: the release it runs is unverified"
says "HOST NOT VERIFIED"
unset TEST_HOST_EXIT
export TEST_HOST_REFUSES="example.test: no space left" TEST_PROGRAM_PAD=1
expect 1 "a host that stops reading the check"
says "FAILED   deploy host deploy.example.test"
says "no space left"
if grep -q "Traceback" "${work}/out"; then fail "a host that stops reading crashed the check"; fi
unset TEST_HOST_REFUSES TEST_PROGRAM_PAD
export TEST_UNAME="Linux aarch64"
expect 0 "an arm64 host"
logged "GOOS=linux GOARCH=arm64" "the check was not built for arm64"
export TEST_UNAME="Darwin arm64"
expect 1 "a host that is not Linux"
says "runs Darwin arm64"
unset TEST_UNAME

# 4. A failing local gate is not ready, and the verdict names it.
export TEST_FAIL_CI=1
expect 1 "a failing gate"
says "[check-release] FAILED in"
says "every gate CI runs"
unset TEST_FAIL_CI

# 5. --remote reads what GitHub ran on HEAD instead of running the gates here.
#    The fake gh answers from JSON pages, <API path with / as _>.<page>.json in
#    TEST_GH; every page, as one JSON array, only with --paginate --slurp. Watching a run
#    replaces the pages with those in TEST_GH/finished.
cat >"${bin}/gh" <<'EOF'
#!/bin/sh
echo "gh $*" >>"${TEST_LOG}"
case "$1" in
    repo) echo example/host ;;
    run) if [ -d "${TEST_GH}/finished" ]; then cp "${TEST_GH}/finished/"* "${TEST_GH}/"; fi ;;
    api)
        shift
        pages=1
        if [ "$1" = --paginate ] && [ "$2" = --slurp ]; then pages=99; shift 2; fi
        [ "$#" -eq 1 ] || exit 64
        key="$(printf '%s' "${1%%\?*}" | tr / _)"
        [ "${pages}" -eq 1 ] || printf '['
        page=1
        while [ "${page}" -le "${pages}" ] && [ -f "${TEST_GH}/${key}.${page}.json" ]; do
            [ "${page}" -eq 1 ] || printf ','
            cat "${TEST_GH}/${key}.${page}.json"
            page=$((page + 1))
        done
        [ "${pages}" -eq 1 ] || printf ']' ;;
    *) exit 64 ;;
esac
EOF
chmod 0755 "${bin}/gh"
git_ update-ref refs/remotes/origin/feature HEAD
sha="$(git_ rev-parse HEAD)"
TEST_GH="${work}/gh"
export TEST_GH CHECK_REMOTE_POLL=0 CHECK_REMOTE_TIMEOUT=0

list() { printf '%s,' "$@" | sed 's/,$//'; } # JSON values, comma-joined
page() { # page <API path> <page> <key> <JSON values>
    printf '{"%s":[%s]}\n' "$3" "$4" >"${TEST_GH}/$(printf '%s' "repos/example/host/$1" | tr / _).$2.json"
}
run() { # run <id> <workflow file> <event> <status> <conclusion|null> <created> [branch]
    printf '{"id":%s,"check_suite_id":%s,"path":".github/workflows/%s","event":"%s","status":"%s","conclusion":%s,"created_at":"%s","head_branch":"%s"}' \
        "$1" "$1" "$2" "$3" "$4" "$5" "$6" "${7:-main}"
}
runs() { page actions/runs 1 workflow_runs "$(list "$@")"; }
check() { # check <status> <conclusion|null> <name> [the run it is of]
    printf '{"name":"%s","status":"%s","conclusion":%s,"check_suite":{"id":%s}}' "$3" "$1" "$2" "${4:-0}"
}
checks() { # checks <page> <check...>
    n="$1"
    shift
    page "commits/${sha}/check-runs" "${n}" check_runs "$(list "$@")"
}
passed='"success"'
fresh() { rm -rf "${TEST_GH}" && mkdir -p "${TEST_GH}"; }
# A pull request whose run of CI passed whole, beside an earlier release that
# waits for approval.
pull_request() {
    fresh
    runs "$(run 11 ci.yml pull_request completed "${passed}" 2026-10-19T10:00:00Z)" \
        "$(run 12 deploy.yml workflow_dispatch waiting null 2026-10-19T10:30:00Z)"
    checks 1 "$(check completed "${passed}" Lint)" "$(check completed "${passed}" Ready)"
}
# A push to main: CI, the Compose its Release started, and the Demo build.
main_push() {
    fresh
    runs "$(run 21 ci.yml push completed "${passed}" 2026-10-19T11:00:00Z)" \
        "$(run 22 compose.yml workflow_dispatch completed "${passed}" 2026-10-19T11:20:00Z)" \
        "$(run 23 demo.yml push completed "${passed}" 2026-10-19T11:00:01Z)"
    checks 1 "$(check completed "${passed}" Build)"
}

pull_request
expect 0 "a pull request whose CI passed" usage_remote=true
says "success  .github/workflows/ci.yml (pull_request, run 11)"
if grep -q '^mise run -c -j 1 lint ' "${TEST_LOG}"; then fail "--remote still ran the local gates"; fi

remote_refuses() { # remote_refuses <why> [expected output]
    expect 1 "$1" usage_remote=true
    [ -z "${2:-}" ] || says "$2"
}

pull_request
checks 2 "$(check completed '"failure"' "Structural bar")"
remote_refuses "a failed check past the first page" "a check did not pass"

fresh
runs "$(run 31 demo.yml push completed "${passed}" 2026-10-19T10:00:00Z)"
checks 1 "$(check completed "${passed}" "Unrelated check")"
remote_refuses "an unrelated workflow and check, and no CI" "no CI run on this commit"
fresh
checks 1 "$(check completed "${passed}" "Unrelated check")"
remote_refuses "an unrelated check alone" "no CI run on this commit"

pull_request
runs "$(run 11 ci.yml pull_request completed '"failure"' 2026-10-19T10:00:00Z)"
remote_refuses "a CI run whose latest attempt failed" "a workflow run did not pass"
runs "$(run 11 ci.yml pull_request completed '"cancelled"' 2026-10-19T10:00:00Z)"
remote_refuses "a cancelled CI run"
runs "$(run 13 ci.yml pull_request completed '"failure"' 2026-10-19T12:00:00Z)" \
    "$(run 11 ci.yml pull_request completed "${passed}" 2026-10-19T10:00:00Z)"
remote_refuses "an earlier run that passed, after a newer one failed" "run 13"
runs "$(run 11 ci.yml pull_request in_progress null 2026-10-19T10:00:00Z)"
remote_refuses "a rerun still going when time runs out" "ci.yml is in_progress"

# A run still going is watched until it finishes.
pull_request
mkdir -p "${TEST_GH}/finished"
cp "${TEST_GH}/repos_example_host_actions_runs.1.json" "${TEST_GH}/finished/"
runs "$(run 11 ci.yml pull_request in_progress null 2026-10-19T10:00:00Z)"
CHECK_REMOTE_TIMEOUT=600
expect 0 "a run that finishes while watched" usage_remote=true
CHECK_REMOTE_TIMEOUT=0
grep -q '^gh run watch 11 ' "${TEST_LOG}" || fail "the running CI was not watched"

# A trial's gates answer a plain read, with no Compose to wait for. A release
# reads the pull request's run of the commit alone, whatever a trial said.
trial() { run 41 ci.yml push completed "$1" 2026-10-19T12:00:00Z trial/example; }
fresh
runs "$(trial "${passed}")"
checks 1 "$(check completed "${passed}" Lint 41)"
run_check usage_remote=true || fail "a trial that passed: $(cat "${work}/out")"
remote_refuses "a release only a trial ran" "no CI run on this commit of main or a pull request"
runs "$(trial '"failure"')"
checks 1 "$(check completed '"failure"' Lint 41)"
if run_check usage_remote=true; then fail "a trial that failed reads as passed"; fi
says "failure  Lint"
pull_request
runs "$(run 11 ci.yml pull_request completed "${passed}" 2026-10-19T10:00:00Z)" "$(trial '"failure"')"
checks 1 "$(check completed "${passed}" Ready 11)" "$(check completed '"failure"' Lint 41)"
expect 0 "a pull request that passed, beside a trial that failed" usage_remote=true
runs "$(run 11 ci.yml pull_request completed '"failure"' 2026-10-19T10:00:00Z)" "$(trial "${passed}")"
remote_refuses "a pull request that failed, before a trial that passed" "a workflow run did not pass"

main_push
expect 0 "a push to main whose CI and Compose passed" usage_remote=true
runs "$(run 21 ci.yml push completed "${passed}" 2026-10-19T11:00:00Z)" \
    "$(run 22 compose.yml workflow_dispatch in_progress null 2026-10-19T11:20:00Z)"
remote_refuses "a Compose run still going" "compose.yml is in_progress"
runs "$(run 21 ci.yml push completed "${passed}" 2026-10-19T11:00:00Z)"
remote_refuses "a push whose Release has not started Compose" "has not started Compose"
git_ update-ref -d refs/remotes/origin/feature
git_ update-ref -d refs/remotes/origin/main
expect 1 "an unpushed HEAD" usage_remote=true
says "HEAD is not pushed"
git_ update-ref refs/remotes/origin/main HEAD~1
unset TEST_GH CHECK_REMOTE_POLL CHECK_REMOTE_TIMEOUT

if [ "${failures}" -ne 0 ]; then
    echo "Check contracts failed (${failures})." >&2
    exit 1
fi
echo "Check contracts hold."
