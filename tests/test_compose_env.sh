#!/bin/sh
# compose settings that two services must see alike (audit #95):  sh tests/test_compose_env.sh
set -eu
cd "$(dirname "$0")/.."
cfg=$(NODE_TOKEN=x CONNECT_MAX_STREAMS=4 docker compose -f compose.yaml --profile fetch --profile gen config --format json)
for s in connector node-info; do
  v=$(echo "$cfg" | python3 -c "import json,sys; print(json.load(sys.stdin)['services']['$s']['environment'].get('CONNECT_MAX_STREAMS'))")
  [ "$v" = 4 ] || { echo "FAIL: $s sees CONNECT_MAX_STREAMS=$v (set 4)"; exit 1; }
done
echo "COMPOSE ENV OK"
