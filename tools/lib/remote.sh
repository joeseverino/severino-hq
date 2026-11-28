# shellcheck shell=sh
# The line a gate a person types takes first, before any work of its own:
#   . ./tools/lib/remote.sh
# With a second machine set (git config hq.gateRemote, which every worktree of
# the repository shares however it was made; HQ_GATE_REMOTE overrides it, and
# empty keeps a run here), the task runs on whichever machine has the tokens
# it takes free now, that machine first, and on that machine this ends with
# its status; when the machine does not answer, it says so in one line. A run
# here goes on, as do the tasks it runs, which HQ_GATE_HERE tells not to ask
# again. A task that weighs its run sets `turn_share` first, by the line the
# machine that runs it reads again; one that sets none takes every token
# (tools/gate/remote.py; docs/Development.md, Gates on a second machine).
# HQ_GATE_THERE keeps a run off this machine: it waits for its turn there,
# and where there is no machine to take it, nothing runs. A run of no tokens,
# which runs beside the turn, runs here: its seconds of work are shorter than
# the trip.
if [ "${turn_share:-all}" = 0 ]; then
    return 0
fi
if [ -z "${HQ_GATE_REMOTE+set}" ]; then
    HQ_GATE_REMOTE=$(git config --get hq.gateRemote || true)
    export HQ_GATE_REMOTE
fi
if [ -n "${HQ_GATE_REMOTE:-}" ] && [ -z "${HQ_GATE_HERE:-}" ]; then
    remote_status=0
    uv run --locked python -m tools.gate.remote "${turn_share:-all}" || remote_status=$?
    [ "${remote_status}" -eq 75 ] || exit "${remote_status}"
    HQ_GATE_HERE=1
    export HQ_GATE_HERE
fi
if [ -n "${HQ_GATE_THERE:-}" ]; then
    echo "[${MISE_TASK_NAME:-}] runs only on a second machine, and none takes it, so nothing runs" >&2
    exit 0
fi
