#!/usr/bin/env bash
# The /ops console and log service. Requires the stack to be running.
#
# Talks to it through Caddy from a throwaway container on the frontend network,
# the way tests/test-webdav.sh talks to WebDAV, so the real Caddy -> ops path is
# exercised -- including that Caddy does not buffer the log stream, which the
# live-delivery assertions below would catch.
cd "$(dirname "$0")/.." || exit 1
# shellcheck source=lib.sh
. tests/lib.sh

# tr -d '\r': .env is CRLF -- see the Platform section of AGENTS.md.
TOKEN=$(grep -E '^OPS_TOKEN=' .env | cut -d= -f2- | tr -d '\r')
[ -n "$TOKEN" ] || bail "OPS_TOKEN is not set in .env"
BASE="http://caddy:80"

# Keep the token off the docker run argv, where `docker inspect` and host `ps`
# would show it. curl reads the header from a config file on stdin instead.
CURLRC=$(printf 'header = "Authorization: Bearer %s"\n' "$TOKEN")

# ops <curl-args...> -- authenticated curl inside the frontend network.
ops() {
  printf '%s' "$CURLRC" | docker run --rm -i --network irc-frontend-network \
    curlimages/curl:8.22.0 -s -K - "$@"
}
# anon <curl-args...> -- the same, with no token.
anon() {
  docker run --rm --network irc-frontend-network curlimages/curl:8.22.0 -s "$@"
}

echo "ops: authentication"

CODE=$(anon -o /dev/null -w '%{http_code}' "$BASE/ops/services")
assert_eq "$CODE" "401" "no token is rejected"

CODE=$(anon -o /dev/null -w '%{http_code}' -H 'Authorization: Bearer wrong' "$BASE/ops/services")
assert_eq "$CODE" "401" "a wrong token is rejected"

# Segment-bounded like /files and /luckperms: /opsx must not reach ops.
CODE=$(ops -o /dev/null -w '%{http_code}' "$BASE/opsx/services")
assert_in "$CODE" "301 302 307 308" "/opsx does not leak into the ops route"

echo "ops: service list"

# The expected list is written out here, NOT read from the allowlist file: a
# test that derives its expectation from the file it checks would pass however
# wrong the file is. Order is the allowlist's order. Matched with grep, not jq,
# because no other suite needs jq and Git Bash does not ship it; ops emits
# compact JSON with keys in a fixed order, which is what makes that sound.
EXPECTED='velocity:true lobby:true survival:true onboarding:true mchprs:false project-0:true project-1:true caddy:false cloudflared:false webdav:false luckperms-standalone:false luckperms-db:false luckperms-init:false volume_init:false backup:false'
LIST=$(ops "$BASE/ops/services")
SHAPE=$(printf '%s' "$LIST" | grep -oE '"name":"[^"]*","console":(true|false)' \
  | sed -E 's/"name":"([^"]*)","console":/\1:/' | tr '\n' ' ' | sed 's/ $//')
assert_eq "$SHAPE" "$EXPECTED" "lists exactly the allowlisted services with their console flags"

assert_contains "$LIST" '{"name":"webdav","console":false,"running":true}' "a running service reports running"
assert_contains "$LIST" '{"name":"volume_init","console":false,"running":false}' "an exited one-shot reports not running"
assert_contains "$LIST" '{"name":"backup","console":false,"running":false}' "a service with no container (backup, profile off) reports not running"

echo "ops: logs"

CODE=$(ops -o /dev/null -w '%{http_code}' "$BASE/ops/logs/not-a-service?tail=5")
assert_eq "$CODE" "404" "logs for an unlisted service are 404"

CODE=$(ops -o /dev/null -w '%{http_code}' "$BASE/ops/logs/backup?tail=5")
assert_eq "$CODE" "409" "logs for an allowlisted service with no container are 409, not 404"

CODE=$(ops -o /dev/null -w '%{http_code}' "$BASE/ops/logs/webdav?tail=lots")
assert_eq "$CODE" "400" "a non-numeric tail is 400"

# luckperms-init has exited, so its stream is the stored lines and then EOF.
# --max-time is only a guard against a stream that wrongly never ends.
HEADERS=$(ops -D - -o /dev/null --max-time 10 "$BASE/ops/logs/luckperms-init?tail=3")
assert_contains "$HEADERS" "text/event-stream" "the log stream is text/event-stream"
STREAM=$(ops -N --max-time 10 -w '\nexit=%{exitcode}' "$BASE/ops/logs/luckperms-init?tail=3")
assert_contains "$STREAM" "exit=0" "a stopped container's stream ends by itself"
EVENTS=$(printf '%s\n' "$STREAM" | grep -c '^data: ')
assert_eq "$EVENTS" "3" "tail=3 returns exactly the last 3 lines"
# Every event is one log line object: ISO 8601 UTC to the millisecond, a known
# stream, and text. Counting matches rather than testing one guards all three.
LINE_RE='^data: \{"timestamp":"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z","stream":"(stdout|stderr)","text":".*"\}$'
SHAPED=$(printf '%s\n' "$STREAM" | grep -cE "$LINE_RE")
assert_eq "$SHAPED" "3" "each event is a single data: field holding a log line object"
LAST=$(docker logs --tail 1 luckperms-init 2>&1 | tr -d '\r')
assert_contains "$STREAM" "$LAST" "the stream ends with the container's real last line"

