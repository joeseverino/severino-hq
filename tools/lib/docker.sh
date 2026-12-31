# shellcheck shell=sh
# Sourced by a task that runs containers.
docker info >/dev/null 2>&1 || {
    echo "Docker is not running. Start Docker, then run this again." >&2
    exit 69
}
