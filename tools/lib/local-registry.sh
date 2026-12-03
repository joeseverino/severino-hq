# shellcheck shell=sh
# A registry on this machine that gives an image the digest-pinned reference
# a deploy records, for the host drills: an image built here has no digest,
# and one pulled from GHCR has one hq-host would pull again by.
#   . ./tools/lib/local-registry.sh
#   local_registry_start
#   pinned="$(local_registry_pin IMAGE NAME)"
#   local_registry_stop
# Each docker call runs through sudo, as the drills' do. Each drill that
# sources this runs its own registry, named for its process on a port Docker
# picks, so drills that run at once never share one.

local_registry="severino-hq-drill-registry-$$"
local_registry_image=registry:3@sha256:38907510915c3f1604c7e83d6ab602ab3020d092f73bdaed8696773693ff768c

local_registry_start() {
    sudo docker run --detach --name "${local_registry}" --publish 127.0.0.1::5000 "${local_registry_image}" >/dev/null
    local_registry_address="localhost:$(sudo docker port "${local_registry}" 5000/tcp | sed -n '1s/.*://p')"
}

local_registry_stop() {
    sudo docker rm --force "${local_registry}" >/dev/null 2>&1 || true
}

# Pushes IMAGE to the drill's registry as NAME, a repository and a tag, and
# prints the digest the registry holds for it: an image can carry several, and
# only this one resolves from here. The first push waits for the registry to answer.
local_registry_pin() {
    sudo docker tag "$1" "${local_registry_address}/$2"
    tries=0
    until sudo docker push --quiet "${local_registry_address}/$2" >/dev/null 2>&1; do
        tries=$((tries + 1))
        [ "${tries}" -lt 30 ] || return 1
        sleep 1
    done
    sudo docker inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "${local_registry_address}/$2" | grep "^${local_registry_address}/${2%%:*}@" | head -n 1
}