# MCHPRS colours its log even without a TTY, and itzg's init helpers do too.
# The panel prints text raw, so escape codes must not reach it. json.dumps
# writes ESC as \u001b, so that is what a leak would look like.
STREAM=$(ops -N --max-time 10 "$BASE/ops/logs/mchprs?tail=20")
assert_contains "$STREAM" "Done!" "mchprs's log streams"
assert_not_contains "$STREAM" '\u001b' "terminal escape codes are stripped from log text"

echo "ops: console"

# console <service> <json-body> -- POST a raw body; prints body then the status.
console() {
  ops -X POST -H 'Content-Type: application/json' --data "$2" --max-time 15 \
    -w '\nstatus=%{http_code}' "$BASE/ops/console/$1"
}

OUT=$(console not-a-service '{"command":"list"}')
assert_contains "$OUT" "status=404" "console on an unlisted service is 404"
OUT=$(console mchprs '{"command":"list"}')
assert_contains "$OUT" "status=404" "console on a logs-only service (mchprs has no console) is 404"
OUT=$(console survival '{"command":"   "}')
assert_contains "$OUT" "status=400" "a blank command is 400"
OUT=$(console survival '{"command":')
assert_contains "$OUT" "status=400" "malformed JSON is 400"
OUT=$(console survival '{"command":42}')
assert_contains "$OUT" "status=400" "a non-string command is 400"
OUT=$(console survival '{"command":"list\nop someone"}')
assert_contains "$OUT" "status=400" "a command with a newline (two commands) is 400"

# Round trips, each with a command that server answers in a recognisable way.
# The reply text is the server's own, so it proves the command reached the
# console and the output came back -- not merely that ops answered 200.
for svc in lobby survival onboarding project-0 project-1; do
  OUT=$(console "$svc" '{"command":"list"}')
  assert_contains "$OUT" "status=200" "$svc: console command answers 200"
  assert_contains "$OUT" "players online" "$svc: list's reply comes back"
done
OUT=$(console velocity '{"command":"glist"}')
assert_contains "$OUT" "status=200" "velocity: console command answers 200"
assert_contains "$OUT" "currently connected to the proxy" "velocity: glist's reply comes back"
SHAPED=$(printf '%s\n' "$OUT" | head -1 | grep -cE '^\[\{"timestamp":"[0-9-]{10}T[0-9:]{8}\.[0-9]{3}Z","stream":"(stdout|stderr)","text":')
assert_eq "$SHAPED" "1" "console output is a JSON array of log line objects"

# A command and the log stream meet: a line the command causes shows up live
# on a stream opened before it. Also what proves the stream follows at all.
MARK="ops-live-$$-$RANDOM"
STREAM_OUT=$(mktemp)
ops -N --max-time 8 "$BASE/ops/logs/survival?tail=0" >"$STREAM_OUT" &
STREAM_PID=$!
sleep 2
console survival "{\"command\":\"say $MARK\"}" >/dev/null
wait "$STREAM_PID"
assert_contains "$(cat "$STREAM_OUT")" "$MARK" "a line logged after the stream opened arrives live"
rm -f "$STREAM_OUT"

# The socket proxy closes an idle follow after 10 minutes; ops resumes from the
# last line rather than ending the stream. Restarting the proxy cuts the
# upstream the same way without the wait. After the resume, a new line must
# arrive, and the line sent before the cut must not be sent twice. tail=10, not 1:
# mc-server-runner logs its own websocket open/close lines after each command.
MARK="ops-resume-$$-$RANDOM"
console survival "{\"command\":\"say $MARK-before\"}" >/dev/null
STREAM_OUT=$(mktemp)
ops -N --max-time 25 "$BASE/ops/logs/survival?tail=10" >"$STREAM_OUT" &
STREAM_PID=$!
sleep 3
docker compose restart docker-proxy >/dev/null 2>&1
sleep 5
console survival "{\"command\":\"say $MARK-after\"}" >/dev/null
wait "$STREAM_PID"
assert_contains "$(cat "$STREAM_OUT")" "$MARK-after" "a stream cut upstream resumes and keeps delivering"
assert_eq "$(grep -c "$MARK-before" "$STREAM_OUT")" "1" "lines sent before the cut are not repeated after it"
rm -f "$STREAM_OUT"

# Stopping a server to get the 409. Restarted on exit even if the suite dies,
# so a failed run cannot leave project-1 down.
_prior_exit_trap=$(trap -p EXIT)
_prior_exit_trap=${_prior_exit_trap#trap -- \'}
_prior_exit_trap=${_prior_exit_trap%\' EXIT}
trap "docker compose start project-1 >/dev/null 2>&1; ${_prior_exit_trap}" EXIT
docker compose stop project-1 >/dev/null 2>&1
OUT=$(console project-1 '{"command":"list"}')
assert_contains "$OUT" "status=409" "console on a stopped server is 409"
# Wait for it to be healthy again, so a run straight after this one does not
# find project-1 still booting and read its 502 as a failure.
docker compose up -d --wait --wait-timeout 300 project-1 >/dev/null 2>&1

finish
