#!/usr/bin/env bash
# Prove Compose reads each extension's own admission, one run per repository,
# when several extensions share a repository; composes only a settled set,
# deferring a release to the admission it waits on; and never names an
# extension in its log.
set -euo pipefail

repo_dir="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
bin="$work/bin"
mkdir -p "$bin"
printf '{"id": "example.policy"}\n' >"$work/policy.json"
policy_sha=$(sha256sum "$work/policy.json" | cut -d' ' -f1)
shared_head=$(printf 'a%.0s' $(seq 40))
gamma_head=$(printf 'c%.0s' $(seq 40))

# Runs take GitHub's workflow run fields (id, head_branch, head_sha, event,
# status, conclusion). api .../workflows/<file>/runs: the shared repository's
# newest runs, newest first: a success on a branch and one from a pull
# request, which never count; then on main TEST_INFLIGHT in progress,
# TEST_SHARED_NEWEST failed unless it is TEST_SHARED_SUCCESS, TEST_CANCELLED
# cancelled, and TEST_SHARED_SUCCESS, each of the shared head; none on main
# when TEST_NO_MAIN is set, and a failed call when TEST_API_FAILS is. Any
# other repository's newest is 300, a success of its head. api
# .../commits/main: the shared repository's head is TEST_HEAD. The --jq filter runs in jq. api
# .../runs/<id>: a run is the shared repository's, described by TEST_STARTED,
# and .../runs/<id>/jobs answers TEST_JOBS, `failure` when one failed. run
# download: an artifact exists when its name is in TEST_ARTIFACTS, its
# statement under TEST_SIGNED's policy for those in TEST_STALE. A POST to
# .../dispatches starts an admission. Every call is logged after the token it
# carries.
cat >"$bin/gh" <<'STUB'
#!/usr/bin/env bash
echo "$GH_TOKEN|$*" >>"$TEST_CALLS"
[ "$1 $2 $3" = "api --method POST" ] && exit 0
if [ "$1" = api ]; then
  case "$2" in
    repos/example/extensions/actions/workflows/*/runs\?*)
      if [ -n "$TEST_API_FAILS" ]; then
        echo "HTTP 502: Bad Gateway (https://api.github.com/$2)" >&2
        exit 1
      fi
      [ "$3" = --jq ] || exit 2
      jq -n --arg success "$TEST_SHARED_SUCCESS" --arg newest "$TEST_SHARED_NEWEST" --arg none "$TEST_NO_MAIN" \
            --arg inflight "$TEST_INFLIGHT" --arg cancelled "$TEST_CANCELLED" --arg sha "$TEST_SHARED_HEAD" '
        def run($id; $branch; $event; $status; $conclusion):
          {id: $id, head_branch: $branch, head_sha: $sha, event: $event, status: $status, conclusion: $conclusion};
        {workflow_runs: (
          [run(999; "feature"; "push"; "completed"; "success"), run(998; "main"; "pull_request"; "completed"; "success")] +
          if $none != "" then [] else
            (if $inflight != "" then [run($inflight | tonumber; "main"; "push"; "in_progress"; null)] else [] end) +
            (if $newest != "" and $newest != $success then [run($newest | tonumber; "main"; "push"; "completed"; "failure")] else [] end) +
            (if $cancelled != "" then [run($cancelled | tonumber; "main"; "push"; "completed"; "cancelled")] else [] end) +
            (if $success != "" then [run($success | tonumber; "main"; "push"; "completed"; "success")] else [] end)
          end)}' | jq -r "$4"
      exit ;;
    repos/*/actions/workflows/*/runs\?*)
      [ "$3" = --jq ] || exit 2
      jq -n --arg sha "$TEST_GAMMA_HEAD" '{workflow_runs: [{id: 300, head_branch: "main", head_sha: $sha,
        event: "push", status: "completed", conclusion: "success"}]}' | jq -r "$4"
      exit ;;
    repos/example/extensions/commits/main) printf '%s\n' "$TEST_HEAD"; exit 0 ;;
    repos/*/commits/main) printf '%s\n' "$TEST_GAMMA_HEAD"; exit 0 ;;
    repos/example/extensions/actions/runs/*/jobs\?*) printf '%s\n' "$TEST_JOBS"; exit 0 ;;
    repos/example/extensions/actions/runs/*) printf '%s\n' "$TEST_STARTED"; exit 0 ;;
    *) echo "gh: Not Found (HTTP 404)" >&2; exit 1 ;;
  esac
fi
[ "$1 $2" = "run download" ] || exit 2
repository="" name="" dir=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --repo) repository=$2; shift ;;
    --name) name=$2; shift ;;
    --dir) dir=$2; shift ;;
  esac
  shift
done
signed=$TEST_POLICY
case " $TEST_STALE " in *" $name "*) signed=stale ;; esac
case " $TEST_ARTIFACTS " in
  *" $name "*) mkdir -p "$dir" &&
    jq -n --arg name "$name" --arg sha "$signed" '{name: $name, policy: {sha256: $sha}}' >"$dir/admission.json" ;;
  *) echo "no artifact matches $name in $repository" >&2; exit 1 ;;
esac
STUB
chmod +x "$bin/gh"

workflow=.github/workflows/admit-plugin.yml
two_in_one="{\"extensions\": [
  {\"id\": \"example.beta\", \"repository\": \"example/extensions\", \"workflow\": \"$workflow\"},
  {\"id\": \"example.alpha\", \"repository\": \"example/extensions\", \"workflow\": \"$workflow\"},
  {\"id\": \"example.gamma\", \"repository\": \"example/gamma\", \"workflow\": \"$workflow\"}]}"
every_artifact="admission-example.alpha admission-example.beta admission-example.gamma"

admissions() {
  local set=$1; shift
  printf '%s' "$set" >"$work/set.json"
  : >"$work/calls"
  : >"$work/output"
  : >"$work/summary"
  rm -rf "$work/withheld" "$work/artifacts"
  (cd "$work" && PATH="$bin:$PATH" TEST_CALLS="$work/calls" WITHHELD_DIR="$work/withheld" \
    GITHUB_OUTPUT="$work/output" GITHUB_STEP_SUMMARY="$work/summary" IS_RELEASE="${RELEASE-true}" \
    TEST_SHARED_SUCCESS="${SUCCESS-200}" TEST_SHARED_NEWEST="${NEWEST-200}" TEST_INFLIGHT="${INFLIGHT-}" \
    TEST_NO_MAIN="${NO_MAIN-}" TEST_API_FAILS="${API_FAILS-}" TEST_SHARED_HEAD="$shared_head" \
    TEST_CANCELLED="${CANCELLED-}" TEST_JOBS="${JOBS--}" GH_TOKEN=reader ADMIT_TOKEN=admitter \
    TEST_HEAD="${HEAD-$shared_head}" TEST_GAMMA_HEAD="$gamma_head" \
    TEST_ARTIFACTS="${ARTIFACTS-$every_artifact}" TEST_POLICY="$policy_sha" TEST_STALE="${STALE-}" \
    ADMISSION_RUN="${STARTED_RUN-}" \
    TEST_STARTED="${STARTED-$(printf '%s\t%s\t%s\t%s' "$workflow" main push -)}" \
    "$repo_dir/tools/pipeline/admissions.sh" find set.json policy.json admissions.txt artifacts) >"$work/out" 2>&1
}
fail() { echo "$1" >&2; cat "$work/out" >&2; exit 1; }
quiet() {
  for name in example.alpha example.beta example.gamma example/extensions; do
    if grep -q "$name" "$work/out" "$work/summary" 2>/dev/null; then fail "$1: the public log names $name"; fi
  done
}
settled() { [ "$(cat "$work/output")" = "settled=$1" ] || fail "$2: settled is not $1"; }
dispatch='api --method POST repos/example/extensions/actions/workflows/admit-plugin.yml/dispatches'
readmitted() { grep -c "|$dispatch" "$work/calls" || true; }

admissions "$two_in_one" || fail "two extensions in one repository did not resolve"
[ "$(cat "$work/admissions.txt")" = "$(printf '%s\t%s\t%s\n' \
  example.alpha example/extensions 200 example.beta example/extensions 200 example.gamma example/gamma 300)" ] ||
  fail "each extension is not paired with its repository's newest successful run"
[ "$(grep -c '/runs?' "$work/calls")" -eq 2 ] || fail "a repository's runs were listed once per extension, not once"
for id in example.alpha example.beta example.gamma; do
  [ "$(jq -r .name "$work/artifacts/$id/admission.json")" = "admission-$id" ] || fail "$id did not get its own artifact"
done
settled true "a settled set"
[ "$(readmitted)" = 0 ] || fail "a settled set started an admission"
quiet "a composition"

fingerprint() { sha256sum "$work/admissions.txt" | cut -d' ' -f1; }
before=$(fingerprint)
SUCCESS=201 NEWEST=201 admissions "$two_in_one" || fail "a newer admission did not resolve"
[ "$(fingerprint)" != "$before" ] || fail "a new admission of one repository left the fingerprint as it was"
admissions "$(jq '.extensions |= map(select(.id != "example.beta"))' <<<"$two_in_one")" || fail "a smaller set did not resolve"
[ "$(fingerprint)" != "$before" ] || fail "dropping one of a repository's extensions left the fingerprint as it was"

NEWEST=201 admissions "$two_in_one" || fail "a failed newer admission held the composition back"
grep -q '::warning::' "$work/out" || fail "a failed newer admission was not warned about"
grep -q "example.alpha	example/extensions	200" "$work/admissions.txt" || fail "a failed admission was composed"
settled true "a failed newer admission"
quiet "a failed newer admission"

# A release waits on an admission in flight, which starts it again.
INFLIGHT=210 admissions "$two_in_one" || fail "a release with an admission in flight failed"
settled false "an admission in flight"
grep -q 'run 210 is in flight' "$work/summary" || fail "a deferral does not name the admission it waits on"
[ "$(readmitted)" = 0 ] || fail "an admission in flight was started again"
quiet "an admission in flight"
RELEASE=false INFLIGHT=210 admissions "$two_in_one" || fail "a pull request was held back by an admission in flight"
settled true "a pull request past an admission in flight"
grep -q "example.alpha	example/extensions	200" "$work/admissions.txt" || fail "a pull request did not compose the last successful admission"

# An admission under another policy is admitted again, once.
STALE=admission-example.beta admissions "$two_in_one" || fail "a release of a stale admission failed"
settled false "a stale admission"
[ "$(readmitted)" = 1 ] || fail "a stale admission was not admitted again, once"
grep -q 'another policy' "$work/summary" || fail "a deferral does not say the admission is under another policy"
quiet "a stale admission"
if STALE=admission-example.beta NEWEST=201 admissions "$two_in_one"; then
  fail "a stale admission whose repository failed since was deferred again"
fi
[ "$(readmitted)" = 0 ] || fail "a repository that failed since was admitted again"
grep -q '::error::.*another policy' "$work/out" || fail "a stale admission that failed since did not say so"
if RELEASE=false STALE=admission-example.alpha admissions "$two_in_one"; then fail "a pull request composed a stale admission"; fi
[ "$(readmitted)" = 0 ] || fail "a pull request started an admission"
grep -q '::error::.*another policy' "$work/out" || fail "a pull request's stale admission did not say so"
quiet "a pull request's stale admission"
STARTED_RUN=250 INFLIGHT=250 STALE=admission-example.alpha admissions "$two_in_one" ||
  fail "a stale admission that started the composition failed"
[ "$(readmitted)" = 1 ] || fail "a stale admission that started the composition was not admitted again"

# A main head with no admission run yet gets one.
other_head=$(printf 'b%.0s' $(seq 40))
HEAD=$other_head admissions "$two_in_one" || fail "a release of a head with no admission failed"
settled false "a head with no admission"
[ "$(readmitted)" = 1 ] || fail "a head with no admission run was not admitted"
[ "$(grep '^admitter|' "$work/calls")" = "admitter|$dispatch -f ref=main -f inputs[compose]=true" ] ||
  fail "an admission was not started with the token that only starts one, or that token read"
HEAD=$other_head CANCELLED=201 admissions "$two_in_one" || fail "a release past a cancelled admission failed"
[ "$(readmitted)" = 1 ] || fail "a cancelled admission read as a failed one, and its head was not admitted"
RELEASE=false HEAD=$other_head admissions "$two_in_one" || fail "a pull request was held back by a head with no admission"
settled true "a pull request past a head with no admission"
[ "$(readmitted)" = 0 ] || fail "a pull request admitted a head"

if ARTIFACTS="admission-example.alpha admission-example.gamma" admissions "$two_in_one"; then
  fail "a listed extension with no artifact in its run was composed"
fi
grep -q '::error::' "$work/out" || fail "a missing artifact did not fail with an error"
quiet "a missing artifact"
grep -q 'example.beta' "$work/withheld/admissions.log" || fail "the withheld log does not say which artifact is missing"

if SUCCESS="" admissions "$two_in_one"; then fail "a repository with no successful admission was composed"; fi
grep -q 'no successful admission on main' "$work/out" || fail "a repository with no successful admission did not say so"
quiet "no successful admission"

if NO_MAIN=1 admissions "$two_in_one"; then fail "a repository with no run on main in the page was composed"; fi
grep -q 'no admission run on main among its newest 100' "$work/out" ||
  fail "a page with no run on main did not say so"
! grep -q 'no successful admission' "$work/out" || fail "a page with no run on main read as no successful admission"
quiet "no run on main"

if API_FAILS=1 admissions "$two_in_one"; then fail "a failed API call was composed"; fi
grep -q '::error::the GitHub API failed .*HTTP 502: Bad Gateway' "$work/out" || fail "a failed API call did not fail with the API's error"
! grep -q 'admission on main\|admission run on main' "$work/out" || fail "a failed API call read as a missing admission"
quiet "a failed API call"
grep -q 'example/extensions' "$work/withheld/admissions.log" || fail "the withheld log does not say which repository's call failed"

if admissions "$(jq '.extensions[0].workflow = ".github/workflows/other.yml"' <<<"$two_in_one")"; then
  fail "two signers for one repository were accepted"
fi
quiet "two signers"

STARTED_RUN=250 INFLIGHT=250 admissions "$two_in_one" || fail "the run that started the composition was not composed"
settled true "the run that started the composition"
grep -q "example.beta	example/extensions	250" "$work/admissions.txt" || fail "a finishing admission was passed over for an older one"
grep -q "example.gamma	example/gamma	300" "$work/admissions.txt" || fail "another repository took the run that started the composition"
! grep -q '::warning::' "$work/out" || fail "a finishing admission was warned about as a failed one"
quiet "the run that started the composition"

STARTED_RUN=150 admissions "$two_in_one" || fail "an older starting run did not resolve"
grep -q "example.beta	example/extensions	200" "$work/admissions.txt" || fail "an older run displaced a newer successful one"

SUCCESS="" STARTED_RUN=250 INFLIGHT=250 admissions "$two_in_one" || fail "a repository's first admission was not composed"

# A failed admission starts the composition as it ends, which composes past it.
for failing in "failure -" "- failure"; do
  read -r jobs conclusion <<<"$failing"
  JOBS=$jobs STARTED=$(printf '%s\t%s\t%s\t%s' "$workflow" main push "$conclusion") STARTED_RUN=250 INFLIGHT=250 \
    admissions "$two_in_one" ||
    fail "a release that a failed admission started did not compose"
  settled true "a release a failed admission started"
  grep -q "example.beta	example/extensions	200" "$work/admissions.txt" || fail "a failed admission was composed"
  grep -q '::warning::' "$work/out" || fail "a release past a failed admission did not warn"
done

for wrong in "$(printf '%s\t%s\t%s\t%s' "$workflow" feature push -)" \
             "$(printf '%s\t%s\t%s\t%s' "$workflow" main pull_request -)" \
             "$(printf '%s\t%s\t%s\t%s' .github/workflows/other.yml main push -)"; do
  if STARTED_RUN=250 STARTED="$wrong" admissions "$two_in_one"; then
    fail "a starting run that is not a passing admission on main was composed: $wrong"
  fi
  quiet "a starting run that is not an admission"
done

admissions '{"extensions": []}' || fail "a composition of no extensions did not resolve"
[ ! -s "$work/admissions.txt" ] || fail "a composition of no extensions resolved an admission"
settled true "a composition of no extensions"
echo "admission resolution tests passed"
