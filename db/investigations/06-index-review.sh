#!/usr/bin/env bash
# The index review: which statement of the app uses which index, what each index adds to a write, how much space could be
# saved, and what the background traffic does to the index of the open orders.
# Loads the whole shop with the data generator (the same seed and PostgreSQL version as the shop's database, so the same rows in the same
# order) and builds the later indexes on the full tables, as the migrations did there. The statements come from app/shop/sql.py.
# Pages, WAL and sizes carry over to the shop's database; times don't (other hardware).
#
# Runs only in the db workflow (input trial = 06-index-review). It drops and creates the database "trial".
set -euo pipefail
cd "$(dirname "$0")/.."

case "${PGHOST:-}" in 127.0.0.1 | localhost) ;; *) echo "refused: this trial runs only against the CI database on 127.0.0.1" >&2; exit 1 ;; esac

# The whole trial on a few thousand rows first: a mistake in it shows in seconds, not after the full load
size="${1:-full}"
if [ "$size" = full ]; then
  echo "== rehearsal with the small data"
  GITHUB_STEP_SUMMARY=/dev/null bash investigations/06-index-review.sh small > /tmp/rehearsal.log 2>&1 || { tail -40 /tmp/rehearsal.log; exit 1; }
  rows=20000 traffic=14000 step=500 steps=30 report_every=6
else
  rows=200 traffic=100 step=2 steps=4 report_every=2
fi

# No autovacuum, as on the shop's big tables (they never reach its limit within a day). No full page images: they depend on the
# time of the last checkpoint, not on the index, and would blur what an index adds to the WAL
psql -X -q -v ON_ERROR_STOP=1 -d postgres \
  -c "drop database if exists trial" -c "create database trial" \
  -c "alter system set effective_cache_size = '358MB'" -c "alter system set jit = off" -c "alter system set autovacuum = off" \
  -c "alter system set full_page_writes = off" -c "alter system set max_wal_size = '8GB'" -c "select pg_reload_conf()" > /dev/null
export PGDATABASE=trial
q() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
value() { q -At -c "$1" | tr -d '\r'; }
summary="${GITHUB_STEP_SUMMARY:-/dev/stdout}"
note() { echo "$*"; echo "$*" >> "$summary"; }
table() { q -At -F ' | ' -c "$1" | sed 's/^/| /; s/$/ |/' | while IFS= read -r line; do note "$line"; done; }

echo "== schema and data ($size)"
bash migrate.sh > /dev/null
# The events had their key when this was measured; the migration this review led to removed it
q -c "alter table shop.events add constraint events_pkey primary key (id)" > /dev/null
# Two indexes came after it
q -c "drop index if exists shop.reviews_product_id_created_at_idx, shop.customers_lower_email_idx" > /dev/null
q -c "create schema review" -c "create extension if not exists pgstattuple" \
  -c "create table review.later as
      select i.indexrelid::regclass::text as name, pg_get_indexdef(i.indexrelid) as definition
      from pg_index i join pg_class t on t.oid = i.indrelid
      where t.relnamespace = 'shop'::regnamespace and t.relkind = 'r' and not i.indisprimary order by i.indexrelid" > /dev/null
q -At -c "select format('drop index %s;', name) from review.later" | q > /dev/null
[ "$(value "select count(*) from review.later")" = 5 ] || { echo "expected 5 indexes besides the keys" >&2; exit 1; }

started=$SECONDS
export PGOPTIONS="-c synchronous_commit=off -c work_mem=32MB -c maintenance_work_mem=256MB -c client_min_messages=warning"
q -f seed/functions.sql -c "select gen.init('$size')" -c "call gen.load_dimensions()" > /dev/null
q -c "call gen.load_orders()" > /dev/null & orders=$!
q -c "call gen.load_reviews()" > /dev/null & reviews=$!
q -c "call gen.load_events()" > /dev/null & events=$!
wait "$orders"; wait "$reviews"; wait "$events"
q -c "select gen.finish()" > /dev/null
q -At -c "select definition || ';' from review.later" | q
echo "loaded in $((SECONDS - started)) s"

