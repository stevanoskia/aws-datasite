# Runs one load-test profile on the app server, through SSM Run Command. The values above this line come from
# Terraform; the parameters below are checked by the document's patterns before this script starts.
#
# Exit codes:
#    0  done: the only line on standard output is "RESULT {json}" (the run's figures, numbers and names only)
#   12  busy: a deploy or another load test is running
#   13  refused: the run would not end before the server stops for the night
#   14  refused: a value is out of range, or the app is not healthy
#   15  k6 ended without figures
# The pipeline reads the exit code and, after checking it, the RESULT line (scripts/loadtest_result.py).
# Everything else goes to standard error and stays in AWS.
set -euo pipefail
umask 077
export HOME=/root

profile="{{ Profile }}"
endpoint="{{ Endpoint }}"
rate="{{ Rate }}"
peak="{{ Peak }}"
duration="{{ Duration }}"
warmup="{{ Warmup }}"
seed="{{ Seed }}"

seconds() {
  local number="${1%[sm]}"
  case "$1" in *m) echo $((10#$number * 60)) ;; *) echo $((10#$number)) ;; esac
}
run_s="$(seconds "$duration")"
warmup_s="$(seconds "$warmup")"
if [ "$run_s" -lt 10 ] || [ $((run_s + warmup_s)) -gt "$MAX_SECONDS" ]; then
  echo "refused: the measured time is at least 10 s, and with the warm-up at most $MAX_SECONDS s" >&2
  exit 14
fi
if [ -n "$rate" ] && ! awk -v r="$rate" -v m="$MAX_RATE" 'BEGIN { exit !(r > 0 && r <= m) }'; then
  echo "refused: the rate is above 0 and at most $MAX_RATE per second" >&2
  exit 14
fi

# The server stops for the night: a run cut off half-way measures nothing
now="$(date +%s)"
stop="$(TZ="$TIMEZONE" date -d "today $STOP_AT" +%s)"
if [ $((now + warmup_s + run_s + 120)) -gt "$stop" ]; then
  echo "refused: the run would not end before the server stops at $STOP_AT ($TIMEZONE)" >&2
  exit 13
fi

# The deploy script holds the same lock: no new version of the app in the middle of a measurement
exec 9> "$LOCK_FILE"
if ! flock -n 9; then
  echo "busy: a deploy or another load test is running" >&2
  exit 12
fi

version="$(curl -fsS --max-time 5 "http://127.0.0.1:$APP_PORT/health" \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["version"])')" || {
  echo "refused: the app is not healthy" >&2
  exit 14
}

# The data volume at the start: PostgreSQL's row estimates (exact counts would read every table), through the app's login
rows="$(docker exec -i "$APP_CONTAINER" python - 2> /dev/null << 'PYTHON' || echo null
import json
import psycopg
from shop.settings import Settings
with psycopg.connect(**Settings.from_env().connection_kwargs()) as connection:
    rows = connection.execute(
        "select relname, greatest(reltuples, 0)::bigint from pg_class"
        " where relnamespace = 'shop'::regnamespace and relkind in ('r', 'p') order by relname"
    ).fetchall()
print(json.dumps(dict(rows)))
PYTHON
)"

work="$(mktemp -d)"
chmod 0777 "$work" # k6 runs as its own user and writes the figures there
cd "$PROJECT_DIR"
# The background traffic pauses, so that only the load test reaches the app
traffic=""
if docker compose --project-name "$PROJECT" ps --status running --services 2> /dev/null | grep -qx traffic; then
  traffic="paused"
  docker compose --project-name "$PROJECT" stop traffic > /dev/null 2>&1
fi
finish() {
  docker rm -f "$K6_CONTAINER" > /dev/null 2>&1 || true
  if [ -n "$traffic" ]; then docker compose --project-name "$PROJECT" start traffic > /dev/null 2>&1 || true; fi
  rm -rf "$work"
}
trap finish EXIT

k6() {
  local settings=(-e "PROFILE=$profile" -e "ENDPOINT=$endpoint" -e "SEED=$seed" -e "BASE_URL=http://127.0.0.1:$APP_PORT"
    -e K6_NO_USAGE_REPORT=true)
  if [ -n "$rate" ]; then settings+=(-e "RATE=$rate"); fi
  if [ -n "$peak" ]; then settings+=(-e "PEAK=$peak"); fi
  docker run --rm --name "$K6_CONTAINER" --network host --memory 400m --pids-limit 200 \
    -v "$PROJECT_DIR/loadgen:/loadgen:ro" -v "$work:/out" "${settings[@]}" "$@"
}

# Warm-up: the same requests, not measured and not sent to Prometheus
if [ "$warmup_s" -gt 0 ]; then
  k6 -e "DURATION=$warmup" "$K6_IMAGE" run --quiet /loadgen/shop.js >&2 || true
fi

set +e
k6 -e "DURATION=$duration" -e SUMMARY_FILE=/out/figures.json \
  -e K6_OTEL_EXPORTER_PROTOCOL=http/protobuf -e "K6_OTEL_HTTP_EXPORTER_ENDPOINT=$OTLP_ENDPOINT" \
  -e K6_OTEL_HTTP_EXPORTER_URL_PATH=/api/v1/otlp/v1/metrics -e K6_OTEL_HTTP_EXPORTER_INSECURE=true \
  -e K6_OTEL_SERVICE_NAME=k6 -e K6_OTEL_METRIC_PREFIX=k6_ \
  "$K6_IMAGE" run --quiet --out opentelemetry /loadgen/shop.js >&2
code=$?
set -e
if ! [ -s "$work/figures.json" ]; then
  echo "k6 ended without figures (exit $code)" >&2
  exit 15
fi

python3 - "$work/figures.json" "$version" "$warmup_s" "$code" "$rows" << 'PYTHON'
import json, sys
figures = json.load(open(sys.argv[1]))
try:
    rows = json.loads(sys.argv[5])
except ValueError:
    rows = None  # the estimates are extra: without them the figures still count
figures.update(version=sys.argv[2], warmup_s=int(sys.argv[3]), k6_exit=int(sys.argv[4]), rows=rows)
print("RESULT " + json.dumps(figures, separators=(",", ":")))
PYTHON
