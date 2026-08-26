#!/usr/bin/env bash
# End-to-end check of a running ChatDSH stack.
#
#   ./scripts/smoke-test.sh                     # local, http://localhost:8080
#   BASE_URL=https://chat.example.com ./scripts/smoke-test.sh
#
# Creates two throwaway accounts (smoke-alice, smoke-bob), exercises the whole
# path, and deletes them again unless KEEP=1.

set -uo pipefail

BASE_URL="${BASE_URL:-http://localhost:8080}"
ADMIN_USER="${ADMIN_USER:-admin}"
ADMIN_PASSWORD="${ADMIN_PASSWORD:-}"
ALICE=smoke-alice
BOB=smoke-bob
ALICE_PW='alice-pw-9134'
BOB_PW='bob-pw-2277'
KEEP="${KEEP:-0}"

# The idle window Sablier is configured with; step 8 waits this out.
SESSION_DURATION="${SESSION_DURATION:-2m}"

TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT

pass=0; fail=0
ok()   { printf '  \033[32mPASS\033[0m  %s\n' "$1"; pass=$((pass+1)); }
bad()  { printf '  \033[31mFAIL\033[0m  %s\n' "$1"; fail=$((fail+1)); }
step() { printf '\n\033[1m%s\033[0m\n' "$1"; }
note() { printf '        %s\n' "$1"; }

if [ -z "$ADMIN_PASSWORD" ] && [ -f .env ]; then
    ADMIN_PASSWORD=$(grep -E '^ADMIN_PASSWORD=' .env | cut -d= -f2-)
    ADMIN_USER=$(grep -E '^ADMIN_USER=' .env | cut -d= -f2- || echo admin)
fi
if [ -z "$ADMIN_PASSWORD" ]; then
    echo "Set ADMIN_PASSWORD (or put it in .env)." >&2
    exit 2
fi

# curl helpers -------------------------------------------------------------
# Some networks push an http_proxy into every shell; loopback must not go
# through it. Override CURL_OPTS if you are testing a remote host that does
# need the proxy.
CURL_OPTS=${CURL_OPTS:---noproxy localhost,127.0.0.1}
login() {  # login <cookiejar> <user> <pass> -> 0 when a session cookie was set
    local jar=$1 user=$2 pw=$3
    curl -sS $CURL_OPTS -c "$jar" -o /dev/null \
        -d "username=$user" -d "password=$pw" -d "next=/" \
        "$BASE_URL/login" >/dev/null 2>&1
    grep -q chatdsh_session "$jar" 2>/dev/null
}
code() { curl -sS $CURL_OPTS -o "${2:-/dev/null}" -w '%{http_code}' "${@:3}" "$1"; }

wait_status() {  # wait_status <container> <status> <seconds>
    local c=$1 want=$2 secs=$3 i
    for ((i = 0; i < secs; i++)); do
        [ "$(docker inspect -f '{{.State.Status}}' "$c" 2>/dev/null)" = "$want" ] && return 0
        sleep 1
    done
    return 1
}

duration_seconds() {  # "2m" -> 120
    local d=$1
    case "$d" in
        *m) echo $(( ${d%m} * 60 )) ;;
        *s) echo "${d%s}" ;;
        *)  echo "$d" ;;
    esac
}

echo "ChatDSH smoke test against $BASE_URL"

