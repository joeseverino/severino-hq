#!/bin/sh
# The host's audit fails when any one of its three finds something, after all
# three ran, and scans the lockfile of each language the repository locks.
set -eu

repo_dir="$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)"
shell="${SHELL_UNDER_TEST:-/bin/sh}"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
mkdir "$work/bin"

# uv audit, uv run (the pinned tools' audit) and osv-scanner scan: each logs
# its call, and the one FINDS names finds something.
cat >"$work/bin/uv" <<EOF
#!/bin/sh
echo "\$*" >>"$work/ran"
[ "\$1" != "\${FINDS:-}" ]
EOF
cp "$work/bin/uv" "$work/bin/osv-scanner"
chmod +x "$work/bin/uv" "$work/bin/osv-scanner"

fail() { echo "$1" >&2; exit 1; }
for finds in "" audit scan run; do
    : >"$work/ran"
    ended=0
    FINDS="$finds" PATH="$work/bin:$PATH" "$shell" "$repo_dir/tools/pipeline/audit.sh" || ended=1
    [ "$ended" = "${finds:+1}" ] || [ "$ended$finds" = 0 ] || fail "with '$finds' finding something, the audit exited $ended"
    for each in audit scan run; do
        grep -q "^$each " "$work/ran" || fail "with '$finds' finding something, the audit left out $each"
    done
done
for lock in uv.lock tools/lint/package-lock.json go.mod; do
    grep -q -- "--lockfile=$repo_dir/$lock" "$work/ran" || fail "osv-scanner did not scan $lock"
done
