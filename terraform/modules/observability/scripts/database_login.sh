# Monitoring server only, before install.sh: the database exporter's login. The values above this line come from
# Terraform. Everything printed stays in AWS (the association's command output); the password is never printed.
#
# The password is set outside Terraform (db/set_app_password.py --role shop_monitor). Until then the exporter is not
# started, and the apply still succeeds; once it is set, this association must run again. Any other failure (no right
# to read the secret, no address, a changed certificate file) fails the apply.
export HOME=/root # SSM runs without one
usual_umask="$(umask)"
umask 077
install -d -m 0755 "$LOGIN_DIR"
answer="$(mktemp)"
problem="$(mktemp)"

if aws secretsmanager get-secret-value --region "$REGION" --secret-id "$MONITOR_SECRET" --query SecretString --output text > "$answer" 2> "$problem"; then
  python3 -c 'import json, sys; open(sys.argv[2], "w").write(json.load(open(sys.argv[1]))["password"])' "$answer" "$LOGIN_DIR/password.new"
  rm -f "$answer" "$problem"

  db_host="$(aws ssm get-parameter --region "$REGION" --name "$DB_ADDRESS_PARAMETER" --query Parameter.Value --output text)"
  # The exporter checks the database's certificate against the region's authorities and its name (verify-full)
  echo "$db_host:5432/$DB_NAME?sslmode=verify-full&sslrootcert=/etc/rds-ca.pem&application_name=$APPLICATION_NAME&connect_timeout=5" > "$LOGIN_DIR/uri.new"
  curl -fsS --retry 5 -o "$LOGIN_DIR/rds-ca.pem.new" "$CA_URL"
  echo "$CA_SHA256  $LOGIN_DIR/rds-ca.pem.new" | sha256sum --check --quiet

  chown "$EXPORTER_UID" "$LOGIN_DIR/password.new" "$LOGIN_DIR/uri.new"
  chmod 0400 "$LOGIN_DIR/password.new" "$LOGIN_DIR/uri.new"
  chmod 0444 "$LOGIN_DIR/rds-ca.pem.new"
  for file in password uri rds-ca.pem; do mv -f "$LOGIN_DIR/$file.new" "$LOGIN_DIR/$file"; done

  export COMPOSE_PROFILES=database # the exporter's service (compose.yaml)
  echo "postgres-exporter: login ready"
elif grep -q "ResourceNotFoundException" "$problem"; then
  rm -f "$answer" "$problem"
  echo "postgres-exporter: not started, its password is not set yet (db/set_app_password.py --role shop_monitor, then run this association again)"
else
  cat "$problem"
  rm -f "$answer" "$problem"
  exit 1
fi
umask "$usual_umask" # install.sh runs next
