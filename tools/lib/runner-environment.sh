# shellcheck shell=sh
# The automation worker's environment on this machine, sourced from the
# checkout's root in one line:
#   . ./tools/lib/runner-environment.sh
# It is var/runner/venv, the runner group's, which smoke:runner and the worker
# beside a development server share, so the checkout's .venv keeps the default
# groups CI tests with. The worker looks in it for the collections
# hq_runner/collections.yml pins (hq_runner/ansible.py, COLLECTIONS), installed
# as the image's runner-build stage installs them. Each set of pins is fetched
# from GitHub once per machine, into a folder named for it that every worktree
# links to.
runner_venv=var/runner/venv
runner_collections=$runner_venv/share/ansible/collections
UV_PROJECT_ENVIRONMENT=$runner_venv uv sync --inexact --group runner --quiet
pins=$(cksum <hq_runner/collections.yml)
collections=${XDG_CACHE_HOME:-$HOME/.cache}/severino-hq-collections/${pins%% *}
if [ ! -d "$collections" ]; then
    mkdir -p "${collections%/*}"
    fill=$(mktemp -d "${collections%/*}/.fill.XXXXXX")
    ANSIBLE_HOME=var/runner/ansible ANSIBLE_COLLECTIONS_PATH=$fill \
        "$runner_venv/bin/ansible-galaxy" collection install \
        --no-deps --requirements-file hq_runner/collections.yml --collections-path "$fill" >/dev/null ||
        { rm -rf "$fill" && return 1; }
    # A folder is renamed whole, so a worktree finds every collection or none.
    [ -d "$collections" ] || mv "$fill" "$collections"
    rm -rf "$fill"
fi
[ -L "$runner_collections" ] || rm -rf "$runner_collections"
mkdir -p "${runner_collections%/*}"
ln -sfn "$collections" "$runner_collections"
