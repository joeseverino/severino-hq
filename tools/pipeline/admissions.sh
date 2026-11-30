#!/usr/bin/env bash
# The extensions' signed admissions: whether they are settled, which run holds
# each one, and its files.
#   tools/pipeline/admissions.sh find SET POLICY OUT DIR
# SET is the composition set, in the shape of composition/extensions.json, and
# POLICY the admission policy this composition holds them to. OUT gets
# id<TAB>repository<TAB>run, one line per extension, and DIR/<id> each
# extension's own artifact. settled=true|false goes to $GITHUB_OUTPUT.
#
# Several extensions may live in one repository. One repository is one trust
# domain: its extensions are signed by the same admission workflow and admitted
# together by one run, which is resolved once per repository: the newest
# successful run on main. Each extension's artifact, `admission-<id>`, is read
# from that run (.github/actions/admit-plugin/action.yml names it).
#
# An admission starts its composition as its run ends, while that run is still
# finishing, so it is not yet a successful one. ADMISSION_RUN names it: the
# repository it belongs to is composed from it when it is that repository's
# admission on main, not failed, and newer than its newest successful run. Its
# signatures are verified like any other's. One that failed starts the
# composition too, and a job or step of it that failed marks it failed while it
# finishes: the composition passes over it as over any failed admission, so a
# release that deferred to it composes either way.
#
# A composition is made of a settled set: each repository's admission is for
# its main head and under POLICY, with none newer in flight. A release
# (IS_RELEASE=true) of an unsettled set defers, and the admission it waits on
# starts the composition when it ends: one in flight already does, and a
# repository whose head has no run or whose admission is under another policy
# has one started here. That one is built against host main, so it settles
# main's composition; a repository that has tried since and failed refuses
# instead; a run cancelled, as a newer push cancels the one before, is no try.
# A pull request never starts one: it composes past an admission in flight,
# which its merge composes again, and refuses one under another policy.
#
# OUT is the whole input to Compose's "has anything changed?": a new wheel
# cannot exist without a new run, and a listed extension is a line of its own,
# so a change to any one package or to the set changes OUT.
#
# This runs in a public log, so nothing it prints names an extension or a
# repository; what failed is written to $WITHHELD_DIR, which is sealed. Needs
# GH_TOKEN able to read the extensions' runs and contents, and in a release
# ADMIT_TOKEN, which only starts their admissions.
set -euo pipefail

usage() { echo "usage: $0 find SET POLICY OUT DIR" >&2; exit 2; }
fail() { echo "::error::$1" >&2; exit 1; }

withheld="${WITHHELD_DIR:-${TMPDIR:-/tmp}}"
mkdir -p "$withheld"
log="$withheld/admissions.log"

