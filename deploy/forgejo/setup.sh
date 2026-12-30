#!/bin/sh
# Sets up the Forgejo beside it for HQ (docs/Forgejo.md). Run again, it makes
# only what is missing.
set -eu
umask 077

fail() {
    echo "$*" >&2
    exit 1
}

fresh=
if [ "${1-}" = --new-tokens ]; then
    fresh=1
    shift
fi
[ $# -ge 2 ] || fail "Usage: sudo ./setup.sh [--new-tokens] SERVER DOMAIN [SITE=PORT...], such as: sudo ./setup.sh box example.com id.example.com=1411"
server=$1 domain=$2
shift 2
case $server in '' | -* | *[!a-z0-9-]*) fail "SERVER is this server's name in HQ: small letters, digits and hyphens." ;; esac
case $domain in '' | [.-]* | *. | *..* | *[!a-z0-9.-]*) fail "DOMAIN is a domain of yours, such as example.com." ;; esac
for site; do
    case $site in -* | .* | *[!a-z0-9.=-]* | *=*=* | *=*[!0-9]* | *= | =*) fail "$site is not a site and its port, such as id.example.com=1411." ;; *=*) ;; *) fail "$site has no port: write it as $site=1411." ;; esac
done
[ "$(id -u)" -eq 0 ] || fail "Run it with sudo: it writes files only root may read."
cd "$(dirname "$0")"

person=operator bot=hq name=servers
host=git.$domain repo=$person/$name folder=reverse-proxy/$server

made() { echo "made   $*"; }
found() { echo "found  $*"; }
forgejo() { docker exec forgejo forgejo admin user "$@"; }

# call METHOD PATH [JSON] leaves the answer in $answer and its status in $status.
# What it sends reaches curl on standard input, never as an argument.
call() {
    answer=$(
        {
            printf 'silent\nshow-error\nrequest = %s\nurl = "http://127.0.0.1:3000/api/v1%s"\n' "$1" "$2"
            printf 'user = "hq-setup:%s"\nheader = "Sudo: %s"\n' "$(quoted "$password")" "$person"
            [ -z "${3-}" ] || printf 'header = "Content-Type: application/json"\ndata-raw = "%s"\n' "$(quoted "$3")"
            printf 'write-out = "\\n%%{http_code}"\n'
        } | docker exec -i forgejo curl --config -
    )
    status=${answer##*
}
}
quoted() { printf %s "$1" | tr '\n' ' ' | sed 's/[\\"]/\\&/g'; }

# want STATUS WHAT ends the setup where the last call answered another status.
want() { [ "$status" = "$1" ] || fail "Forgejo did not make $2: $answer"; }

# exists PATH is whether Forgejo has it.
exists() {
    call GET "$1"
    case $status in 200 | 204) ;; 404) return 1 ;; *) fail "Forgejo did not answer for $1: $answer" ;; esac
}

# account NAME FLAG... makes an account and prints its password.
account() {
    login=$1
    shift
    said=$(forgejo create --username "$login" --email "$login@$host" --random-password \
        --random-password-length 32 --must-change-password=false "$@")
    printf '%s\n' "$said" | sed -n "s/^generated random password is '\(.*\)'\$/\1/p"
}

# keep FILE writes what it reads to a file only root may read.
keep() {
    cat >"secrets/.$1"
    mv "secrets/.$1" "secrets/$1"
}

if [ "$(cat .env 2>/dev/null)" = "GIT_HOST=$host" ]; then
    found "the address https://$host"
else
    echo "GIT_HOST=$host" >.env
    made "the address https://$host"
fi
docker compose up --detach --wait --quiet-pull
mkdir -p secrets

# An administrator of its own, gone when the script ends, so that it needs no
# password of yours.
forgejo delete --username hq-setup >/dev/null 2>&1 || :
trap 'forgejo delete --username hq-setup >/dev/null' EXIT
trap 'exit 1' HUP INT TERM
person_exists=$(forgejo list | awk -v name="$person" '$2 == name')
password=$(account hq-setup --admin)

if [ -n "$person_exists" ]; then
    found "your account, $person"
else
    theirs=$(account "$person" --admin)
    printf '%s\n' "$theirs" | keep "$person-password"
    made "your account, $person"
fi

if exists "/users/$bot"; then
    found "HQ's account, $bot"
else
    account "$bot" --restricted >/dev/null
    made "HQ's account, $bot"
fi

if exists "/repos/$repo"; then
    found "the private repository $repo"
else
    call POST /user/repos "{\"name\":\"$name\",\"private\":true,\"default_branch\":\"main\"}"
    want 201 "the repository"
    made "the private repository $repo"
fi

if exists "/repos/$repo/branches/main"; then
    if exists "/repos/$repo/contents/$folder/Caddyfile"; then
        found "$folder in it"
    else
        echo "left   $folder is not in it: add it with a pull request"
    fi
