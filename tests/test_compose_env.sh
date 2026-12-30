#!/bin/sh
# compose settings that two services must see alike (audit #95):  sh tests/test_compose_env.sh
set -eu
cd "$(dirname "$0")/.."
cfg=$(NODE_TOKEN=x CONNECT_MAX_STREAMS=4 docker compose -f compose.yaml --profile fetch --profile gen config --format json)
for s in connector node-info; do
  v=$(echo "$cfg" | python3 -c "import json,sys; print(json.load(sys.stdin)['services']['$s']['environment'].get('CONNECT_MAX_STREAMS'))")
  [ "$v" = 4 ] || { echo "FAIL: $s sees CONNECT_MAX_STREAMS=$v (set 4)"; exit 1; }
done
# tts engines: both default ones without a setting (also with the .env.example a new install copies), a set value stays
engines() { env -u TTS_ENGINES NODE_TOKEN=x "$@" docker compose --env-file .env.example -f compose.yaml config --format json \
  | python3 -c "import json,sys; print(json.load(sys.stdin)['services']['tts']['environment']['TTS_ENGINES'])"; }
v=$(engines); [ "$v" = holos,liltts ] || { echo "FAIL: default TTS_ENGINES=$v"; exit 1; }
v=$(engines TTS_ENGINES=holos); [ "$v" = holos ] || { echo "FAIL: a set TTS_ENGINES=holos became $v"; exit 1; }
echo "COMPOSE ENV OK"
