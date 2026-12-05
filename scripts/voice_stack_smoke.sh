#!/usr/bin/env bash
# Copyright 2026 Praxova
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Phase 7.5 — Voice stack smoke check.
#
# Confirms the four moving parts can talk to each other end-to-end:
#   1. The native voice-shim is reachable from the host
#   2. Each Unmute container is healthy per its docker healthcheck
#   3. The Unmute backend can reach the shim FROM INSIDE the
#      container via host.docker.internal — this is the load-bearing
#      Linux Docker networking check (extra_hosts:host-gateway).
#
# Run this AFTER:
#   docker compose -f docker-compose.unmute.yml up -d
#   agora voice-shim &  # in another terminal
#
# Exits 0 with a one-line summary on success; nonzero with a labelled
# failure on the first miss.

set -u

COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.unmute.yml}"
SHIM_URL="${AGORA_SHIM_URL:-http://localhost:8002}"
BACKEND_PORT="${AGORA_UNMUTE_BACKEND_PORT:-8000}"

red()   { printf '\033[31m%s\033[0m\n' "$1" >&2; }
green() { printf '\033[32m%s\033[0m\n' "$1"; }

fail() {
    red "FAIL: $1"
    exit 1
}

# ----- 1. Shim reachable from host -----------------------------------
printf 'Checking voice-shim at %s/healthz ... ' "$SHIM_URL"
if curl -fsS -m 5 "${SHIM_URL}/healthz" > /dev/null; then
    green "ok"
else
    echo
    fail "shim unreachable at ${SHIM_URL}/healthz — start it with 'agora voice-shim'"
fi

# ----- 2. Each service's port is actually open inside its container --
#
# We probe the port directly via `docker exec` rather than trusting
# Docker's healthcheck verdict. Healthchecks have proven flaky across
# recreates (state pinned to unhealthy even when the service is fine);
# the smoke script is the authoritative readiness signal per the
# depends_on choice in docker-compose.unmute.yml.
#
# Probe uses bash + /dev/tcp. bash is present in all three images;
# python3 is only on PATH under uv-run wrapping, which our `exec`
# doesn't get. The /dev/tcp redirect is a bash builtin and exits
# 0 on successful TCP connect, non-zero on failure.
probe_in() {
    local svc="$1"
    local port="$2"
    docker compose -f "$COMPOSE_FILE" exec -T "$svc" \
        bash -c "</dev/tcp/127.0.0.1/$port" 2>/dev/null
}

for entry in "kyutai-stt:8080" "kyutai-tts:8080" "unmute-backend:80"; do
    svc="${entry%%:*}"
    port="${entry##*:}"
    printf 'Probing %s:%s ... ' "$svc" "$port"
    if probe_in "$svc" "$port"; then
        green "open"
    else
        echo
        fail "$svc port $port not reachable inside container. Check with: docker compose -f $COMPOSE_FILE logs $svc"
    fi
done

# ----- 3. Unmute backend → shim, via host.docker.internal ------------
# This is the one check that catches a missing extra_hosts entry on
# Linux Docker. If the shim is up on the host but the backend can't
# resolve host.docker.internal, voice flows will silently fail.
printf 'Checking backend → shim reachability (host.docker.internal) ... '
if docker compose -f "$COMPOSE_FILE" exec -T unmute-backend \
    curl -fsS -m 5 http://host.docker.internal:8002/healthz > /dev/null 2>&1; then
    green "ok"
else
    echo
    fail "backend container cannot reach the shim at host.docker.internal:8002 — check the 'extra_hosts: host-gateway' entry in docker-compose.unmute.yml"
fi

# ----- 4. Backend HTTP port exposed on host --------------------------
printf 'Checking backend HTTP port %s on host ... ' "$BACKEND_PORT"
if curl -fsS -m 5 -o /dev/null "http://localhost:${BACKEND_PORT}" 2>/dev/null \
    || nc -z -w 5 localhost "$BACKEND_PORT" 2>/dev/null; then
    green "ok"
else
    echo
    fail "backend port $BACKEND_PORT not reachable on host (expose mismatch or container still starting)"
fi

green "Voice stack smoke passed."