else
    # HQ, where it is on this server at a name Caddy serves: Tailscale serves its own.
    hq=$(sed -n 's|.*"address" *: *"https://\([a-z0-9.-]*\)".*|\1|p' /etc/severino-hq/host.json 2>/dev/null || :)
    case $hq in '' | *.ts.net) ;; *) set -- "$hq=8000" "$@" ;; esac
    caddyfile=$(base64 -w0 <<CADDY
# With this, only root can change what Caddy serves. Without it, any program
# on the server can. The rest brings Caddy's own certificates back after
# weeks shut down: cleaning would delete the ones it is renewing, and what
# signs them, a week long by default, would have expired with them.
{
	admin unix//run/caddy-admin.sock
	storage_clean_interval off
	pki {
		ca {
			intermediate_lifetime 365d
		}
	}
}

# A site any device that reaches this server may open. sites.caddy has a line
# for each: import private_ca, its name, and the port it listens on here.
(private_ca) {
	{args[0]} {
		tls internal
		reverse_proxy 127.0.0.1:{args[1]}
	}
}

import sites.caddy

# This server reads these files from here, so HQ never removes it.
import private_ca $host 3000
$(for site; do echo "import private_ca ${site%=*} ${site#*=}"; done)
CADDY
    )
    call POST "/repos/$repo/contents" "{\"branch\":\"main\",\"message\":\"Add $server\",\"files\":[
        {\"operation\":\"create\",\"path\":\"$folder/Caddyfile\",\"content\":\"$caddyfile\"},
        {\"operation\":\"create\",\"path\":\"$folder/sites.caddy\",\"content\":\"\"}]}"
    want 201 "the starter files"
    made "$folder in it, with an empty sites.caddy and a Caddyfile that serves $host$(for site; do printf ', %s' "${site%=*}"; done)"
fi

if exists "/repos/$repo/collaborators/$bot"; then
    found "HQ's access to it"
else
    call PUT "/repos/$repo/collaborators/$bot" '{"permission":"write"}'
    want 204 "HQ's access"
    made "HQ's access to it"
fi

if exists "/repos/$repo/branch_protections/main"; then
    found "main's protection"
else
    call PATCH "/repos/$repo" '{"has_pull_requests":true,"allow_squash_merge":true,"default_merge_style":"squash",
        "allow_merge_commits":false,"allow_rebase":false,"allow_rebase_explicit":false,
        "allow_fast_forward_only_merge":false,"allow_manual_merge":false}'
    want 200 "squash the one way to merge"
    call POST "/repos/$repo/branch_protections" "{\"rule_name\":\"main\",\"enable_push\":false,\"apply_to_admins\":true,
        \"require_signed_commits\":true,\"enable_merge_whitelist\":true,\"merge_whitelist_usernames\":[\"$bot\",\"$person\"]}"
    want 201 "main's protection"
    made "main's protection: it changes by pull request alone, squashed, which you and HQ may merge"
fi

# token NAME SCOPE
token() {
    call GET "/users/$bot/tokens?limit=50"
    want 200 "a list of HQ's tokens"
    case $answer in
    *"\"name\":\"$1\""*)
        if [ -z "$fresh" ]; then
            found "HQ's $2 token"
            return
        fi
        call DELETE "/users/$bot/tokens/$1"
        want 204 "room for a new $2 token"
        ;;
    esac
    call POST "/users/$bot/tokens" "{\"name\":\"$1\",\"scopes\":[\"$2:repository\"],
        \"repositories\":[{\"owner\":\"$person\",\"name\":\"$name\"}]}"
    want 201 "HQ's $2 token"
    printf '%s\n' "$answer" | sed -n 's/.*"sha1":"\([^"]*\)".*/\1/p' | keep "$1-token"
    made "HQ's $2 token, for $repo alone"
}
token hq-read read
token hq-write write

# The server takes its files from there once its receiver is told so, and by which key.
signing=$(docker exec forgejo cut -d' ' -f1,2 /var/lib/gitea/keys/signing.pub)
receiver=/etc/severino-hq-edge
# tell FILE TEXT
tell() {
    if [ "$(cat "$1" 2>/dev/null)" = "$2" ]; then
        found "$1"
    elif [ -e "$1" ]; then
        echo "left   $1, which says something else. For these files it says: $2"
    else
        (umask 022 && echo "$2" >"$1")
        made "$1"
    fi
}
if [ -x /usr/local/sbin/severino-hq-edge-controller ]; then
    tell $receiver.allowed_signers "* namespaces=\"git\" $signing"
    tell $receiver.json "{\"repository\":\"https://$host/$repo\",\"folder\":\"$folder\"}"
else
    echo "left   $receiver.json: install HQ's receiver on this server, then run this again"
fi

# where FILE ELSE says where a secret is, or what to do where its file is gone.
where() { if [ -e "secrets/$1" ]; then echo "in $PWD/secrets/$1"; else echo "$2"; fi; }
gone="its file is gone: --new-tokens makes both tokens anew"
cat <<END

Give HQ:
  Address      https://$host
  Repository   $repo
  Folder       $folder
  Signing key  $signing
  Read token   $(where hq-read-token "$gone")
  Write token  $(where hq-write-token "$gone")

You sign in at https://$host as $person. The password is
$(where "$person-password" "where you put it").
END
