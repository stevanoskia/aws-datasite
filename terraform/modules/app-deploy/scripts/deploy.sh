# Runs on the app server through SSM Run Command. The values above this line come from Terraform; ImageTag is the
# only input, and SSM accepts it only as 40 hexadecimal characters (a git commit).
#
# Exit codes, the only thing the pipeline reads:
#    0  deployed and healthy
#   10  the database lacks migrations that this version needs: nothing changed
#   11  the database could not be checked: nothing changed
#   12  the server can't write the app's logs to CloudWatch: nothing changed
#   20  the new version was unhealthy; the previous version runs again
#   21  the new version was unhealthy, and no earlier version could be started
# Everything this script prints stays in AWS (SSM command output); it never reaches the pipeline log.
set -euo pipefail
umask 077
export HOME=/root # SSM runs without one; docker login keeps its login there

tag="{{ ImageTag }}"
image="$REPOSITORY:$tag"

# One deploy at a time
exec 9> "$RUN_DIR/shop-deploy.lock"
flock -w 600 9

registry="${REPOSITORY%%/*}"
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$registry" > /dev/null
docker pull --quiet "$image" > /dev/null

# The app's password, readable only by root and by the user the container runs as
install -d -m 0750 -o "$APP_UID" -g "$APP_UID" "$STATE"
aws secretsmanager get-secret-value --region "$REGION" --secret-id "$APP_SECRET" --query SecretString --output text \
  | python3 -c 'import json, sys; print(json.load(sys.stdin)["password"])' > "$STATE/db-password.new"
chown "$APP_UID:$APP_UID" "$STATE/db-password.new"
chmod 0400 "$STATE/db-password.new"
mv -f "$STATE/db-password.new" "$STATE/db-password"
db_host="$(aws ssm get-parameter --region "$REGION" --name "$DB_ADDRESS_PARAMETER" --query Parameter.Value --output text)"

# Where the app asks for the level of its banner. Whatever keeps this server from reading it, the shop runs without a banner
prometheus="$(aws ssm get-parameter --region "$REGION" --name "$PROMETHEUS_ADDRESS_PARAMETER" --query Parameter.Value --output text 2> /dev/null || true)"
echo "banner: $(if [ -n "$prometheus" ]; then echo on; else echo "off, no address of Prometheus"; fi)"

# Where the app sends the steps of its requests. The same: without the address it sends none
traces="$(aws ssm get-parameter --region "$REGION" --name "$TRACES_ADDRESS_PARAMETER" --query Parameter.Value --output text 2> /dev/null || true)"
echo "traces: $(if [ -n "$traces" ]; then echo on; else echo "off, no address for them"; fi)"

# Where the maintenance banner is switched on (banner.sh). It stays on when a new version starts
install -d -m 0755 "$STATE/banner"

# Arguments for every container of the app: no rights, no writable disk, the server's credentials out of reach
container_args=(
  --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges --memory 512m --pids-limit 200
  -v "$STATE/db-password:/run/secrets/db-password:ro"
  -e "DB_HOST=$db_host" -e DB_PASSWORD_FILE=/run/secrets/db-password -e DB_SSLROOTCERT=/app/rds-ca.pem
)

# The version must not need migrations that the database doesn't have
if docker run --rm "${container_args[@]}" "$image" python -m shop.schema_check; then
  echo "schema: ok"
else
  code=$?
  echo "schema check: exit $code"
  if [ "$code" -eq 10 ]; then exit 10; fi
  exit 11
fi

# The app's output goes to CloudWatch Logs; "docker logs" still works on the server (Docker keeps a local copy).
# non-blocking: a slow or unreachable CloudWatch never holds the app up (lines are dropped once 4 MB wait)
log_args=(--log-driver awslogs --log-opt "awslogs-region=$REGION" --log-opt "awslogs-group=$LOG_GROUP")

# The server must be able to write there before the running version is touched. Blocking on purpose:
# a container that can't create its log stream then fails to start, so this check fails too.
if ! docker run --rm "${log_args[@]}" --log-opt awslogs-stream=preflight --entrypoint true "$image" > /dev/null 2>&1; then
  echo "logging not ready: nothing changed"
  exit 12
fi

# A graceful stop: the app finishes its requests and closes its database connections. Removed at once, it would
# leave the database to find them broken ("could not receive data from client: Connection reset by peer").
stop_app() {
  docker stop --time 15 "$CONTAINER" > /dev/null 2>&1 || true
  docker rm -f "$CONTAINER" > /dev/null 2>&1 || true
}

start() {
  stop_app
  docker run -d --name "$CONTAINER" --restart unless-stopped "${container_args[@]}" \
    "${log_args[@]}" --log-opt mode=non-blocking --log-opt max-buffer-size=4m \
    --log-opt "awslogs-stream=$2/$(date -u +%Y%m%dT%H%M%SZ)" \
    -e "APP_VERSION=$2" -e "PROMETHEUS_ADDRESS=$prometheus" -e "TRACES_ADDRESS=$traces" \
    -v "$STATE/banner:/run/banner:ro" -e BANNER_SWITCH=/run/banner/maintenance-until -p "127.0.0.1:$PORT:8000" "$1" > /dev/null
}

healthy() {
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 3 "http://127.0.0.1:$PORT/health" | grep -qF "\"version\":\"$1\"" \
      && curl -fsS --max-time 10 -o /dev/null "http://127.0.0.1:$PORT/customers/1"; then # a real query, by key: fast
      return 0
    fi
    sleep 2
  done
  return 1
}

previous="$(cat "$STATE/current" 2> /dev/null || true)"
start "$image" "$tag"
if healthy "$tag"; then
  echo "$tag" > "$STATE/current"
  # Keep the images of this and the previous version, for a quick way back
  docker image ls "$REPOSITORY" --format json \
    | python3 -c 'import json, sys; [print(i["ID"]) for i in map(json.loads, sys.stdin) if i["Tag"] not in sys.argv[1:]]' "$tag" "$previous" \
    | sort -u | xargs -r docker image rm > /dev/null 2>&1 || true
  echo "deployed $tag"
  exit 0
fi

echo "unhealthy: $tag"
docker logs --tail 50 "$CONTAINER" 2>&1 || true
if [ -n "$previous" ] && [ "$previous" != "$tag" ]; then
  start "$REPOSITORY:$previous" "$previous"
  if healthy "$previous"; then
    echo "rolled back to $previous"
    exit 20
  fi
fi
stop_app
exit 21