# The orders of the background traffic since the load, 3 lines and a payment each, still pending: one by one after the generated ones
q -c "with o as (
        insert into shop.orders (customer_id, status, total, created_at, updated_at)
        select 1 + (g * 7919) % (select max(id) from shop.customers), 'pending', 30, t, t
        from (select g, timestamptz '2026-11-27 07:00+00' + interval '21 days' * (g::double precision / $traffic) as t
              from generate_series(1, $traffic) g) s
        returning id, created_at),
      l as (insert into shop.order_items (order_id, line_no, product_id, quantity, unit_price)
        select o.id, l, 1 + (o.id * 31 + l) % 100, 1, 10 from o cross join generate_series(1, 3) l)
      insert into shop.payments (order_id, method, status, amount, created_at) select id, 'card', 'authorized', 30, created_at from o" \
  -c "vacuum (analyze)" > /dev/null
unset PGOPTIONS

note "### Index review, on generated data ($size)"

# ---------------------------------------------------------------------------------------------------------------------
# 1. Which statement uses which index. Every statement of the app runs once, in a transaction that is taken back; PostgreSQL's own
# counters say which indexes it read. The checks of foreign keys count too: they read the key of the table they point to.
# The planner reads indexes as well, to see the highest value of a column. So each statement is only planned first, and those scans
# are taken off.
echo "== use"
q -c "create table review.seen (n int, statement text, step text, index_name name, scans bigint)" > /dev/null
python3 - "$(value "select max(id) from shop.orders")" > /tmp/statements.sql <<'PY'
import re, sys
sys.path.insert(0, "../app/shop")
import sql

order = sys.argv[1]
common = {
    "customer_id": "123", "email": "user123@example.com", "limit": "20", "offset": "0", "order_id": order, "product_id": "42",
    "pattern": "%Lamp%", "category_id": None, "attributes": None, "product_ids": "{42,43}", "quantity": "1", "total": "30",
    "line_nos": "{101,102}", "quantities": "{1,1}", "prices": "{10,10}", "method": "card", "amount": "30", "rating": "5",
    "title": "Good", "body": "", "event_type": "view", "session_id": "a1b2c3d4-e5f6-4a7b-8c9d-aabbccddeeff", "payload": "{}",
    "start": "2026-10-02", "end": "2026-11-01", "start_day": "2026-10-02", "end_day": "2026-11-01",
}
special = {"orders_by_status": {"status": "pending"}, "set_order_status": {"status": "paid"}, "set_payment_status": {"status": "captured"},
           "event_counts": {"start": "2026-10-25"}}
statements = [s for s in vars(sql).values() if isinstance(s, sql.Query)]
assert len(statements) > 20, "the app's statements were not found"
SNAPSHOT = "insert into review.seen select {n}, '{name}', '{step}', indexrelname, idx_scan from pg_stat_user_indexes where schemaname = 'shop';"
print("select pg_stat_force_next_flush();")
print(SNAPSHOT.format(n=0, name="start", step="start"))
for n, s in enumerate(statements, 1):
    values = common | special.get(s.name, {})
    text = re.sub(r"%\((\w+)\)s", lambda m: "null" if values[m[1]] is None else "'" + values[m[1]] + "'", s.body)
    for k, step in enumerate(("plan", "run")):
        print(f"begin;\n{'explain ' if step == 'plan' else ''}{text.strip()};\nselect pg_stat_force_next_flush();\nrollback;")
        print(SNAPSHOT.format(n=2 * n + k, name=s.name, step=step))
PY
q -f /tmp/statements.sql > /dev/null
q -c "create table review.used as
  select statement, index_name, sum(scans) filter (where step = 'run') - sum(scans) filter (where step = 'plan') as scans,
    sum(scans) filter (where step = 'plan') as planner_scans
  from (select n, statement, step, index_name, scans - lag(scans) over (partition by index_name order by n) as scans from review.seen) s
  where step <> 'start' group by statement, index_name" > /dev/null

note ""
note "#### 1. Size, filling and use of each index"
note ""
note "| Index | Table | Size | Leaf pages filled | Read by these statements | Only looked at while planning |"
note "|---|---|---|---|---|---|"
table "select i.indexrelname, i.relname, pg_size_pretty(pg_relation_size(i.indexrelid)),
    case when a.amname = 'btree' then (select round(s.avg_leaf_density::numeric) || ' %' from pgstatindex(i.indexrelid::regclass::text) s) else a.amname end,
    coalesce((select string_agg(u.statement, ', ' order by u.statement) from review.used u where u.index_name = i.indexrelname and u.scans > 0), 'none'),
    coalesce((select string_agg(u.statement, ', ' order by u.statement) from review.used u where u.index_name = i.indexrelname and u.scans = 0 and u.planner_scans > 0), '')
  from pg_stat_user_indexes i join pg_class c on c.oid = i.indexrelid join pg_am a on a.oid = c.relam
  where i.schemaname = 'shop' order by pg_relation_size(i.indexrelid) desc"
