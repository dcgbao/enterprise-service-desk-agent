#!/usr/bin/env bash
set -euo pipefail

image=${1:?Pass the local backend image tag to test}
container=$(docker run --detach --pull never --platform linux/amd64 --publish 127.0.0.1::8000 \
  --env DATABASE_URL=postgresql://desk_runtime:fixture@db.invalid/desk "$image")
trap 'docker rm --force "$container" >/dev/null' EXIT

health_url="http://$(docker port "$container" 8000/tcp)/api/health/live"
sentinel=t02-synthetic-query-sentinel
for attempt in {1..30}; do
  if curl --noproxy '*' --fail --silent --max-time 2 "$health_url?probe=$sentinel" >/dev/null; then
    logs=$(docker logs "$container" 2>&1)
    if [[ "$logs" != *"Application startup complete."* ]]; then
      printf '%s\n' "Expected Uvicorn startup logging from the runtime image." >&2
      exit 1
    fi
    if [[ "$logs" == *"$sentinel"* || "$logs" == *"GET /api/health/live"* ]]; then
      printf '%s\n' "The runtime image logged the health request or its synthetic query." >&2
      exit 1
    fi
    printf '%s\n' "Runtime logging check passed."
    exit 0
  fi
  sleep 1
done

printf '%s\n' "The runtime image did not return a successful liveness response." >&2
exit 1