# Preflight: dsh watches its profile directory, and because workspaces run as
# uid 1000 without user namespaces, every one of them draws on the *host's*
# per-uid inotify budget — shared with whatever else runs as that uid, which on
# a developer machine means editors holding tens of thousands of watches.
# Exhausting either ceiling makes a workspace die at startup with ENOSPC, which
# looks nothing like a limit problem in the logs.
inotify_report() {
    [ -r /proc/sys/fs/inotify/max_user_watches ] || return 0
    local wlimit ilimit winuse iinuse
    wlimit=$(cat /proc/sys/fs/inotify/max_user_watches)
    ilimit=$(cat /proc/sys/fs/inotify/max_user_instances)
    iinuse=$(find /proc/*/fd -lname 'anon_inode:inotify' 2>/dev/null | wc -l)
    # A subshell without pipefail: reading /proc/*/fdinfo/* always hits a few
    # entries that vanish or refuse access, and that must not count as failure.
    winuse=$(set +o pipefail; cat /proc/*/fdinfo/* 2>/dev/null | grep -c '^inotify')

    if [ "$winuse" -gt $(( wlimit * 9 / 10 )) ]; then
        printf '\n  \033[33mNOTE\033[0m  inotify watches: ~%s of %s already in use.\n' "$winuse" "$wlimit"
        note "Workspaces will die at startup with ENOSPC. Raise the ceiling:"
        note "  sudo sysctl -w fs.inotify.max_user_watches=524288"
        note "On a dev machine the holders are usually editors, not this stack:"
        for pid in /proc/[0-9]*; do
            c=$(cat "$pid"/fdinfo/* 2>/dev/null | grep -c '^inotify')
            [ "${c:-0}" -gt 2000 ] 2>/dev/null && note "  $c  $(tr -d '\0' < "$pid"/comm 2>/dev/null)"
        done | sort -rn -k1 | head -3
    fi
    if [ "$iinuse" -gt $(( ilimit * 9 / 10 )) ]; then
        printf '\n  \033[33mNOTE\033[0m  inotify instances: ~%s of %s already in use.\n' "$iinuse" "$ilimit"
        note "  sudo sysctl -w fs.inotify.max_user_instances=1024"
    fi
}
inotify_report

# 1 ------------------------------------------------------------------------
step "1. Unauthenticated requests are turned away"
c=$(code "$BASE_URL/" "$TMP/anon.html" -L)
if grep -qi 'sign in' "$TMP/anon.html"; then
    ok "GET / redirects an anonymous visitor to the login page"
else
    bad "GET / did not land on the login page (http $c)"
fi

# 2 ------------------------------------------------------------------------
step "2. Admin can sign in"
if login "$TMP/admin.jar" "$ADMIN_USER" "$ADMIN_PASSWORD"; then
    ok "admin login sets a session cookie"
else
    bad "admin login failed — cannot continue"; echo; exit 1
fi
c=$(code "$BASE_URL/admin" "$TMP/admin.html" -b "$TMP/admin.jar")
[ "$c" = "200" ] && ok "/admin returns 200 for an admin" || bad "/admin returned $c"

if login "$TMP/bad.jar" "$ADMIN_USER" "definitely-not-the-password"; then
    bad "a wrong password still produced a session"
else
    ok "a wrong password is rejected"
fi

# 3 ------------------------------------------------------------------------
step "3. Admin provisions two accounts from the UI"
for u in "$ALICE:$ALICE_PW" "$BOB:$BOB_PW"; do
    name=${u%%:*}; pw=${u#*:}
    docker rm -f "dsh-$name" >/dev/null 2>&1
    c=$(code "$BASE_URL/admin/users" "$TMP/create-$name.html" \
        -b "$TMP/admin.jar" -d "username=$name" -d "password=$pw" -L)
    if docker inspect "dsh-$name" >/dev/null 2>&1; then
        ok "created $name (container dsh-$name exists)"
    else
        bad "creating $name did not produce a container (http $c)"
        sed -n 's/.*class="error"[^>]*>\([^<]*\).*/        server said: \1/p' "$TMP/create-$name.html"
    fi
done

st=$(docker inspect -f '{{.State.Status}}' "dsh-$ALICE" 2>/dev/null)
[ "$st" = "created" ] && ok "container starts out stopped (scale-to-zero)" \
                      || note "container status is '$st' (expected 'created')"

# 4 ------------------------------------------------------------------------
step "4. A user reaches their own dsh Web UI"
if login "$TMP/alice.jar" "$ALICE" "$ALICE_PW"; then
    ok "$ALICE can sign in"
else
    bad "$ALICE cannot sign in"
fi

# Sablier answers the first request with a waiting page, so poll until the
# real UI comes through.
got_ui=0
for i in $(seq 1 60); do
    curl -sS $CURL_OPTS -b "$TMP/alice.jar" -o "$TMP/alice.html" "$BASE_URL/" >/dev/null 2>&1
    if grep -q '__ModuleLoader__' "$TMP/alice.html"; then got_ui=1; break; fi
    sleep 2
done
if [ "$got_ui" = 1 ]; then
    ok "$ALICE gets the real dsh Web UI (found its module loader bootstrap)"
else
    bad "never received the dsh UI; last body head:"
    head -c 300 "$TMP/alice.html" | sed 's/^/        /'
fi
wait_status "dsh-$ALICE" running 10 && ok "Sablier started dsh-$ALICE on demand" \
                                    || bad "dsh-$ALICE is not running"

# 5 ------------------------------------------------------------------------
step "5. Users cannot see each other's data"
docker exec "dsh-$ALICE" sh -c 'touch /workspace/hello-from-alice' >/dev/null 2>&1 \
    && ok "wrote /workspace/hello-from-alice in $ALICE's container" \
    || bad "could not write into $ALICE's workspace"

# Read bob's volume without starting his container.
bob_ls=$(docker run --rm -v "dsh-ws-$BOB:/w" --entrypoint sh "${DSH_IMAGE:-chatdsh/dsh:0.1.1-rc.2}" \
         -c 'ls /w' 2>/dev/null)
if echo "$bob_ls" | grep -q hello-from-alice; then
    bad "$BOB's workspace contains $ALICE's file"
else
    ok "$BOB's workspace does not contain $ALICE's file"
fi

# 6 ------------------------------------------------------------------------
step "6. A forged Remote-User header does not grant access"
c=$(code "$BASE_URL/" "$TMP/forged.html" -H "Remote-User: $ALICE" -L)
if grep -qi 'sign in' "$TMP/forged.html"; then
    ok "Remote-User sent by a client is stripped; still redirected to login"
else
    bad "a forged Remote-User header got past authentication (http $c)"
fi

# 7 ------------------------------------------------------------------------
step "7. A normal user cannot reach the admin panel"
c=$(code "$BASE_URL/admin" /dev/null -b "$TMP/alice.jar")
[ "$c" = "403" ] && ok "/admin returns 403 for a non-admin" \
                 || bad "/admin returned $c for a non-admin (expected 403)"

# 8 ------------------------------------------------------------------------
step "8. Idle workspaces stop, and their data survives"
secs=$(duration_seconds "$SESSION_DURATION")
note "waiting $((secs + 30))s for Sablier to stop dsh-$ALICE (session_duration=$SESSION_DURATION)"
if wait_status "dsh-$ALICE" exited $((secs + 30)); then
    ok "dsh-$ALICE stopped after being idle"
else
    bad "dsh-$ALICE was still running after $((secs + 30))s"
fi

got_ui=0
for i in $(seq 1 60); do
    curl -sS $CURL_OPTS -b "$TMP/alice.jar" -o "$TMP/alice2.html" "$BASE_URL/" >/dev/null 2>&1
    if grep -q '__ModuleLoader__' "$TMP/alice2.html"; then got_ui=1; break; fi
    sleep 2
done
[ "$got_ui" = 1 ] && ok "the workspace comes back on the next request" \
                  || bad "the workspace did not come back"

if docker exec "dsh-$ALICE" sh -c 'test -f /workspace/hello-from-alice' >/dev/null 2>&1; then
    ok "/workspace/hello-from-alice survived the stop/start cycle"
else
    bad "the file did not survive the stop/start cycle"
fi

# 9 ------------------------------------------------------------------------
step "9. Nothing but Caddy is exposed to the host"
leaky=$(docker ps --format '{{.Names}}\t{{.Ports}}' \
    | grep -E '^(dsh-|chatdsh-hub|chatdsh-sablier)' | grep -E '0\.0\.0\.0|:::' || true)
if [ -z "$leaky" ]; then
    ok "no user container, hub or sablier publishes a host port"
else
    bad "these containers publish ports:"; echo "$leaky" | sed 's/^/        /'
fi

# 10 -----------------------------------------------------------------------
step "10. Backup and restore round-trip"
if ./scripts/backup.sh "$ALICE" >/dev/null 2>&1; then
    tgz=$(ls -t "backups/$ALICE"-*.tgz 2>/dev/null | head -1)
    docker exec "dsh-$ALICE" sh -c 'rm -f /workspace/hello-from-alice' >/dev/null 2>&1
    if ./scripts/restore.sh "$ALICE" "$tgz" >/dev/null 2>&1 \
       && docker start "dsh-$ALICE" >/dev/null 2>&1 \
       && sleep 3 \
       && docker exec "dsh-$ALICE" sh -c 'test -f /workspace/hello-from-alice' >/dev/null 2>&1; then
        ok "backup + restore brought the file back"
    else
        bad "restore did not bring the file back"
    fi
else
    bad "backup script failed"
fi

# 11 -----------------------------------------------------------------------
# Regression guard: an account provisioned *while a provider key is configured*
# gets a seeded settings.yaml, and seeding must not break the volume. Getting
# this wrong leaves dsh dying with EACCES on its own profile directory, which
# steps 1-10 never see because they run with no key set.
step "11. Provisioning with a provider key configured"
if grep -q 'name="clear_' "$TMP/admin.html"; then
    note "a provider key is already configured; steps 3-4 already covered seeding"
else
    KEYUSER=smoke-keyed
    docker rm -f "dsh-$KEYUSER" >/dev/null 2>&1
    code "$BASE_URL/admin/credentials" /dev/null -b "$TMP/admin.jar" \
        -d "key_deepseek=sk-smoke-test-placeholder" -L >/dev/null
    code "$BASE_URL/admin/users" /dev/null -b "$TMP/admin.jar" \
        -d "username=$KEYUSER" -d "password=keyed-pw-4412" -L >/dev/null

    seeded=$(docker run --rm -v "dsh-home-$KEYUSER:/d" --entrypoint sh \
             "${DSH_IMAGE:-chatdsh/dsh:0.1.1-rc.2}" -c 'cat /d/settings.yaml 2>/dev/null')
    echo "$seeded" | grep -q 'apiKeyEnv: DSH_KEY_DEEPSEEK' \
        && ok "settings.yaml was seeded with the credential reference" \
        || bad "settings.yaml was not seeded"

    docker inspect "dsh-$KEYUSER" --format '{{json .Config.Env}}' 2>/dev/null \
        | grep -q 'DSH_KEY_DEEPSEEK=sk-smoke-test-placeholder' \
        && ok "the key reached the container as an environment variable" \
        || bad "the key was not injected into the container"

    if login "$TMP/keyed.jar" "$KEYUSER" "keyed-pw-4412"; then
        got_ui=0
        for i in $(seq 1 45); do
            curl -sS $CURL_OPTS -b "$TMP/keyed.jar" -o "$TMP/keyed.html" "$BASE_URL/" >/dev/null 2>&1
            if grep -q '__ModuleLoader__' "$TMP/keyed.html"; then got_ui=1; break; fi
            sleep 2
        done
        [ "$got_ui" = 1 ] && ok "the seeded workspace boots and serves the UI" \
                          || bad "the seeded workspace never served the UI (dsh log below)"
        [ "$got_ui" = 1 ] || docker logs "dsh-$KEYUSER" 2>&1 | tail -5 | sed 's/^/        /'
    else
        bad "$KEYUSER cannot sign in"
    fi

    # Put the key back the way it was found.
    code "$BASE_URL/admin/credentials" /dev/null -b "$TMP/admin.jar" -d "clear_deepseek=1" -L >/dev/null
    code "$BASE_URL/admin/users/$KEYUSER/delete" /dev/null -b "$TMP/admin.jar" -d purge=1 -L >/dev/null
fi

# 12 -----------------------------------------------------------------------
# The proxy path is not the only path: without per-user networks any agent
# could curl another user's dsh directly, and dsh has no authentication and
# executes code. Step 5 does not catch this — it only checks the volumes.
step "12. A user's agent cannot reach anything but its own workspace"
docker start "dsh-$ALICE" "dsh-$BOB" >/dev/null 2>&1
sleep 8

probe() {  # probe <url> <label>
    docker exec "dsh-$BOB" sh -c \
        "curl -s --noproxy '*' -o /dev/null -w '%{http_code}' --max-time 6 $1" 2>/dev/null
}

rc=$(probe "http://dsh-$ALICE:3080/")
[ "$rc" = "000" ] || [ -z "$rc" ] \
    && ok "$BOB's agent cannot reach $ALICE's dsh (no route)" \
    || bad "$BOB's agent reached $ALICE's dsh directly: HTTP $rc"

rc=$(probe "http://hub:8000/login")
[ "$rc" = "000" ] || [ -z "$rc" ] \
    && ok "$BOB's agent cannot reach the hub" \
    || bad "$BOB's agent reached the hub: HTTP $rc"

rc=$(probe "http://sablier:10000/api/strategies/dynamic?names=dsh-$ALICE")
[ "$rc" = "000" ] || [ -z "$rc" ] \
    && ok "$BOB's agent cannot reach the Sablier control API" \
    || bad "$BOB's agent reached Sablier: HTTP $rc"

# Outbound internet must still work — the agent has to reach the model API.
rc=$(docker exec "dsh-$BOB" sh -c 'curl -s -o /dev/null -w "%{http_code}" --max-time 12 https://api.deepseek.com/' 2>/dev/null)
[ -n "$rc" ] && [ "$rc" != "000" ] \
    && ok "outbound internet still works from a workspace (HTTP $rc)" \
    || note "outbound check inconclusive (HTTP ${rc:-none}) — offline or proxied network"

# cleanup ------------------------------------------------------------------
if [ "$KEEP" != "1" ]; then
    step "Cleaning up test accounts"
    for name in "$ALICE" "$BOB"; do
        curl -sS $CURL_OPTS -o /dev/null -b "$TMP/admin.jar" \
            -d purge=1 "$BASE_URL/admin/users/$name/delete" || true
    done
    note "removed $ALICE and $BOB (KEEP=1 to keep them)"
fi

printf '\n\033[1m%d passed, %d failed\033[0m\n' "$pass" "$fail"
[ "$fail" -eq 0 ]