note ""
note "- all indexes: $(value "select pg_size_pretty(sum(pg_relation_size(indexrelid))) from pg_stat_user_indexes where schemaname = 'shop'"), database: $(value "select pg_size_pretty(pg_database_size('trial'))")"

# ---------------------------------------------------------------------------------------------------------------------
# 2. What each index adds to a write: the same write with all indexes and without one of them, in a transaction that is taken back.
# Three rounds, the medians count. Pages are visits (in memory or from disk) of the statement itself, without the checks of foreign keys.
echo "== writes"
q -c "create table review.cost (id serial, write text, without text, rows int, pages bigint, wal bigint, ms numeric, hot int)" \
  -c "create table review.pending as
      select o.ctid as order_tid, p.ctid as payment_tid
      from shop.orders o join shop.payments p on p.order_id = o.id where o.status = 'pending' order by o.created_at, o.id" \
  -c "analyze review.pending" > /dev/null
pending=$(value "select count(*) from review.pending")

# cost <write> <without> <what to change first> <rows> <table> <statement>
cost() {
  local out pages wal ms hot
  out=$(PGOPTIONS="-c enable_hashjoin=off -c enable_mergejoin=off" q -At -c "begin" -c "$3" -c "explain (analyze, buffers, wal, timing off) $6" \
    -c "select 'HOT ' || coalesce(sum(n_tup_hot_upd), 0) from pg_stat_xact_all_tables where relid = '$5'::regclass" -c "rollback")
  pages=$(echo "$out" | awk '/Buffers: shared/ { sub(/, temp.*/, ""); n = split($0, a, /[ =]/); for (i = 1; i < n; i++) if (a[i] == "hit" || a[i] == "read") s += a[i + 1]; print s + 0; exit }')
  wal=$(echo "$out" | awk '/WAL:/ { n = split($0, a, /[ =]/); for (i = 1; i < n; i++) if (a[i] == "bytes") print a[i + 1]; exit }')
  ms=$(echo "$out" | awk '/Execution Time:/ { print $3 }')
  hot=$(echo "$out" | awk '/^HOT/ { print $2 }')
  [ -n "$pages" ] && [ -n "$wal" ] && [ -n "$ms" ] && [ -n "$hot" ] || { echo "no figures for: $1, $2" >&2; echo "$out" >&2; exit 1; }
  q -c "insert into review.cost (write, without, rows, pages, wal, ms, hot) values ('$1', '$2', $4, $pages, $wal, $ms, $hot)"
}
NOTHING="set local lock_timeout = 0"
without() { case "$2" in *_pkey) echo "alter table $1 drop constraint $2" ;; *) echo "drop index shop.$2" ;; esac; }

ORDER="insert into shop.orders (customer_id, status, total, created_at, updated_at)
  select 1 + (g * 104729::bigint) % (select max(id) from shop.customers), 'pending', 30, t, t
  from (select g, timestamptz '2026-12-18 12:00+00' + g * interval '1 second' as t from generate_series(1, $rows) g) s"
LINE="insert into shop.order_items (order_id, line_no, product_id, quantity, unit_price)
  select (select max(id) from shop.orders) - $rows / 10 + g / 10, 101 + g % 10, 1 + g % 100, 1, 10 from generate_series(10, $rows + 9) g"
PAYMENT="insert into shop.payments (order_id, method, status, amount)
  select (select max(id) from shop.orders) - $rows / 10 + g / 10, 'card', 'authorized', 30 from generate_series(10, $rows + 9) g"
EVENT="insert into shop.events (customer_id, product_id, event_type, session_id, created_at)
  select 1 + g % 500, 1 + g % 100, 'view', md5(g::text)::uuid, timestamptz '2026-12-18 12:00+00' + g * interval '1 second' from generate_series(1, $rows) g"
REVIEW="insert into shop.reviews (product_id, customer_id, rating, title) select 1 + g % 100, 1 + g % 500, 5, 'Good' from generate_series(1, $rows) g"
STATUS="update shop.orders o set status = 'paid', updated_at = now() from review.pending p where o.ctid = p.order_tid"
CAPTURE="update shop.payments y set status = 'captured' from review.pending p where y.ctid = p.payment_tid"

