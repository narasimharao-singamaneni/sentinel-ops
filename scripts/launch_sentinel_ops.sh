#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STATE_DIR="/tmp/sentinel-ops"
PY="$ROOT/.venv/bin/python"
READY_TIMEOUT=30

if [ ! -x "$PY" ]; then
  echo "error: $PY not found — run 'uv sync --all-packages' from $ROOT first" >&2
  exit 1
fi
mkdir -p "$STATE_DIR"

# v4 D1 — the shared control-plane secret for the launch. Generated per
# launch unless the caller already set SENTINEL_CONTROL_TOKEN (an explicit
# value wins). Exported so all three children inherit it: sentinel reads it
# via its SENTINEL_ settings prefix, person-api and openwindow read the env
# var directly. Inheritance keeps the token OUT of every child's command
# line (ps) and out of the logs — it is never echoed anywhere.
if [ -z "${SENTINEL_CONTROL_TOKEN:-}" ]; then
  SENTINEL_CONTROL_TOKEN="$("$PY" -c 'import secrets; print(secrets.token_urlsafe(32))')"
fi
export SENTINEL_CONTROL_TOKEN

# v3 local-runtime: apply openwindow's migrations BEFORE any service starts, so
# a fresh checkout with no database boots to a working dashboard instead of
# 500s. Idempotent — a no-op ("No migrations to apply") when already migrated.
# Runs with the launcher's environment, so caller overrides (DJANGO_DB,
# DJANGO_DB_URL, ...) reach it exactly as they reach the runserver below. A
# migrate error aborts the launch with a clear message.
echo "openwindow: applying migrations (manage.py migrate --noinput)..."
if ! (cd "$ROOT/apps/openwindow" && "$PY" manage.py migrate --noinput); then
  echo "error: openwindow migrations failed — launch aborted; fix the error above and re-run" >&2
  exit 1
fi

port_in_use() {
  (echo > "/dev/tcp/127.0.0.1/$1") 2>/dev/null
}

# sentinel-ops-v9 (m30) — services THIS run started (a pidfile was written
# for them). Readiness or holder-check failures roll back exactly these —
# never a pre-existing service whose occupied port we verified and kept.
RUN_STARTED=()

