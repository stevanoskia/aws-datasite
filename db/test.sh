#!/usr/bin/env bash
# Tests the migrations and the data generator on an empty database: on the server given by PGHOST (the pipeline, PostgreSQL 18), or on a
# temporary server that is started here and removed afterwards (needs a PostgreSQL server installation).
set -euo pipefail
cd "$(dirname "$0")"

work="$(mktemp -d)"
started=""
cleanup() {
  if [ -n "$started" ]; then pg_ctl -D "$work/data" -m immediate stop > /dev/null 2>&1 || true; fi
  if [ -n "$work" ] && [ -d "$work" ]; then rm -rf -- "${work:?}"; fi
}
trap cleanup EXIT

if [ -z "${PGHOST:-}" ]; then
  if ! command -v initdb > /dev/null 2>&1; then
    for bin in "/c/Program Files/PostgreSQL"/*/bin /usr/lib/postgresql/*/bin; do
      if [ -x "$bin/initdb" ] || [ -x "$bin/initdb.exe" ]; then PATH="$bin:$PATH"; fi
    done
  fi
  export PGHOST=127.0.0.1 PGPORT=54329 PGUSER=tester PGPASSWORD=tester
  echo tester > "$work/password"
  initdb -D "$work/data" -U tester -A scram-sha-256 --pwfile="$work/password" -E UTF8 --locale=C > "$work/initdb.log" 2>&1
  pg_ctl -D "$work/data" -l "$work/server.log" -w -o "-p $PGPORT -c listen_addresses=127.0.0.1 -c fsync=off" start > /dev/null
  started=yes
fi

export PGOPTIONS="-c client_min_messages=warning"
psql -X -q -d postgres -v ON_ERROR_STOP=1 -c "drop database if exists migration_test" -c "drop database if exists migration_upgrade" -c "drop role if exists shop_app, shop_migrate, shop_monitor, shop_owner" -c "create database migration_test"
export PGDATABASE=migration_test
fail() { echo "FAILED: $1" >&2; exit 1; }
refused() { if "$@" > /dev/null 2>&1; then fail "this should have been refused: $1 ${2:-}"; fi; }
count() { psql -X -At -v ON_ERROR_STOP=1 -c "$1" | tr -d '\r'; }

# 1. all migrations run on an empty database, and a second run changes nothing
files="$(ls migrations/*.sql | wc -l | tr -d ' ')"
bash migrate.sh | grep -q "^$files applied" || fail "not every migration was applied to an empty database"
bash migrate.sh | grep -q "^0 applied" || fail "a second run applied something again"

