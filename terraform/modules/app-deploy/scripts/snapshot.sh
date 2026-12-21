# Runs on the app server through SSM Run Command, started by a schedule every weekday evening, before the servers stop.
# Saves the size of every table and index, and how often each was read that day, as one more entry of ops.size_history.
# It can't wait until the morning: the evening stop sets the database's counters back to zero.
#
# Exit codes: 0 saved; anything else: nothing saved, the output says why. The morning check looks at the last run.
set -euo pipefail
umask 077
export HOME=/root # SSM runs without one; docker login keeps its login there

# psql comes with the migration image of the version that runs here; the migration login owns the size history
image="$REPOSITORY:migrate-$(cat "$STATE/current")"
registry="${REPOSITORY%%/*}"
aws ecr get-login-password --region "$REGION" | docker login --username AWS --password-stdin "$registry" > /dev/null
docker pull --quiet "$image" > /dev/null

# The password exists only in memory (/run) and only while this runs
passfile="$(mktemp "$RUN_DIR/shop-snapshot.XXXXXX")"
trap 'rm -f "$passfile"' EXIT
aws secretsmanager get-secret-value --region "$REGION" --secret-id "$MIGRATE_SECRET" --query SecretString --output text \
  | python3 -c 'import json, sys; print("*:*:*:*:" + json.load(sys.stdin)["password"])' > "$passfile"
db_host="$(aws ssm get-parameter --region "$REGION" --name "$DB_ADDRESS_PARAMETER" --query Parameter.Value --output text)"

# It only reads the catalog and waits at most 10 s for a lock, so it may run next to a deploy or a load test
docker run --rm --read-only --tmpfs /tmp --cap-drop ALL --security-opt no-new-privileges --memory 128m \
  -v "$passfile:/run/secrets/pgpass:ro" -e PGPASSFILE=/run/secrets/pgpass \
  -e "PGHOST=$db_host" -e PGDATABASE=shop -e PGUSER=shop_migrate -e PGAPPNAME=size-snapshot -e PGCONNECT_TIMEOUT=10 \
  -e PGSSLMODE=verify-full -e PGSSLROOTCERT=/db/rds-ca.pem -e "PGOPTIONS=-c lock_timeout=10s -c statement_timeout=60s" \
  "$image" psql -X -q -At -v ON_ERROR_STOP=1 -c "select 'size snapshot: ' || ops.take_size_snapshot() || ' rows'"
