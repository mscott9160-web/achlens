#!/usr/bin/env bash
# Builds the image and checks the locked-down HTTP behavior from outside the container.
set -euo pipefail
cd "$(dirname "$0")/.."
IMAGE=achlens:smoke
TOKEN="$(openssl rand -hex 32)"
NAME="achlens-smoke-$$"
docker build -t "$IMAGE" .

if docker run --rm "$IMAGE" >/tmp/achlens-notoken.log 2>&1; then
  echo "SMOKE FAIL: container started without a token"; exit 1
fi
grep -q "without authentication" /tmp/achlens-notoken.log || { cat /tmp/achlens-notoken.log; exit 1; }

docker run -d --name "$NAME" -p 127.0.0.1:18000:8000 -e ACHLENS_HTTP_TOKENS="ci:${TOKEN}" "$IMAGE" >/dev/null
trap 'docker logs "$NAME" | tail -40; docker rm -f "$NAME" >/dev/null' EXIT
for _ in $(seq 1 30); do curl -sf http://127.0.0.1:18000/healthz >/dev/null && break; sleep 1; done

[ "$(docker exec "$NAME" id -u)" != "0" ] || { echo "SMOKE FAIL: runs as root"; exit 1; }
PING='{"jsonrpc":"2.0","id":1,"method":"ping"}'
H=(-H 'content-type: application/json' -H 'accept: application/json, text/event-stream')
code=$(curl -s -o /dev/null -w '%{http_code}' "${H[@]}" -d "$PING" http://127.0.0.1:18000/mcp)
[ "$code" = "401" ] || { echo "SMOKE FAIL: no token gave $code"; exit 1; }
code=$(curl -s -o /dev/null -w '%{http_code}' "${H[@]}" -H "authorization: Bearer ${TOKEN}" -d "$PING" http://127.0.0.1:18000/mcp)
[ "$code" = "200" ] || { echo "SMOKE FAIL: token gave $code"; exit 1; }
curl -sf -H "authorization: Bearer ${TOKEN}" http://127.0.0.1:18000/metrics | grep -q 'client="ci"' \
  || { echo "SMOKE FAIL: metrics"; exit 1; }
echo "DOCKER_SMOKE_OK"