# One index for both uses of the payments, instead of the key and the index on the order
ONE_KEY="alter table shop.payments drop constraint payments_pkey, add constraint payments_pkey primary key (order_id, id)"
for round in 1 2 3; do
  for index in - orders_customer_id_created_at_idx orders_status_created_at_id_idx orders_created_at_idx; do
    change=$NOTHING; [ "$index" = - ] || change=$(without shop.orders "$index")
    cost "a new order" "$index" "$change" "$rows" shop.orders "$ORDER"
    cost "a status change (order)" "$index" "$change" "$pending" shop.orders "$STATUS"
  done
  for index in - payments_pkey payments_order_id_idx; do
    change=$NOTHING; [ "$index" = - ] || change=$(without shop.payments "$index")
    cost "a new payment" "$index" "$change" "$rows" shop.payments "$PAYMENT"
    cost "a status change (payment)" "$index" "$change" "$pending" shop.payments "$CAPTURE"
  done
  for index in - order_items_pkey; do
    change=$NOTHING; [ "$index" = - ] || change=$(without shop.order_items "$index")
    cost "an order line" "$index" "$change" "$rows" shop.order_items "$LINE"
  done
  for index in - events_pkey events_created_at_idx; do
    change=$NOTHING; [ "$index" = - ] || change=$(without shop.events "$index")
    cost "an event" "$index" "$change" "$rows" shop.events "$EVENT"
  done
  for index in - reviews_pkey; do
    change=$NOTHING; [ "$index" = - ] || change=$(without shop.reviews "$index")
    cost "a review" "$index" "$change" "$rows" shop.reviews "$REVIEW"
  done
done

note ""
note "#### 2. What each index adds to a write (per row; medians of 3 rounds of $rows rows, status changes $pending)"
note ""
note "| Write | Without | Pages | WAL bytes | Time (CI), all rows | Updated without index work |"
note "|---|---|---|---|---|---|"
COSTS="select write, without, round(percentile_disc(0.5) within group (order by pages)::numeric / max(rows), 1),
    round(percentile_disc(0.5) within group (order by wal)::numeric / max(rows)), round(percentile_disc(0.5) within group (order by ms)) || ' ms',
    case when write like 'a status%' then round(100.0 * percentile_disc(0.5) within group (order by hot) / max(rows)) || ' %' else '' end
  from review.cost"
table "$COSTS group by write, without order by min(id)"

# ---------------------------------------------------------------------------------------------------------------------
# 3. Ways to save space
echo "== space"
q -c "vacuum shop.orders" -c "vacuum shop.payments" -c "vacuum shop.order_items" -c "vacuum shop.events" -c "vacuum shop.reviews" > /dev/null
latest=$(value "select max(order_id) from shop.payments")
PAYMENTS_OF="explain (analyze, buffers, costs off, timing off) select id, method, status, amount, created_at from shop.payments where order_id = $latest order by id"
SIZE="select pg_size_pretty(pg_relation_size"
note ""
note "#### 3. Space"
note ""
note "- events_pkey: $(value "$SIZE('shop.events_pkey'))"), reviews_pkey: $(value "$SIZE('shop.reviews_pkey'))"), payments_pkey: $(value "$SIZE('shop.payments_pkey'))")"
one=$(q -At -c begin -c "drop index shop.payments_order_id_idx" -c "$ONE_KEY" -c "select 'SIZE ' || pg_size_pretty(pg_relation_size('shop.payments_pkey'))" \
  -c "analyze shop.payments" -c "$PAYMENTS_OF" -c rollback)
echo "$one"
note "- payments, one key on (order_id, id) instead of payments_pkey and payments_order_id_idx ($(value "select pg_size_pretty(pg_relation_size('shop.payments_pkey') + pg_relation_size('shop.payments_order_id_idx'))") together): $(echo "$one" | sed -n 's/^SIZE //p'); the payments of an order: $(echo "$one" | awk '/Buffers: shared/ { print; exit }' | xargs) (today: $(value "$PAYMENTS_OF" | awk '/Buffers: shared/ { print; exit }' | xargs))"
cost "a new payment" "both, one key on (order_id, id) instead" "drop index shop.payments_order_id_idx; $ONE_KEY" "$rows" shop.payments "$PAYMENT"
cost "a status change (payment)" "both, one key on (order_id, id) instead" "drop index shop.payments_order_id_idx; $ONE_KEY" "$pending" shop.payments "$CAPTURE"