# Whether RUN is REPOSITORY's admission by WORKFLOW on main, finishing or
# finished well. Not that repository's run at all is "no", and so is one that
# failed, which it also names as `ended`; anything else unexpected fails.
admitting() {
  local repository=$1 workflow=$2 run=$3 found path branch event conclusion
  if ! found=$(gh api "repos/$repository/actions/runs/$run" \
        --jq '[.path, .head_branch, .event, (.conclusion // "-")] | @tsv' 2>"$withheld/run.err"); then
    grep -q 'HTTP 404' "$withheld/run.err" && return 1
    cat "$withheld/run.err" >>"$log"
    fail "could not ask an extension repository for the admission run that started this composition"
  fi
  IFS=$'\t' read -r path branch event conclusion <<<"$found"
  if [ "${path%%@*}" != "$workflow" ] || [ "$branch" != main ] || [ "$event" = pull_request ]; then
    echo "run $run of $repository: $found" >>"$log"
    fail "the admission run that started this composition is not an admission on main"
  fi
  # Called as a condition, where set -e stops nothing: a failed call ends the
  # script here, having said why.
  if [ "$conclusion" = - ]; then
    conclusion=$(asked "$repository" "reading the jobs of the admission run of" \
      "repos/$repository/actions/runs/$run/jobs?per_page=100" \
      --jq 'if any(.jobs[]; .conclusion == "failure" or any(.steps[]?; .conclusion == "failure"))
            then "failure" else "-" end') || exit 1
  fi
  [[ "$conclusion" = - || "$conclusion" = success ]] && return
  ended=$run
  return 1
}

# `gh api` for one of REPOSITORY's answers, which fails here with the API's own
# error, the repository and URLs taken out. gh retries nothing.
asked() {
  local repository=$1 what=$2 error; shift 2
  gh api "$@" 2>"$withheld/api.err" && return
  { echo "$what of $repository:"; cat "$withheld/api.err"; } >>"$log"
  error=$(head -n 1 "$withheld/api.err")
  error=${error//"$repository"/an extension repository}
  error=$(sed -E 's#https?://[^ )]+#<url>#g' <<<"$error")
  fail "the GitHub API failed $what an extension repository: ${error:-gh said nothing}"
}

# REPOSITORY's WORKFLOW runs on main among its newest 100, as five words: how
# many there are; the run to compose (CLAIMED when newer than the newest
# successful one), `-` for none; the newest run after it still in flight, `-`
# for none; how many after it failed, ENDED among them and a cancelled or
# skipped run none; and whether HEAD has a run. Filtered here: the API's status
# and branch parameters can answer an empty list with success for runs that
# exist.
main_runs() {
  local repository=$1 workflow=$2 claimed=$3 head=$4 ended=${5:-0}
  asked "$repository" "listing the admission runs of" \
    "repos/$repository/actions/workflows/${workflow##*/}/runs?per_page=100" --jq "
      [.workflow_runs[] | select(.head_branch == \"main\" and .event != \"pull_request\")] as \$runs |
      ([\$runs[] | select(.conclusion == \"success\").id] + [${claimed:-empty}] | max) as \$run |
      [\$runs[] | select(.id > (\$run // 0) and .id != \$run)] as \$after |
      [\$after[] | select(.id == $ended or (.status == \"completed\" and
        .conclusion != \"cancelled\" and .conclusion != \"skipped\"))] as \$failed |
      \"\(\$runs | length) \(\$run // \"-\")\" +
      \" \(\$after | map(select(.status != \"completed\" and .id != $ended))[0].id // \"-\")\" +
      \" \(\$failed | length) \(any(\$runs[]; .head_sha == \"$head\"))\""
}

# The policy each of REPOSITORY's extensions was admitted under in RUN, one
# line each, its artifact left in DIR/<id>.
admitted_policies() {
  local set=$1 repository=$2 run=$3 dir=$4 id
  while IFS= read -r id; do
    # The id becomes a directory and an artifact name: a plain name only.
    [[ "$id" =~ ^[A-Za-z0-9_-]+(\.[A-Za-z0-9_-]+)*$ ]] || fail "an extension id is not a plain dotted name"
    if ! gh run download "$run" --repo "$repository" --name "admission-$id" --dir "$dir/$id" 2>>"$log"; then
      echo "$id: no admission-$id in run $run of $repository, or it could not be read" >>"$log"
      fail "a listed extension has no artifact of its own in its repository's newest successful admission run; which one is in this run's sealed failure logs"
    fi
    jq -r '.policy.sha256 // "-"' "$dir/$id/admission.json" 2>/dev/null || echo -
  done < <(jq -r --arg repository "$repository" '.extensions[] | select(.repository == $repository) | .id' "$set")
}

# Defer this composition: say what it waits on, where the run's summary shows it.
defer() {
  echo "::notice::$1"
  echo "Deferred: $1" >>"${GITHUB_STEP_SUMMARY:-/dev/null}"
  settled=false
}

# Start REPOSITORY's admission on main, which starts the composition when it
# ends, through the dispatch endpoint, the one call ADMIT_TOKEN may make.
readmit() {
  local repository=$1 workflow=$2 why=$3
  if ! GH_TOKEN="${ADMIT_TOKEN:?a release starts an admission with ADMIT_TOKEN}" gh api --method POST \
       "repos/$repository/actions/workflows/${workflow##*/}/dispatches" -f ref=main -f 'inputs[compose]=true' \
       >/dev/null 2>>"$log"; then
    echo "starting the admission of $repository failed" >>"$log"
    fail "could not start an extension repository's admission"
  fi
  defer "$why; an admission was started on its main, and its end starts this composition"
}

find_admissions() {
  local set=$1 policy=$2 out=$3 dir=$4 repository workflow listed count run inflight failed headed head
  local started=${ADMISSION_RUN:-} claimed ended release=${IS_RELEASE:-false} wanted signed
  [[ -z "$started" || "$started" =~ ^[0-9]+$ ]] || fail "the admission run that started this composition is not a run id"
  jq -e '.extensions | type == "array"' "$set" >/dev/null 2>&1 ||
    fail "the composition set has no extensions list"
  jq -e '.extensions | group_by(.repository) | all(map(.workflow) | unique | length == 1)' "$set" >/dev/null ||
    fail "extensions that share a repository must name the same admission workflow: one repository is one signer"
  wanted=$(sha256sum "$policy" | cut -d' ' -f1)
  settled=true
  : >"$out"
  mkdir -p "$dir"
  while IFS=$'\t' read -r repository workflow; do
    claimed="" ended=""
    if [ -n "$started" ] && admitting "$repository" "$workflow" "$started"; then claimed=$started; fi
    # A failed call stops the script here, with the API's error.
    head=$(asked "$repository" "reading the main head of" "repos/$repository/commits/main" --jq .sha)
    [[ "$head" =~ ^[0-9a-f]{40}$ ]] || fail "an extension repository's main head is not a commit"
    listed=$(main_runs "$repository" "$workflow" "$claimed" "$head" "$ended")
    read -r count run inflight failed headed <<<"$listed"
    if [ "$run" = - ] && [ "$count" = 0 ]; then
      echo "$repository has no admission run on main among its newest 100" >>"$log"
      fail "an extension repository has no admission run on main among its newest 100, so whether one succeeded is unknown"
    fi
    if [ "$run" = - ]; then
      echo "$repository has no successful admission on main" >>"$log"
      fail "an extension repository has no successful admission on main"
    fi
    if [ "$inflight" != - ]; then
      if [ "$release" = true ]; then
        defer "an extension repository's admission run $inflight is in flight, and its end starts this composition"
        continue
      fi
      echo "::notice::an extension repository's admission run $inflight is in flight; composing its last successful one, which its merge composes again"
    fi
    signed=$(admitted_policies "$set" "$repository" "$run" "$dir" | sort -u)
    if [ "$signed" != "$wanted" ]; then
      echo "$repository run $run: admitted under $(tr '\n' ' ' <<<"$signed")" >>"$log"
      [ "$failed" = 0 ] ||
        fail "an extension repository's admission failed since its last successful one, which was admitted under another policy than this composition's $wanted"
      [ "$release" = true ] ||
        fail "an extension repository was admitted under another policy than this composition's $wanted: main's composition admits it again, and this one passes once that admission lands"
      readmit "$repository" "$workflow" "an extension repository's admission run $run is under another policy than this composition's"
      continue
    fi
    if [ "$headed" != true ] && [ "$failed" = 0 ] && [ "$release" = true ]; then
      readmit "$repository" "$workflow" "an extension repository's main head has no admission run"
      continue
    fi
    # One that failed since does not hold back the host or the other
    # extensions: the composed suite runs every extension's tests against this
    # host, so an older wheel is proven before it ships.
    if [ "$failed" != 0 ]; then
      echo "::warning::an extension repository's newest admission on main failed; composing its last successful one"
    fi
    jq -r --arg repository "$repository" --arg run "$run" \
      '.extensions[] | select(.repository == $repository) | [.id, .repository, $run] | @tsv' "$set" >>"$out"
  done < <(jq -r '.extensions | unique_by(.repository)[] | [.repository, .workflow] | @tsv' "$set")
  echo "settled=$settled" >>"${GITHUB_OUTPUT:-/dev/null}"
  [ "$settled" = true ] || return 0
  sort -o "$out" "$out"
  printf 'resolved %s extension(s) from %s admission run(s)\n' \
    "$(grep -c . "$out" || true)" "$(cut -f3 "$out" | sort -u | grep -c . || true)"
}

case "${1:-}" in
  find) [ "$#" -eq 5 ] || usage; find_admissions "$2" "$3" "$4" "$5" ;;
  *) usage ;;
esac