# 1b. the daily sales become a table and keep every row: a mix-up of two columns would stay for ever, only the last 35 days are calculated again
mkdir "$work/before"
for file in migrations/*.sql; do
  if [[ "$(basename "$file")" < "0019" ]]; then cp "$file" "$work/before/"; fi
done
upgraded() { PGDATABASE=migration_upgrade "$@"; }
psql -X -q -d postgres -v ON_ERROR_STOP=1 -c "create database migration_upgrade"
upgraded env MIGRATIONS_DIR="$work/before" bash migrate.sh > /dev/null
upgraded psql -X -q -v ON_ERROR_STOP=1 << 'EOF'
insert into shop.categories (name) select 'Category ' || n from generate_series(1, 9) n;
insert into shop.customers (email, full_name, country) values ('a@example.com', 'Ann', 'DE');
insert into shop.products (category_id, sku, name, price) values (4, 'B-1', 'Book', 10.00), (9, 'G-1', 'Game', 25.50);
insert into shop.orders (customer_id, status, total, created_at) values (1, 'delivered', 0, '2026-01-01 12:00+00'), (1, 'paid', 0, '2026-02-02 12:00+00');
insert into shop.order_items values (1, 1, 1, 7, 10.00), (1, 2, 2, 3, 25.50), (2, 1, 1, 5, 10.00);
refresh materialized view shop.mv_daily_sales;
create table public.sales_before as table shop.mv_daily_sales;
EOF
upgraded bash migrate.sh > /dev/null
[ "$(upgraded count "select count(*) from shop.daily_sales natural join public.sales_before")" = "3" ] || fail "the table of the daily sales is not what the stored view was"
psql -X -q -d postgres -c "drop database migration_upgrade"

# 2. a migration that was applied must not change
mkdir "$work/changed"
cp migrations/*.sql "$work/changed/"
echo "-- changed later" >> "$work/changed/0001_roles_and_extensions.sql"
if MIGRATIONS_DIR="$work/changed" bash migrate.sh > /dev/null 2>&1; then fail "a changed migration was accepted"; fi

# 3. a failing migration leaves nothing behind
mkdir "$work/broken"
cp migrations/*.sql "$work/broken/"
printf 'create table shop.half_done (id int);\nselect 1 / 0;\n' > "$work/broken/9999_broken.sql"
if MIGRATIONS_DIR="$work/broken" bash migrate.sh > /dev/null 2>&1; then fail "a failing migration reported success"; fi
[ "$(count "select to_regclass('shop.half_done') is null")" = "t" ] || fail "a failing migration left a table behind"
[ "$(count "select count(*) from public.schema_migrations where version like '9999%'")" = "0" ] || fail "a failing migration was recorded as applied"

# 3b. a file marked "-- no transaction" (an index built while the shop runs): what it did before it failed stays, so it
# must not count as applied, and it must work when it runs again
mkdir "$work/marked"
cp migrations/*.sql "$work/marked/"
printf -- '-- no transaction\ncreate index concurrently half_done_idx on shop.orders (status);\nselect 1 / 0;\n' > "$work/marked/9999_marked.sql"
marked() { MIGRATIONS_DIR="$work/marked" timeout 60 bash migrate.sh; }
if marked > /dev/null 2>&1; then fail "a failing migration without a transaction reported success"; fi
[ "$(count "select to_regclass('shop.half_done_idx') is not null")" = "t" ] || fail "the migration without a transaction did not get as far as its index"
[ "$(count "select count(*) from public.schema_migrations where version like '9999%'")" = "0" ] || fail "a failing migration without a transaction was recorded as applied"
psql -X -q -c "drop index shop.half_done_idx"
for file in $(grep -lx -e '-- no transaction' migrations/*.sql); do
  version="$(basename "$file" .sql)"
  psql -X -q -c "delete from public.schema_migrations where version = '$version'" # as if it had failed just before the end
  bash migrate.sh 2> "$work/out.log" | grep -q "^1 applied" || { cat "$work/out.log" >&2; fail "$version does not work when it runs again"; }
done

# ... and while another migration runs, it stops at once: if it waited, each would wait for the other
PGAPPNAME=other_migration psql -X -q -c "select pg_advisory_lock(20261124)" -c "select pg_sleep(60)" > /dev/null 2>&1 &
for _ in $(seq 50); do
  if [ "$(count "select count(*) from pg_locks where locktype = 'advisory' and granted")" = "1" ]; then break; fi
  sleep 0.2
done
marked > "$work/out.log" 2>&1 || true
grep -q "another migration is running" "$work/out.log" || { cat "$work/out.log" >&2; fail "two migrations ran at the same time"; }
psql -X -q -c "select pg_terminate_backend(pid) from pg_stat_activity where application_name = 'other_migration'" > /dev/null
wait

# 4. what the schema itself promises
for file in tests/*.sql; do
  psql -X -q -v ON_ERROR_STOP=1 -f "$file" > "$work/out.log" 2>&1 || { cat "$work/out.log" >&2; fail "$file"; }
done

# 5. the application's login: useless without a password, then only the stored password works
as_app() { PGUSER=shop_app PGPASSWORD="$1" psql -X -q -At -w -v ON_ERROR_STOP=1 -c "$2" 2>&1 | tr -d '\r'; }
stored() { python3 -c "import json, sys; print(json.load(open(sys.argv[1]))['password'])" "$work/stored.json"; }

mkdir "$work/bin"
cat > "$work/bin/aws" << 'EOF' # stands in for the AWS CLI: keeps its arguments and the stored value
#!/usr/bin/env bash
echo "$*" >> "$FAKE_AWS/arguments.log"
if [ -e "$FAKE_AWS/secret_missing" ]; then exit 1; fi
for argument in "$@"; do
  case "$argument" in file://*) cp "${argument#file://}" "$FAKE_AWS/stored.json" ;; esac
done
EOF
chmod +x "$work/bin/aws"
export FAKE_AWS="$work"
set_password() { PATH="$work/bin:$PATH" python3 set_app_password.py "$@"; }

refused as_app anything "select 1"
set_password > "$work/out.log" 2>&1 || { cat "$work/out.log" >&2; fail "the password could not be set"; }
[ -e "$work/stored.json" ] || fail "the password was not stored"
first_password="$(stored)"
[ "$(as_app "$first_password" "select current_user")" = "shop_app" ] || fail "the stored password does not work"
refused as_app wrong "select 1"
if grep -qF -e "$first_password" "$work/out.log" "$work/arguments.log"; then fail "the password was shown or on a command line"; fi
if [ "$(count "select left(rolpassword, 14) from pg_authid where rolname = 'shop_app'")" != 'SCRAM-SHA-256$' ]; then fail "the password is not kept as a SCRAM verifier"; fi

as_app "$first_password" "insert into shop.events (event_type, session_id) values ('login', gen_random_uuid())" > /dev/null || fail "the app cannot write data"
refused as_app "$first_password" "create table shop.x (id int)"
psql -X -q -c "truncate shop.events restart identity"

touch "$work/secret_missing"
refused set_password
rm "$work/secret_missing"
as_app "$first_password" "select 1" > /dev/null || fail "the password was changed although the secret could not be reached"

# The password statement stays out of the server log while schema changes are logged (log_statement = ddl, as on
# RDS). With client_min_messages = log the server also sends its log lines to psql, which writes them to its error
# output: a stand-in psql keeps that output
mkdir "$work/watch"
printf '#!/usr/bin/env bash\nexec "%s" "$@" 2>> "%s"\n' "$(command -v psql)" "$work/server_log.txt" > "$work/watch/psql"
chmod +x "$work/watch/psql"
watched() { PATH="$work/watch:$work/bin:$PATH" PGOPTIONS="-c client_min_messages=log" "$@"; }
psql -X -q -c "alter database migration_test set log_statement = 'ddl'"
watched psql -X -q -c "alter role shop_app valid until 'infinity'"
grep -q "statement: alter role shop_app valid until" "$work/server_log.txt" || fail "the test cannot see the server log: a plain ALTER ROLE was not shown"
watched python3 set_app_password.py > "$work/out.log" 2>&1 || { cat "$work/out.log" "$work/server_log.txt" >&2; fail "the password could not be set while schema changes are logged"; }
if grep -qi -e "password" -e "SCRAM-SHA-256" "$work/server_log.txt"; then fail "the statement that sets the password is in the server log"; fi
psql -X -q -c "alter database migration_test reset log_statement"

set_password > /dev/null 2>&1 || fail "the password could not be changed"
second_password="$(stored)"
[ "$second_password" != "$first_password" ] || fail "the new password is the old one"
refused as_app "$first_password" "select 1"
as_app "$second_password" "select 1" > /dev/null || fail "the changed password does not work"

# 6. the migration login: later migrations run as shop_migrate, and what it creates the app can use, but not change
# The script never sets an administrator's password. Asked against a port where nothing listens: if this check
# is ever broken, the administrator's password must not really change
if PGPORT=1 set_password --role postgres > "$work/out.log" 2>&1 || ! grep -q "invalid choice" "$work/out.log"; then
  fail "the script accepts an administrator's login"
fi
set_password --role shop_migrate > "$work/out.log" 2>&1 || { cat "$work/out.log" >&2; fail "the migration login's password could not be set"; }
grep -q '"username": "shop_migrate"' "$work/stored.json" || fail "the migration login's password was stored under another name"
migrate_password="$(stored)"
as_migrate() { PGUSER=shop_migrate PGPASSWORD="$migrate_password" "$@"; }

mkdir "$work/later"
cp migrations/*.sql "$work/later/"
printf 'create table shop.added_later (id bigint generated always as identity primary key, note text);\n' > "$work/later/9998_added_later.sql"
printf -- '-- no transaction\ncreate index concurrently added_later_idx on shop.added_later (note);\n' > "$work/later/9999_added_index.sql"
as_migrate env MIGRATIONS_DIR="$work/later" bash migrate.sh | grep -q "^2 applied" || fail "the migration login cannot migrate"
[ "$(count "select tableowner from pg_tables where tablename = 'added_later'")" = "shop_owner" ] || fail "a table made by the migration login does not belong to shop_owner"
[ "$(as_app "$second_password" "insert into shop.added_later (note) values ('x') returning id")" = "1" ] || fail "the app cannot use a table that was added later"
refused as_app "$second_password" "drop table shop.added_later"
[ "$(as_app "$second_password" "select count(*) from public.schema_migrations")" = "$((files + 2))" ] || fail "the app cannot see which migrations exist"
refused as_app "$second_password" "delete from public.schema_migrations"
refused as_migrate psql -X -w -c "create role intruder login"
as_migrate psql -X -q -At -v ON_ERROR_STOP=1 -c "select 'size snapshot: ' || ops.take_size_snapshot() || ' rows'" 2>&1 | grep -q "^size snapshot: [1-9]" \
  || fail "the migration login cannot take a size snapshot (the daily one runs as this login)"
# ... and the daily upkeep (ANALYZE without the right to it only warns)
as_migrate psql -X -q -At -v ON_ERROR_STOP=1 -c "refresh materialized view concurrently shop.mv_product_rating" -c "select ops.refresh_daily_sales()" \
  -c "select ops.refresh_top_products('2026-11-01')" -c "analyze shop.orders, shop.daily_sales" > "$work/out.log" 2>&1 \
  || { cat "$work/out.log" >&2; fail "the migration login cannot do the daily upkeep"; }
if grep -qi "skipping" "$work/out.log"; then fail "the migration login cannot analyze the tables"; fi
psql -X -q -c "drop table shop.added_later" -c "delete from public.schema_migrations where version in ('9998_added_later', '9999_added_index')"

# 6b. the monitoring login (exporter, Grafana): statistics of every session, no table data, at most 4 connections, no long statements
as_monitor() { PGUSER=shop_monitor PGPASSWORD="$1" psql -X -q -At -w -v ON_ERROR_STOP=1 -c "$2" 2>&1 | tr -d '\r'; }
refused as_monitor anything "select 1"
set_password --role shop_monitor > "$work/out.log" 2>&1 || { cat "$work/out.log" >&2; fail "the exporter login's password could not be set"; }
grep -q '"username": "shop_monitor"' "$work/stored.json" || fail "the exporter login's password was stored under another name"
monitor_password="$(stored)"
[ "$(as_monitor "$monitor_password" "select pg_has_role('pg_read_all_stats', 'member') and pg_has_role('pg_monitor', 'member')")" = "t" ] \
  || fail "the exporter login cannot read the statistics of other sessions (pg_monitor)"
[ "$(count "select rolconnlimit from pg_roles where rolname = 'shop_monitor'")" = "4" ] || fail "the monitoring login is not limited to 4 connections"
# The migration that raises the limit runs in the pipeline as shop_migrate, which can't change a login: it only passes where an administrator did
as_migrate psql -X -q -v ON_ERROR_STOP=1 -f migrations/0014_monitor_connection_limit.sql > /dev/null || fail "the migration of the limit fails although the limit is set"
psql -X -q -c "alter role shop_monitor connection limit 2"
refused as_migrate psql -X -q -v ON_ERROR_STOP=1 -f migrations/0014_monitor_connection_limit.sql
psql -X -q -c "alter role shop_monitor connection limit 4"
[ "$(as_monitor "$monitor_password" "show statement_timeout")" = "5s" ] || fail "the exporter login's statements have no time limit of 5 s"
refused as_monitor "$monitor_password" "select count(*) from shop.orders"
refused as_monitor "$monitor_password" "insert into ops.size_history (kind, relation, table_name, bytes) values ('table', 'x', 'x', 0)"
[ "$(count "select rolcreaterole or rolcreatedb or rolsuper or rolreplication or rolbypassrls from pg_roles where rolname = 'shop_monitor'")" = "f" ] \
  || fail "the exporter login has special rights"

# 7. the generator: correct data, the same data again, also when interrupted
fingerprint() { psql -X -q -At -v ON_ERROR_STOP=1 -f seed/fingerprint.sql | tr -d '\r'; }
quiet() { "$@" > "$work/out.log" 2>&1 || { cat "$work/out.log" >&2; fail "$*"; }; }
refused timeout 60 bash seed/seed.sh huge
quiet bash seed/seed.sh small
quiet psql -X -q -v ON_ERROR_STOP=1 -f seed/checks.sql
first="$(fingerprint)"
[ -n "$first" ] || fail "no fingerprint"

# The upkeep calculates a part of the daily sales again: on the same data they stay the same
sales() { count "select count(*) || ' ' || md5(string_agg(s::text, '' order by day, category_id)) from shop.daily_sales s"; }
sales_before="$(sales)"
count "select ops.refresh_daily_sales('2026-09-27')" > /dev/null
[ "$(sales)" = "$sales_before" ] || fail "calculating the last days of the sales again changed them"
refused timeout 60 bash seed/seed.sh full # another size on top of existing data

# The same load again while the traffic goes on. Nothing refuses an event number that is used twice, so none may come back
new_event() { # t: its number is above all others
  psql -X -q -At -v ON_ERROR_STOP=1 \
    -c "insert into shop.events (event_type, session_id) values ('login', gen_random_uuid()) returning id > (select max(id) from shop.events)" | tr -d '\r'
}
[ "$(new_event)" = "t" ] || fail "an event got a number that was used before"
quiet bash seed/seed.sh small
[ "$(new_event)" = "t" ] || fail "after a finished load ran again, an event got a number that was used before"
psql -X -q -v ON_ERROR_STOP=1 -c "delete from shop.events where id > 15000"
[ "$(fingerprint)" = "$first" ] || fail "running a finished load again changed the data"

quiet psql -X -q -v ON_ERROR_STOP=1 -f seed/reset.sql
quiet bash seed/seed.sh small 3
[ "$(count 'select gen.is_complete()')" = "f" ] || fail "an interrupted load counts as complete"
[ "$(count 'select count(*) from shop.orders')" = "1500" ] || fail "3 batches should be 1500 orders"
quiet bash seed/seed.sh small
[ "$(fingerprint)" = "$first" ] || fail "a continued load gives different data"

quiet psql -X -q -v ON_ERROR_STOP=1 -f seed/reset.sql
psql -X -q -c "insert into shop.categories (name) values ('mine')"
refused timeout 60 bash seed/seed.sh small # data that the generator did not create

version="$(count 'show server_version_num')"
psql -X -q -d postgres -c "drop database migration_test" -c "drop role shop_app, shop_migrate, shop_monitor, shop_owner"
echo "database tests passed (PostgreSQL ${version:0:2}, $files migrations)"
