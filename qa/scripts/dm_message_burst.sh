#!/usr/bin/env bash
# Sends 31 messages through the app's JSON API as the apimsgrate persona and hands the step what the app said.
#
# Usage: dm_message_burst.sh
#
# The limit is 30 messages from one user inside 60 seconds. No single request reaches it, and the messages that
# use it up have to be sent inside the window, so the seed cannot leave them behind. This signs the persona in
# with the Basic credential bin/qa-seed.py printed (QA_SEED_DM_APIMSGRATE_BASIC), sends 31 messages one after the
# other to its conversation (QA_SEED_DM_APIMSGRATE_CID) and prints one JSON object: how many were accepted, and
# the status and message the 31st answered with. It never prints the credential or the token.
set -euo pipefail

base="${QA_BASE_URL%/}"
conversation="$QA_SEED_DM_APIMSGRATE_CID"
total=31

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

token="$(curl -fsS -X POST "$base/api/tokens" \
  -H "Authorization: Basic $QA_SEED_DM_APIMSGRATE_BASIC" | jq -r '.token // empty')"
if [ -z "$token" ]; then
  printf 'dm_message_burst.sh: the persona got no token\n' >&2
  exit 1
fi

accepted=0
status=0
for number in $(seq 1 "$total"); do
  body="$(jq -n --arg body "$QA_TAG burst $number" '{body: $body}')"
  status="$(curl -sS -o "$work/reply.json" -w '%{http_code}' -X POST \
    "$base/api/conversations/$conversation/messages" \
    -H "Authorization: Bearer $token" -H 'Content-Type: application/json' \
    --data "$body")"
  if [ "$status" = 201 ]; then
    accepted=$((accepted + 1))
  fi
done

message="$(jq -r '.message // ""' "$work/reply.json")"
jq -nc --argjson accepted "$accepted" --argjson status "$status" --arg message "$message" \
  '{accepted: $accepted, refused_status: $status, refused_message: $message}'