# Full leaf pages, for the two tables whose rows never change and always come at the end of the key
for pair in "order_items order_id,line_no" "events id"; do
  set -- $pair
  full=$(q -At -c begin -c "create unique index full_pages on shop.$1 ($2) with (fillfactor = 100)" -c "$SIZE('shop.full_pages'))" -c rollback)
  same=$(q -At -c begin -c "create unique index full_pages on shop.$1 ($2)" -c "$SIZE('shop.full_pages'))" -c rollback)
  note "- $1_pkey: $(value "$SIZE('shop.$1_pkey'))"); built anew $same; with full leaf pages (fillfactor 100) $full"
done

# Room in the pages of payments: a changed payment then stays in its page, and no index has to follow
q -c "create table review.roomy (like shop.payments including all) with (fillfactor = 90)" \
  -c "insert into review.roomy overriding system value select * from shop.payments order by id" -c "vacuum (analyze) review.roomy" \
  -c "create table review.roomy_pending as select y.ctid as tid from review.roomy y join shop.orders o on o.id = y.order_id where o.status = 'pending' order by o.created_at" \
  -c "analyze review.roomy_pending" > /dev/null
cost "a status change (payment)" "nothing, but 10 % room in each page" "$NOTHING" "$pending" review.roomy \
  "update review.roomy y set status = 'captured' from review.roomy_pending p where y.ctid = p.tid"
note "- payments with 10 % room in each page (fillfactor 90): table $(value "$SIZE('review.roomy'))") instead of $(value "$SIZE('shop.payments'))")"
q -c "drop table review.roomy" > /dev/null
note ""
note "| Write | Changed | Pages | WAL bytes | Time (CI), all rows | Updated without index work |"
note "|---|---|---|---|---|---|"
table "$COSTS where id > (select max(id) - 3 from review.cost) group by write, without order by min(id)"

# ---------------------------------------------------------------------------------------------------------------------
# 4. The index of the open orders while the background traffic moves them on. It lists the oldest of a status, so it starts
# where the moved orders were: their entries stay in the index until a VACUUM removes them.
echo "== the open orders"
LIST() { echo "explain (analyze, buffers, costs off, timing off) select id, customer_id, status, total, created_at from shop.orders where status = '$1' order by created_at, id limit 20"; }
q -c "reindex index shop.orders_status_created_at_id_idx" -c "vacuum shop.orders" > /dev/null
pages_of() { q -At -c "$(LIST "$1")" | awk '/Buffers: shared/ { sub(/, temp.*/, ""); n = split($0, a, /[ =]/); for (i = 1; i < n; i++) if (a[i] == "hit" || a[i] == "read") s += a[i + 1]; print s + 0; exit }'; }
lists() { # the first list after the changes and the one after it: the first marks the entries it finds dead
  local status first line="| $1 | $(value "select pg_size_pretty(pg_relation_size('shop.orders_status_created_at_id_idx'))") |"
  for status in pending paid shipped; do first=$(pages_of $status); line="$line $first, then $(pages_of $status) |"; done
  note "$line"
}
note ""
note "#### 4. Pages for a list of the 20 oldest orders of a status, while the traffic moves orders on"
note ""
note "| After | Index size | pending | paid | shipped |"
note "|---|---|---|---|---|"
lists "the index built anew"
changed=0
for n in $(seq 1 "$steps"); do
  for move in "shipped delivered" "paid shipped" "pending paid"; do
    set -- $move
    got=$(value "with u as (update shop.orders set status = '$2', updated_at = now()
      where id in (select id from shop.orders where status = '$1' order by created_at, id limit $step) returning 1) select count(*) from u")
    changed=$((changed + got))
    q -c "$(LIST "$1")" > /dev/null
  done
  if [ $((n % report_every)) = 0 ]; then lists "$changed status changes"; fi
done
started=$SECONDS; q -c "vacuum shop.orders" > /dev/null
lists "a VACUUM of orders ($((SECONDS - started)) s)"
q -c "reindex index shop.orders_status_created_at_id_idx" > /dev/null
lists "a REINDEX"
echo "trial done"
