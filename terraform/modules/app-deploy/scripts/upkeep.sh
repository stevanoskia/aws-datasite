# Runs on the app server through SSM Run Command, started by a schedule every weekday morning, after the servers have started.
# Calculates what the shop shows but would be too expensive to calculate for every request, while the background traffic pauses:
#   the ratings of the products, the daily sales of the last 35 days, and the best-selling products of the usual periods.
# On Mondays also PostgreSQL's statistics: autovacuum renews them after a tenth of a table has changed, and its counter starts again every
# evening with the stop of the database, so for the big tables that never happens by itself.
#
# Each step is on its own: when one fails, the others still run. What the failed one should have replaced stays as it was; the app
# calculates the best-selling products itself when their lists are older than 4 days.
#
# Exit codes: 0 everything done; 40 at least one step failed, the output says which; anything else: nothing done.
# The morning check looks at the last run.
set -euo pipefail
umask 077
export HOME=/root # SSM runs without one; docker login keeps its login there

exec 9> "$RUN_DIR/shop-deploy.lock" # never at the same time as a deploy, a migration or a load test
flock -w "$LOCK_WAIT" 9

# psql comes with the migration image of the version that runs here; the migration login owns the tables
image="$REPOSITORY:migrate-$(cat "$STATE/current")"
registry="${REPOSITORY%%/*}"
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$registry" > /dev/null
docker pull --quiet "$image" > /dev/null

# The password exists only in memory (/run) and only while this runs
passfile="$(mktemp "$RUN_DIR/shop-upkeep.XXXXXX")"
traffic=""
finish() {
  rm -f "$passfile"
  if [ -n "$traffic" ]; then docker start "$traffic" > /dev/null || echo "the background traffic did not start again" >&2; fi
}
trap finish EXIT
aws secretsmanager get-secret-value --region "$REGION" --secret-id "$MIGRATE_SECRET" --query SecretString --output text \
  | python3 -c 'import json, sys; print("*:*:*:*:" + json.load(sys.stdin)["password"])' > "$passfile"
db_host="$(aws ssm get-parameter --region "$REGION" --name "$DB_ADDRESS_PARAMETER" --query Parameter.Value --output text)"

# The steps read about 0.7 GB (on Mondays 1.8 GB) and take this small database's memory
traffic="$(docker ps --quiet --filter "label=com.docker.compose.project=$AGENTS_PROJECT" --filter label=com.docker.compose.service=traffic)"
if [ -n "$traffic" ]; then docker stop "$traffic" > /dev/null; fi

failed=0
step() { # name, statement
  local from=$SECONDS result
  if result="$(docker run --rm --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges --memory 128m \
    -v "$passfile:/run/secrets/pgpass:ro" -e PGPASSFILE=/run/secrets/pgpass \
    -e "PGHOST=$db_host" -e PGDATABASE=shop -e PGUSER=shop_migrate -e PGAPPNAME=daily-upkeep -e PGCONNECT_TIMEOUT=10 \
    -e PGSSLMODE=verify-full -e PGSSLROOTCERT=/db/rds-ca.pem -e "PGOPTIONS=-c lock_timeout=10s -c statement_timeout=${STEP_TIMEOUT}s" \
    "$image" psql -X -q -At -v ON_ERROR_STOP=1 -c "$2" < /dev/null)"; then
    echo "done    $1${result:+: $result rows}, $((SECONDS - from)) s"
  else
    echo "FAILED  $1, $((SECONDS - from)) s"
    failed=$((failed + 1))
  fi
}

step "ratings of the products" "refresh materialized view concurrently shop.mv_product_rating"
step "daily sales" "select ops.refresh_daily_sales()"
step "top products until yesterday" "select ops.refresh_top_products((now() at time zone 'UTC')::date)"
step "top products of the load tests' period" "select ops.refresh_top_products('$DATA_END')"
if [ "$(date -u +%u)" = 1 ]; then
  step "statistics" "analyze shop.orders, shop.order_items, shop.payments, shop.events, shop.reviews, shop.customers, shop.products, shop.inventory, shop.daily_sales"
fi

if [ "$failed" -gt 0 ]; then
  echo "$failed of the steps failed"
  exit 40
fi
echo "upkeep done"
