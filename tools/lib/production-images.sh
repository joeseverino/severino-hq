# shellcheck shell=sh
# The images of the release production runs, for the drills that upgrade it:
#   . ./tools/lib/production-images.sh
#   images="$(production_images '' /runner)"
# Prints, one a line, the public image at the tag Sign gives a main commit's,
# and with /runner the worker image it pins, each pulled for the one platform CI
# publishes them for, its runners' (a machine of another runs it emulated).
# Prints nothing while no release of HQ is live.

production_images() {
    production_commit="$(python3 -m tools.pipeline.production running --if-live)" || return 1
    [ -n "${production_commit}" ] || return 0
    production_repository="${GITHUB_REPOSITORY:-$(gh repo view --json nameWithOwner --jq .nameWithOwner)}" || return 1
    for production_suffix in "$@"; do
        case "${production_suffix}" in
            /runner) production_image="$(docker run --rm --network none --platform linux/amd64 --entrypoint cat "${production_image}" /app/deploy/automation/image)" || return 1 ;;
            *) production_image="ghcr.io/${production_repository}:${production_commit}" ;;
        esac
        docker pull --quiet --platform linux/amd64 "${production_image}" >/dev/null || return 1
        printf '%s\n' "${production_image}"
    done
}
