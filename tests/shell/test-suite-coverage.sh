#!/bin/sh
# Prove test:suite has coverage judge its own floor (pyproject.toml) on the one
# report it reads the total from (test:coverage), and says that same total in
# the step summary, unless it runs one share of CI's Test job, whose data is
# judged with the others'; and that the runner's slowest classes reach var/gate
# and the summary.
set -eu

repo="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
task=mise-tasks/test/suite
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT

fixture="${work}/checkout"
mkdir -p "${fixture}/mise-tasks/test" "${work}/bin"
cp "${repo}/${task}" "${repo}/mise-tasks/test/coverage" "${fixture}/mise-tasks/test/"
# shellcheck source=tests/shell/task-libraries.sh
. "${repo}/tests/shell/task-libraries.sh"
copy_libraries "${repo}" "${fixture}" "${task}"

# uv: the suite passes, and coverage's total is TEST_TOTAL. Every coverage
# report is logged and ends as TEST_VERDICT says its configured floor did.
cat >"${work}/bin/uv" <<'STUB'
#!/bin/sh
shift
args="$*"
case "${args}" in
    "coverage run"*)
        echo "Ran 3 tests in 0.100s"
        echo
        echo "Slowest test classes (load average at start / end: 1.00 1.00 1.00 / 2.00 2.00 2.00):"
        echo "      12.5s  example.tests.test_slow.SlowTests"
        echo "OK" ;;
    "coverage report"*)
        echo "${args}" >>"${TEST_REPORTS}"
        echo "${TEST_TOTAL}"
        [ "${TEST_VERDICT}" = 0 ] || echo "Coverage failure: total of ${TEST_TOTAL} is less than fail-under=90"
        exit "${TEST_VERDICT}" ;;
esac
STUB
chmod +x "${work}/bin/uv"

failures=0
fail() { echo "FAIL $*" >&2; failures=$((failures + 1)); }

judge() { # judge <total> <verdict> [share]; prints the task's exit status
    : >"${work}/reports"
    : >"${work}/summary"
    status=0
    # Run as
    # mise runs a file task: in its config root, named by MISE_CONFIG_ROOT.
    rm -rf "${fixture:?}/var"
    (cd "${fixture}" && CI=1 UV_PYTHON=3.99 PATH="${work}/bin:${PATH}" TEST_TOTAL="$1" TEST_VERDICT="$2" \
        TEST_REPORTS="${work}/reports" HQ_SHARD="${3:-}" GITHUB_STEP_SUMMARY="${work}/summary" MISE_CONFIG_ROOT="${fixture}" \
        "./${task}") >"${work}/out" 2>&1 || status=$?
    echo "${status}"
}

for case in 91.50:0 89.99:2; do
    total="${case%%:*}"
    want="${case#*:}"
    got="$(judge "${total}" "${want}")"
    [ "${got}" = "${want}" ] || fail "coverage ${total}%: exit ${got}, not ${want}
$(cat "${work}/out")"
    [ "$(grep -c '' "${work}/reports"):$(grep -c -e '--fail-under' "${work}/reports")" = 1:0 ] ||
        fail "coverage ${total}%: its configured floor is not judged on the one report the total is read from
$(cat "${work}/reports")"
    if [ "${want}" = 0 ]; then
        grep -qF "coverage ${total}%" "${work}/summary" ||
            fail "coverage ${total}%: the summary does not say the total judged"
        grep -qF "<code>example.tests.test_slow.SlowTests</code>" "${work}/summary" ||
            fail "coverage ${total}%: the summary does not name the slowest class"
    else
        grep -qF "Coverage failure: total of ${total} is less than fail-under=90" "${work}/out" ||
            fail "coverage ${total}%: coverage's verdict is not shown"
    fi
    kept="${fixture}/var/gate/test-classes-3.99.txt"
    { grep -q '^Slowest test classes' "${kept}" && grep -qF 'example.tests.test_slow.SlowTests' "${kept}" &&
        ! grep -q '^OK' "${kept}"; } 2>/dev/null ||
        fail "coverage ${total}%: var/gate does not keep the slowest classes, and only them
$(cat "${kept}" 2>/dev/null)"
done

# One share's total is below the floor by design: the share keeps its data and judges nothing.
got="$(judge 42.00 2 1/3)"
[ "${got}:$(grep -c '' "${work}/reports")" = 0:0 ] || fail "share 1/3: exit ${got}, and a share judged its own floor
$(cat "${work}/out")"

if [ "${failures}" -ne 0 ]; then
    echo "test:suite coverage contracts failed (${failures})." >&2
    exit 1
fi
echo "test:suite coverage contracts hold."
