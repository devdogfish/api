#!/bin/bash
# The new images against an empty database: it migrates, the API answers for this commit
# through the edge, and Whisper's code loads. Gets the images in ops.toml's order.
set -euo pipefail
api=$1 whisper=$2 edge=$3 run=girke-smoke-$$
trap 'docker rm -fv "$run-db" "$run-api" "$run-edge" >/dev/null 2>&1; docker network rm "$run" >/dev/null 2>&1' EXIT
docker network create "$run" >/dev/null
docker run -d --name "$run-db" --network "$run" -e POSTGRES_USER=smoke -e POSTGRES_PASSWORD=smoke -e POSTGRES_DB=smoke postgres:16-alpine >/dev/null
for _ in $(seq 60); do docker exec "$run-db" pg_isready -q -h 127.0.0.1 -U smoke && break; sleep 1; done
url="postgres://smoke:smoke@$run-db:5432/smoke"
tools() { docker run --rm --network "$run" -e DATABASE_URL="$url" "$api" "$@"; }
if tools bun run db:migrations-pending >/dev/null 2>&1; then echo "an empty database counts as migrated"; exit 1; fi
tools bun run db:restore-point
tools bun run db:migrate
tools bun run db:migrations-pending
docker run -d --name "$run-api" --network "$run" --network-alias girke-api -e DATABASE_URL="$url" -e APP_VERSION="$OPS_REVISION" "$api" >/dev/null
docker run -d --name "$run-edge" --network "$run" "$edge" >/dev/null
ask() { docker exec "$run-edge" wget -qO- -T 3 "http://127.0.0.1:8080$1" 2>/dev/null; }
for _ in $(seq 30); do said=$(ask /version) && break; sleep 1; done
[ "${said:-}" = "{\"version\":\"$OPS_REVISION\"}" ] || { docker logs "$run-api"; echo "the API says ${said:-nothing}, not $OPS_REVISION"; exit 1; }
ask /health | grep -q '"ok":true'
docker run --rm --network none --entrypoint python "$whisper" -c 'import app'
echo "smoke passed"
