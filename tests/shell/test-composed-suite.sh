#!/bin/sh
# Prove the composed suite's public log names each failed host test once, with
# the command that reruns it, and nothing of an extension: not its test's name,
# nor the subject and values of a host test's subtest.
set -eu

repo="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "${work}"' EXIT
mkdir "${work}/bin"

# docker prints a failed run as unittest words it.
cat >"${work}/bin/docker" <<'STUB'
#!/bin/sh
cat <<'OUT'
FAIL: test_each (hq.example.tests.test_walk.WalkTests.test_each) [example_alpha.secret] (key='example-value')
FAIL: test_each (hq.example.tests.test_walk.WalkTests.test_each) (key='example-other')
ERROR: test_plain (hq.example.tests.test_walk.WalkTests.test_plain)
ERROR: setUpClass (hq.example.tests.test_setup.SetUpTests)
ERROR: hq.example.tests.test_gone (unittest.loader._FailedTest.hq.example.tests.test_gone)
FAIL: test_own (example_alpha.tests.test_own.OwnTests.test_own) (key='example-value')
Ran 9 tests in 1.000s

FAILED (failures=4, errors=3)
OUT
exit 1
STUB
chmod +x "${work}/bin/docker"

status=0
(cd "${repo}" && env -u GITHUB_RUN_ID PATH="${work}/bin:${PATH}" WITHHELD_DIR="${work}/withheld" \
    tools/pipeline/composed-suite.sh example-image) >"${work}/out" || status=$?

[ "${status}" = 1 ] || { echo "a failed suite exited ${status}" >&2; exit 1; }
tests=hq.example.tests
cat >"${work}/want" <<WANT
composed suite: Ran 9 tests in 1.000s
composed suite: FAILED (failures=4, errors=3)
::error title=Composed suite::Rerun: mise run test --composed ${tests}.test_walk.WalkTests.test_each ${tests}.test_walk.WalkTests.test_plain ${tests}.test_setup.SetUpTests ${tests}.test_gone%0A${tests}.test_walk.WalkTests.test_each%0A${tests}.test_walk.WalkTests.test_plain%0A${tests}.test_setup.SetUpTests%0A${tests}.test_gone
::error title=Composed suite::1 extension test(s) failed; the full output is in this run's sealed failure logs (mise run failure-logs RUN_ID).
WANT
diff "${work}/want" "${work}/out"

# One whose runner died mid-way began: it says so, by the error's type alone.
died() { # died <what docker prints> <the annotation's title>
    printf '#!/bin/sh\ncat <<OUT\n%s\nOUT\nexit 1\n' "$1" >"${work}/bin/docker"
    (cd "${repo}" && PATH="${work}/bin:${PATH}" WITHHELD_DIR="${work}/withheld" \
        tools/pipeline/composed-suite.sh example-image) >"${work}/out" || true
    grep -q "title=$2::.*: _pickle.PicklingError; " "${work}/out" || { echo "not '$2':" >&2; cat "${work}/out" >&2; exit 1; }
    if grep -q example_alpha "${work}/out"; then echo "the public log names an extension" >&2; exit 1; fi
}
error='_pickle.PicklingError: cannot pickle example_alpha.tests'
died "Found 1104 test(s).
${error}" "Composed suite stopped"
died "${error}" "Composed suite did not run"
