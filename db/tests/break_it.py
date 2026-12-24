"""Breaks one thing at a time in a copy of db/ and checks that db/test.sh notices it.
Run by hand (the db workflow's "Run workflow" button); needs the same PostgreSQL as db/test.sh."""
import os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
T, V, R = "migrations/0002_tables.sql", "migrations/0003_views.sql", "migrations/0001_roles_and_extensions.sql"
L, P, O6 = "migrations/0005_app_login.sql", "set_app_password.py", "migrations/0006_owner_role.sql"
M7 = "migrations/0007_monitor_login.sql"
M8 = "migrations/0008_order_history_index.sql"
M9 = "migrations/0009_payments_order_index.sql"
M10 = "migrations/0010_orders_by_status_index.sql"
M11 = "migrations/0011_events_created_at_index.sql"
M12 = "migrations/0012_orders_created_at_index.sql"
M13 = "migrations/0013_size_history_since.sql"
M14 = "migrations/0014_monitor_connection_limit.sql"
M15 = "migrations/0015_events_without_key.sql"
M16 = "migrations/0016_orders_autovacuum.sql"
M17 = "migrations/0017_product_reviews_index.sql"
M18 = "migrations/0018_customer_email_index.sql"
M19 = "migrations/0019_daily_upkeep.sql"
F = "seed/functions.sql"
MISTAKES = [
    (T, "orders without foreign key", "bigint not null references shop.customers (id),\n  status", "bigint not null,\n  status"),
    (T, "any order status", "'cancelled', 'returned'))", "'cancelled', 'returned', 'lost'))"),
    (T, "quantity 0 allowed", "check (quantity > 0)", "check (quantity >= 0)"),
    (T, "negative stock allowed", "quantity   integer not null check (quantity >= 0)", "quantity   integer not null"),
    (T, "rating 6 allowed", "between 1 and 5", "between 1 and 6"),
    (T, "an extra index", "create table shop.payments", "create index on shop.order_items (product_id);\ncreate table shop.payments"),
    (V, "failed payments counted as paid", "and status = 'captured'", ""),
    (V, "cancelled orders counted as sales", "where o.status not in ('cancelled', 'returned')\n", ""),
    (V, "items counted as lines", "select count(*) as line_count", "select sum(quantity) as line_count"),
    (R, "readers may change data", "grant select on tables to app_ro", "grant select, delete on tables to app_ro"),
    (R, "monitoring sees shop data", "grant usage on schema shop to app_rw, app_ro;", "grant usage on schema shop to app_rw, app_ro, obs_monitor;\nalter default privileges in schema shop grant select on tables to obs_monitor;"),
    (M13, "everyone may take snapshots", "add column stats_since timestamptz;\n\ncreate or replace function ops.take_size_snapshot() returns integer\nlanguage plpgsql\n", "add column stats_since timestamptz;\ngrant usage on schema ops to public;\ngrant execute on function ops.take_size_snapshot() to public;\n\ncreate or replace function ops.take_size_snapshot() returns integer\nlanguage plpgsql security definer\n"),
    (M13, "indexes missing in the history", "where i.schemaname = 'shop'", "where false"),
    (M13, "a reset by a crash overlooked", "greatest(w.stats_reset, d.stats_reset)", "d.stats_reset"),
    (M13, "a reset by hand overlooked", "greatest(w.stats_reset, d.stats_reset)", "w.stats_reset"),
    (M13, "the daily login can't save a snapshot", "add column stats_since timestamptz;", "add column stats_since timestamptz;\nrevoke insert on ops.size_history from shop_owner;"),
    ("migrate.sh", "changed files accepted", '"$applied" != "$checksum"', '"$applied" = "never"'),
    ("migrate.sh", "no transaction per file", "    run_sql -1 \\", "    run_sql \\"),
    ("migrate.sh", "marked files in a transaction too", '= "-- no transaction" ]', '= "never" ]'),
    ("migrate.sh", "errors in a file ignored", "-v ON_ERROR_STOP=1 ", ""),
    ("migrate.sh", "two index builds at once", "if not pg_try_advisory_lock(20261124)", "if false"),
    (M8, "index columns the other way round", "shop.orders (customer_id, created_at)", "shop.orders (created_at, customer_id)"),
    (M8, "index can't be built again after a failure", "drop index concurrently if exists shop.orders_customer_id_created_at_idx;", "select 1;"),
    (M9, "payments indexed by another column", "on shop.payments (order_id)", "on shop.payments (created_at)"),
    (M9, "payments index can't be built again after a failure", "drop index concurrently if exists shop.payments_order_id_idx;", "select 1;"),
    (M10, "delivered orders indexed as well", "(status, created_at, id) where status <> 'delivered';", "(status, created_at, id);"),
    (M10, "status index can't be built again after a failure", "drop index concurrently if exists shop.orders_status_created_at_id_idx;", "select 1;"),
    (M11, "events index without autosummarize", "autosummarize = on", "autosummarize = off"),
    (M11, "events indexed with a B-tree", "using brin (created_at) with (pages_per_range = 128, autosummarize = on)", "(created_at)"),
    (M11, "events index can't be built again after a failure", "drop index concurrently if exists shop.events_created_at_idx;", "select 1;"),
    (M12, "orders time index without autosummarize", "autosummarize = on", "autosummarize = off"),
    (M12, "orders' time indexed with a B-tree", "using brin (created_at) with (pages_per_range = 128, autosummarize = on)", "(created_at)"),
    (M12, "orders time index can't be built again after a failure", "drop index concurrently if exists shop.orders_created_at_idx;", "select 1;"),
    (M15, "events keep their key", "alter table shop.events drop constraint events_pkey;", "select 1;"),
    (M15, "another table loses its key too", "drop constraint events_pkey;", "drop constraint events_pkey;\nalter table shop.reviews drop constraint reviews_pkey;"),
    (M15, "events without a number from the database", "drop constraint events_pkey;", "drop constraint events_pkey, alter column id drop identity;"),
    (M16, "a share of the orders on top of the limit", "autovacuum_vacuum_scale_factor = 0, ", ""),
    (M16, "a limit that a day of traffic never reaches", "autovacuum_vacuum_threshold = 2000", "autovacuum_vacuum_threshold = 20000"),
    (M17, "reviews indexed without their time", "on shop.reviews (product_id, created_at);", "on shop.reviews (product_id);"),
    (M17, "long reviews refused by the index", "on shop.reviews (product_id, created_at);", "on shop.reviews (product_id, created_at) include (body);"),
    (M17, "reviews index can't be built again after a failure", "drop index concurrently if exists shop.reviews_product_id_created_at_idx;", "select 1;"),
    (M18, "a second account with the same address", "create unique index", "create index"),
    (M18, "email indexed as it is written", "(lower(email));", "(email);"),
    (M18, "email index can't be built again after a failure", "drop index concurrently if exists shop.customers_lower_email_idx;", "select 1;"),
    (M19, "two columns of the daily sales mixed up", "select day, category_id, orders, units, revenue from shop.mv_daily_sales;", "select day, category_id, units, orders, revenue from shop.mv_daily_sales;"),
    (M19, "only a part of the daily sales moved", "from shop.mv_daily_sales;\nanalyze", "from shop.mv_daily_sales where day > '2026-01-15';\nanalyze"),
    (M19, "the app may change the daily sales", "on shop.daily_sales, shop.mv_daily_sales, shop.top_products_lists from", "on shop.mv_daily_sales, shop.top_products_lists from"),
    (M19, "the app may change them through the old name", "on shop.daily_sales, shop.mv_daily_sales, shop.top_products_lists from", "on shop.daily_sales, shop.top_products_lists from"),
    (M19, "the app may change the finished lists", "shop.mv_daily_sales, shop.top_products_lists from", "shop.mv_daily_sales from"),
    (M19, "wrong figures under the old name", "create view shop.mv_daily_sales as select day, category_id, orders, units, revenue from shop.daily_sales;", "create view shop.mv_daily_sales as select day, category_id, orders, units, 0 as revenue from shop.daily_sales;"),
    (M19, "days left out after a pause", "least(newest, today - 35)", "today - 35"),
    (M19, "an empty table stays without the older days", "when newest is null then '-infinity'", "when newest is null then today - 35"),
    (M19, "all days calculated again every time", "least(newest, today - 35)", "'-infinity'"),
    (M19, "a window of 34 days", "least(newest, today - 35)", "least(newest, today - 34)"),
    (M19, "the running day stored", "until   timestamptz := today::timestamp", "until   timestamptz := (today + 1)::timestamp"),
    (M19, "days in the time zone of the session", "select (o.created_at at time zone 'UTC')::date", "select o.created_at::date"),
    (M19, "daily sales with cancelled orders", "where o.status not in ('cancelled', 'returned')\n    and o.created_at", "where o.created_at"),
    (M19, "lines counted as orders", "count(distinct o.id)", "count(o.id)"),
    (M19, "the last order of the days left out", "(select low from bounds) and (select high from bounds)\n  group by", "(select low from bounds) and (select high - 1 from bounds)\n  group by"),
    (M19, "a list of 28 days", "array[7, 30, 90]", "array[7, 28, 90]"),
    (M19, "the end of the period belongs to a list", "o.created_at < until\n        and o.status", "o.created_at <= until\n        and o.status"),
    (M19, "a list starts a moment late", "o.created_at >= since and o.created_at < until\n        and", "o.created_at > since and o.created_at < until\n        and"),
    (M19, "lists with cancelled orders", "        and o.status not in ('cancelled', 'returned')\n", ""),
    (M19, "products with the same revenue in any order", "order by t.revenue desc, t.product_id)", "order by t.revenue desc, t.product_id desc)"),
    (M19, "old lists stay for ever", " or l.calculated_at < now() - interval '4 days'", ""),
    (M19, "lists that are still used deleted", "interval '4 days'", "interval '2 days'"),
    (M19, "a list can't be made again", "l.end_day = refresh_top_products.end_day or", "false or"),
    (M19, "the upkeep's login can't change the daily sales", "from app_rw;\n\n-- Calculates the days", "from app_rw;\nrevoke delete on shop.daily_sales from shop_owner;\n\n-- Calculates the days"),
    (F, "daily sales not made after a load", "perform ops.refresh_daily_sales('-infinity');", ""),
    (L, "app login may create roles", "login connection", "login createrole connection"),
    (L, "app login without connection limit", " connection limit 60", ""),
    (L, "app login without rights", "grant app_rw to shop_app;", ""),
    (L, "app login also monitors", "grant app_rw to", "grant app_rw, obs_monitor to"),
    (L, "app login passes its rights on", "to shop_app;", "to shop_app with admin option;"),
    (P, "wrong verifier", 'b"Client Key"', 'b"Server Key"'),
    (P, "always the same password", "secrets.token_urlsafe(32)", '"always-the-same"'),
    (P, "password printed", "login tested", "login tested {password}"),
    (P, "password on the command line", 'f"file://{path}")', 'f"file://{path}", "--description", password)'),
    (P, "another password stored", '"password": password}', '"password": password[:-1]}'),
    (O6, "migration login with special rights", "create role shop_migrate login connection limit 3", "create role shop_migrate login createrole connection limit 3"),
    (O6, "tables stay with the administrator", "    execute format('alter %s %s owner to shop_owner', item.kind, item.name);", "    null;"),
    (O6, "later tables unusable for the app", "alter default privileges for role shop_owner in schema shop grant select, insert, update, delete on tables to app_rw;\n", ""),
    (O6, "the app can't see the migrations", "grant select on public.schema_migrations to app_rw, app_ro;\n", ""),
    (O6, "migration login creates as itself", "alter role shop_migrate set role shop_owner;", "select 1;"),
    (P, "administrator password settable", '"shop_monitor": "aws-datasite/monitor-db"}', '"shop_monitor": "aws-datasite/monitor-db", "postgres": "x"}'),
    (P, "login test as the wrong user", 'login = psql("select session_user"', 'login = psql("select current_user"'),
    (P, "password statement in the server log", "begin;\\nset local log_statement = 'none';\\n", ""),
    (P, "logging switched off outside a transaction", "begin;\\nset local log_statement", "set local log_statement"),
    (P, "database changed before the secret is checked", 'stop_if_failed(aws("describe-secret", "--secret-id", SECRET)', 'print(aws("describe-secret", "--secret-id", SECRET).returncode'),
    (M14, "monitoring login without connection limit", "connection limit 4;", "connection limit -1;"),
    (M14, "limit set again although it is right", "if (select rolconnlimit from pg_roles where rolname = 'shop_monitor') is distinct from 4 then", "if true then"),
    (M7, "exporter login without statistics", "grant obs_monitor to shop_monitor;", ""),
    (M7, "exporter login reads shop data", "grant obs_monitor to shop_monitor;", "grant obs_monitor, app_ro to shop_monitor;"),
    (M7, "exporter statements without time limit", "alter role shop_monitor set statement_timeout = '5s';", "select 1;"),
    (M7, "exporter login may create roles", "login connection limit 2", "login createrole connection limit 2"),
    (P, "exporter password not settable", ', "shop_monitor": "aws-datasite/monitor-db"}', "}"),
    (F, "real randomness", "select ((hashint8extended(id, seed * 1000003 + salt) >> 11) & 9007199254740991)::double precision / 9007199254740992.0", "select random() + 0 * id * seed * salt"),
    (F, "no whales", "gen.r(seed, salt, id) < 0.10 then", "gen.r(seed, salt, id) < 0 then"),
    (F, "products evenly popular", "power(gen.r(seed, salt, id), 3)", "gen.r(seed, salt, id)"),
    (F, "open orders everywhere", "t.order_id > s.orders * 0.95 and gen.r(s.seed, 26, t.order_id) < 0.02", "gen.r(s.seed, 26, t.order_id) < 0.02"),
    (F, "wrong totals", "sum(quantity * unit_price) as total", "sum(unit_price) as total"),
    (F, "finished batches loaded again", "continue when exists (select from gen.progress p where p.step = 'orders' and p.batch = b);", ""),
    (F, "sequences not moved", "perform setval(pg_get_serial_sequence('shop.orders', 'id'), (select max(id) from shop.orders));", ""),
    (F, "event numbers not moved", "greatest((select last_value from shop.events_id_seq), (select events from gen.settings))", "(select last_value from shop.events_id_seq)"),
    (F, "event numbers go back", "greatest((select last_value from shop.events_id_seq), (select events from gen.settings))", "(select events from gen.settings)"),
    (F, "events loaded twice", "continue when exists (select from gen.progress p where p.step = 'events' and p.batch = b);", ""),
    (F, "events out of order", "gen.moment(s.starts_at, s.ends_at, e.id, s.events)", "gen.moment(s.starts_at, s.ends_at, s.events - e.id, s.events)"),
]
# A test that always fails would "catch" every mistake
with tempfile.TemporaryDirectory() as tmp:
    copy = os.path.join(tmp, "db")
    shutil.copytree(HERE, copy)
    run = subprocess.run(["bash", os.path.join(copy, "test.sh")], capture_output=True, text=True, timeout=300)
    if run.returncode != 0:
        sys.exit("the tests don't pass without a mistake, so this run would prove nothing: " + (run.stderr.strip().splitlines() or ["-"])[-1])

missed = 0
for file, name, old, new in MISTAKES:
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "db")
        shutil.copytree(HERE, copy)
        path = os.path.join(copy, file)
        text = open(path, encoding="utf-8").read()
        if old not in text:
            print("NOT APPLIED", file, "|", name); missed += 1; continue
        open(path, "w", encoding="utf-8").write(text.replace(old, new))
        try:
            run = subprocess.run(["bash", os.path.join(copy, "test.sh")], capture_output=True, text=True, timeout=300)
            caught = run.returncode != 0 and "FAILED:" in run.stderr
            reason = (run.stderr.strip().splitlines() or ["-"])[-1]
        except subprocess.TimeoutExpired:
            caught, reason = False, "timeout"
    print("caught     " if caught else "MISSED     ", file, "|", name, "|", reason[:110])
    missed += not caught
print(len(MISTAKES) - missed, "of", len(MISTAKES), "caught")
sys.exit(1 if missed else 0)
