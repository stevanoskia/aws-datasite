# Monitoring server only, before install.sh: the database login of the exporter and of Grafana's data source "Database", the same
# one (shop_monitor), in files of their own because the two run as different users. The values above this line come from
# Terraform. Everything printed stays in AWS (the association's command output); the password is never printed.
#
# The password is set outside Terraform (db/set_app_password.py --role shop_monitor). Until then the exporter is not
# started, and the apply still succeeds; once it is set, this association must run again. Any other failure (no right
# to read the secret, no address, a changed certificate file) fails the apply. Grafana starts without the password too: it
# also shows and checks everything else.
export HOME=/root # SSM runs without one
usual_umask="$(umask)"
umask 077
install -d -m 0755 "$LOGIN_DIR"
answer="$(mktemp)"
problem="$(mktemp)"

# read_aws <file> <aws arguments>: the answer goes to the file, an error text to $problem. The apply that makes the
# read rights starts this script a second later, and a new right can take seconds to reach AWS: a refusal is asked
# again every 5 s, 12 times in all (about a minute), before it counts. Any other error counts at once.
read_aws() {
  local into="$1" attempt
  shift
  for attempt in 1 2 3 4 5 6 7 8 9 10 11 12; do
    if aws "$@" > "$into" 2> "$problem"; then return 0; fi
    if ! grep -q "AccessDenied" "$problem" || [ "$attempt" -eq 12 ]; then return 1; fi
    echo "postgres-exporter: $1 $2 refused (attempt $attempt of 12), asking again in 5 s"
    sleep 5
  done
}

fail() {
  cat "$problem"
  rm -f "$answer" "$problem"
  exit 1
}

if read_aws "$answer" secretsmanager get-secret-value --region "$REGION" --secret-id "$MONITOR_SECRET" --query SecretString --output text; then
  python3 -c 'import json, sys; open(sys.argv[2], "w").write(json.load(open(sys.argv[1]))["password"])' "$answer" "$LOGIN_DIR/password.new"
  read_aws "$answer" ssm get-parameter --region "$REGION" --name "$DB_ADDRESS_PARAMETER" --query Parameter.Value --output text || fail
  db_host="$(cat "$answer")"
  rm -f "$answer" "$problem"

  # The exporter checks the database's certificate against the region's authorities and its name (verify-full)
  echo "$db_host:5432/$DB_NAME?sslmode=verify-full&sslrootcert=/etc/rds-ca.pem&application_name=$APPLICATION_NAME&connect_timeout=5" > "$LOGIN_DIR/uri.new"
  curl -fsS --retry 5 -o "$LOGIN_DIR/rds-ca.pem.new" "$CA_URL"
  echo "$CA_SHA256  $LOGIN_DIR/rds-ca.pem.new" | sha256sum --check --quiet

  cp "$LOGIN_DIR/password.new" "$LOGIN_DIR/grafana-password.new"
  echo "$db_host:5432" > "$LOGIN_DIR/grafana-address.new"

  chown "$EXPORTER_UID" "$LOGIN_DIR/password.new" "$LOGIN_DIR/uri.new"
  chown "$GRAFANA_UID" "$LOGIN_DIR/grafana-password.new" "$LOGIN_DIR/grafana-address.new"
  chmod 0400 "$LOGIN_DIR/password.new" "$LOGIN_DIR/uri.new" "$LOGIN_DIR/grafana-password.new" "$LOGIN_DIR/grafana-address.new"
  chmod 0444 "$LOGIN_DIR/rds-ca.pem.new"
  for file in password uri grafana-password grafana-address rds-ca.pem; do mv -f "$LOGIN_DIR/$file.new" "$LOGIN_DIR/$file"; done

  export COMPOSE_PROFILES=database # the exporter's service (compose.yaml)
  echo "postgres-exporter, grafana: login ready"
elif grep -q "ResourceNotFoundException" "$problem"; then
  rm -f "$answer" "$problem"
  # Grafana reads these files when it starts, and stops at a missing one: then no dashboard and no alert would work. Empty, only
  # the panels that ask the database itself show an error
  for file in grafana-password grafana-address rds-ca.pem; do
    if [ ! -f "$LOGIN_DIR/$file" ]; then install -m 0444 /dev/null "$LOGIN_DIR/$file"; fi
  done
  echo "postgres-exporter: not started, its password is not set yet (db/set_app_password.py --role shop_monitor, then run this association again)"
else
  fail
fi
umask "$usual_umask" # install.sh runs next