rollback_run() {
  local i name pidfile pid waited
  for (( i=${#RUN_STARTED[@]}-1; i>=0; i-- )); do
    name="${RUN_STARTED[$i]}"
    pidfile="$STATE_DIR/$name.pid"
    [ -f "$pidfile" ] || continue
    pid="$(cat "$pidfile" 2>/dev/null || true)"
    if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
      kill "$pid" 2>/dev/null || true
      waited=0
      while kill -0 "$pid" 2>/dev/null && [ "$waited" -lt 50 ]; do
        sleep 0.1
        waited=$((waited + 1))
      done
      if kill -0 "$pid" 2>/dev/null; then
        kill -9 "$pid" 2>/dev/null || true
      fi
      echo "rollback: stopped $name (pid $pid)"
    fi
    rm -f "$pidfile"
  done
  RUN_STARTED=()
}

abort_launch() {
  echo "error: $*" >&2
  rollback_run
  exit 1
}

# v10/M5 (sentinel-ops-v10 D5) — a signal during the launch sequence must
# not orphan half-started services: roll back exactly what THIS run started
# (pidfiles are recorded BEFORE each readiness wait, :120-128) and exit
# non-zero, so the stack-running banner is never reached. trap - first: a
# second signal must not re-enter rollback mid-teardown. Bash 3.2-
# compatible: plain trap/trap -, no bash-4 constructs in the handler; a
# signal arriving during the foreground curl/sleep readiness polls is
# deferred by bash until the command returns (~2s worst case — acceptable).
on_launch_signal() {
  trap - INT TERM
  echo "launcher: received signal — rolling back services started by this run" >&2
  rollback_run
  exit 1
}
trap on_launch_signal INT TERM

# v9 (m30) — an occupied port is only claimed when the holder answers THIS
# service's expected health endpoint. Where the payload declares an
# identity (openwindow's health carries "service": "openwindow"), a
# different identity is a fault; person-api and sentinel carry no service
# key, so the 200 itself is the strongest signal they offer.
holder_answers_health() {
  local health="$1" expect_service="$2"
  local body
  body="$(curl -sf -m 2 "$health" 2>/dev/null)" || return 1
  if printf '%s' "$body" | grep -q '"service"'; then
    printf '%s' "$body" | grep -q "\"service\"[[:space:]]*:[[:space:]]*\"${expect_service}\"" || return 1
  fi
  return 0
}

wait_ready() {
  local name="$1" url="$2"
  local deadline=$(( $(date +%s) + READY_TIMEOUT ))
  while [ "$(date +%s)" -lt "$deadline" ]; do
    if curl -sf -m 2 "$url" > /dev/null 2>&1; then
      return 0
    fi
    sleep 0.5
  done
  return 1
}

start_service() {
  local name="$1" port="$2" health="$3" dir="$4"
  local -a cmd=("${@:5}")

  if port_in_use "$port"; then
    # v9 (m30): the old shape skipped ANY holder and returned 0 — the
    # banner then declared a stack running over a foreign process. Now the
    # holder must answer the expected health endpoint (with matching
    # identity where declared); anything else aborts, naming port + service.
    if holder_answers_health "$health" "$name"; then
      echo "$name: port $port already in use — holder answers $health; keeping the existing service"
      return 0
    fi
    abort_launch "$name cannot start: port $port is occupied by a process that does not answer $health as $name"
  fi

  rm -f "$STATE_DIR/$name.pid"
  (
    cd "$ROOT/$dir"
    nohup "${cmd[@]}" > "$STATE_DIR/$name.log" 2>&1 &
    echo $! > "$STATE_DIR/$name.pid"
  )
  # Recorded BEFORE the readiness wait: a service that never becomes ready
  # is still this run's to roll back.
  RUN_STARTED+=("$name")

  if wait_ready "$name" "$health"; then
    echo "$name: ready at $health (pid $(cat "$STATE_DIR/$name.pid"))"
  else
    echo "$name: FAILED to become ready at $health — last log lines:" >&2
    tail -n 20 "$STATE_DIR/$name.log" >&2
    # v9 (m30): roll back every service this run started, exit non-zero —
    # the stack-running banner below is never reached on a partial failure.
    abort_launch "$name failed to become ready — rolling back this run's services"
  fi
}

start_service person-api 8002 "http://127.0.0.1:8002/health" "services/person-api" \
  env DATABASE_URL="postgresql+asyncpg://localhost:5432/person_api" \
      SENTINEL_URL="http://127.0.0.1:8001" \
      OTEL_TEST_MODE="1" \
      "$PY" -m uvicorn app.main:app --host 127.0.0.1 --port 8002

# D1: sentinel takes NO explicit env vars — aiops_sentinel.config.Settings
# defaults win (model id, base URL, URLs). Operators override per-knob with
# SENTINEL_* vars, e.g. SENTINEL_QWEN_MODEL=... The one var that rides by
# INHERITANCE is SENTINEL_CONTROL_TOKEN (exported above — its settings read
# it under the SENTINEL_ prefix); it never appears in this command line.
start_service sentinel 8001 "http://127.0.0.1:8001/health" "services/aiops-sentinel" \
  env "$PY" -m uvicorn aiops_sentinel.api:app --host 127.0.0.1 --port 8001

start_service openwindow 8003 "http://127.0.0.1:8003/health/" "apps/openwindow" \
  env DJANGO_SETTINGS_MODULE="openwindow.config.django_settings" \
      DJANGO_DEBUG="true" \
      DJANGO_ALLOWED_HOSTS="127.0.0.1,localhost" \
      "$PY" manage.py runserver 127.0.0.1:8003 --noreload

# v9 (m30): this banner is reached ONLY when all three services are ready
# (or a verified pre-existing holder keeps the port) — every failure path
# above aborts with a rollback before this point, so a partial stack is
# never declared running.
echo "sentinel-ops stack running: person-api :8002, sentinel :8001, openwindow :8003"
echo "logs and pids: $STATE_DIR/   stop with: scripts/kill_sentinel_ops.sh"

# v10/M5 (D5): post-banner the stack is fully running and declared —
# rolling it back would be wrong, so signals are no longer the launcher's
# problem. Restore default disposition for the (imminent) exit.
trap - INT TERM
