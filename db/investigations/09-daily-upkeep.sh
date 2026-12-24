#!/usr/bin/env bash
# The trial of a daily upkeep job: what each of its steps costs, and whether its finished lists of the top products are right.
#   1. ANALYZE of the big tables: what PostgreSQL expects of the newest orders before and after it
#   2. The two stored views refreshed: with and without blocking readers, with more memory, and only the last days
#   3. The top 100 products of 7, 30 and 90 days, for two last days: six reports as the app asks them, or one pass per last day
# Loads the whole shop with the data generator (the same seed and PostgreSQL version as the shop's database, so the same rows in the
# same order), then adds what the traffic did since: new orders, and the open generated ones delivered.
# Pages, temporary files and WAL carry over to the shop's database; times don't (other hardware).
#
# Runs only in the db workflow (input trial = 09-daily-upkeep). It drops and creates the database "trial".
set -euo pipefail
cd "$(dirname "$0")/.."

case "${PGHOST:-}" in 127.0.0.1 | localhost) ;; *) echo "refused: this trial runs only against the CI database on 127.0.0.1" >&2; exit 1 ;; esac

# The whole trial on a few thousand rows first: a mistake in it shows in seconds, not after the full load
size="${1:-full}"
if [ "$size" = full ]; then
  echo "== rehearsal with the small data"
  GITHUB_STEP_SUMMARY=/dev/null bash investigations/09-daily-upkeep.sh small > /tmp/rehearsal.log 2>&1 || { tail -40 /tmp/rehearsal.log; exit 1; }
  traffic=18000
else
  traffic=300
fi

# No autovacuum, as on the shop's big tables: it would come between the measurements. No full page images: they depend on the time of
# the last checkpoint, not on the step
psql -X -q -v ON_ERROR_STOP=1 -d postgres \
  -c "drop database if exists trial" -c "create database trial" \
  -c "alter system set effective_cache_size = '358MB'" -c "alter system set jit = off" -c "alter system set autovacuum = off" \
  -c "alter system set full_page_writes = off" -c "alter system set max_wal_size = '8GB'" -c "select pg_reload_conf()" > /dev/null
export PGDATABASE=trial
q() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
value() { q -At -c "$1" | tr -d '\r'; }
summary="${GITHUB_STEP_SUMMARY:-/dev/stdout}"
note() { echo "$*"; echo "$*" >> "$summary"; }

echo "== schema and data ($size)"
bash migrate.sh > /dev/null
started=$SECONDS
export PGOPTIONS="-c synchronous_commit=off -c work_mem=32MB -c client_min_messages=warning"
q -f seed/functions.sql -c "select gen.init('$size')" -c "call gen.load_dimensions()" > /dev/null
loads=()
for step in load_orders load_reviews load_events; do q -c "call gen.$step()" > /dev/null & loads+=($!); done
for load in "${loads[@]}"; do wait "$load"; done
q -c "vacuum (analyze)" -c "select gen.finish()" > /dev/null
# This trial compares the stored view of the daily sales with a table. Migration 0019 made that table: here the view again, as it was
{ echo "drop view shop.mv_daily_sales;"; sed -n '/^create materialized view shop.mv_daily_sales/,/;$/p; /mv_daily_sales_key/p' migrations/0003_views.sql; } | q
unset PGOPTIONS
echo "loaded in $((SECONDS - started)) s"

# The load tests ask for periods that end with the generated data; a person asks for the days until today
DATA_END=$(value "select (ends_at at time zone 'UTC')::date from gen.settings")
TODAY=2026-12-24
products=$(value "select products from gen.settings")
customers=$(value "select customers from gen.settings")

# Since the load: the open generated orders were delivered, and new ones were placed. No ANALYZE followed
for step in "paid pending" "shipped paid" "delivered shipped"; do
  set -- $step
  q -c "update shop.orders set status = '$1', updated_at = updated_at + interval '1 day' where status = '$2'" > /dev/null
done
q -c "with o as (
        insert into shop.orders (customer_id, status, total, created_at, updated_at)
        select 1 + (g * 7919) % $customers, 'delivered', 30, t, t
        from (select g, timestamptz '2026-11-27 07:00+00' + (timestamptz '$TODAY 00:00+00' - timestamptz '2026-11-27 07:00+00') * ((g - 1)::double precision / $traffic) as t
              from generate_series(1, $traffic) g) s
        returning id)
      insert into shop.order_items (order_id, line_no, product_id, quantity, unit_price)
      select o.id, l, 1 + (o.id * 31 + l) % $products, 1, 10 from o cross join generate_series(1, 3) l" \
  -c "select brin_summarize_new_values('shop.orders_created_at_idx')" > /dev/null # autovacuum's work, which is off here

# The app's statements, with their values as $1, $2
statement() {
  python3 - "$1" <<'PY'
import re, sys
sys.path.insert(0, "../app/shop")
import sql
query = next(q for q in vars(sql).values() if isinstance(q, sql.Query) and q.name == sys.argv[1])
names = list(dict.fromkeys(re.findall(r"%\((\w+)\)s", query.body)))
print(" ".join(re.sub(r"%\((\w+)\)s", lambda m: f"${names.index(m[1]) + 1}", query.body).split()))
PY
}
TOP=$(statement top_products)
[[ "$TOP" == *'$1'*'$2'*'$3'* && "$TOP" != *'$4'* ]] || { echo "the statement's values are not start, end and limit any more" >&2; exit 1; }
report() { # first day, last day (not included), number of products: the app's statement with its values
  local text from="timestamptz '$1 00:00+00'" to="timestamptz '$2 00:00+00'"
  text="${TOP//\$1/$from}"; text="${text//\$2/$to}"
  echo "${text//\$3/$3}"
}
day() { value "select date '$1' - $2"; }

# The pages of the whole statement: the first line that names them. Reads to the end, so that nothing upstream breaks off
pages_of() {
  awk '!done && /Buffers: shared/ { line = $0; sub(/,.*/, "", line); done = 1
         while (match(line, /(hit|read)=[0-9]+/)) { part = substr(line, RSTART, RLENGTH); sub(/.*=/, "", part); n += part; line = substr(line, RSTART + RLENGTH) } }
       END { print n + 0 }'
}

# One step, measured with the database's own counters, parallel processes included: pages, temporary files, WAL
counters() { value "select blks_hit + blks_read, blks_read, temp_bytes, (pg_current_wal_insert_lsn() - '0/0')::bigint from pg_stat_database where datname = current_database()"; }
measure() { # label, then what psql runs
  local label="$1" before after from took; shift
  before=$(counters); from=$(date +%s.%N)
  q "$@" -c "select pg_stat_force_next_flush()" > /dev/null
  took=$(awk -v a="$from" -v b="$(date +%s.%N)" 'BEGIN { printf "%.1f", b - a }')
  sleep 0.3 # a parallel process adds its counts when it ends
  after=$(counters)
  note "$(printf '%s|%s\n' "$before" "$after" | awk -F'|' -v l="$label" -v t="$took" \
    '{ printf "| %s | %d | %.0f MB | %.0f MB | %.1f MB | %s s |", l, $5 - $1, ($6 - $2) / 128, ($7 - $3) / 1048576, ($8 - $4) / 1048576, t }')"
}
header() { note ""; note "| $1 | Pages visited | Not in PostgreSQL's memory | Temporary files | WAL | Time here |"; note "|---|---|---|---|---|---|"; }

note "### The daily upkeep, on generated data ($size)"
note ""
note "- database: $(value "select pg_size_pretty(pg_database_size(current_database()))"), $(value "select count(*) from shop.order_items") order lines; $traffic new orders since the load"
note "- lines of the 90 days before $DATA_END: $(value "select count(*) from shop.orders o join shop.order_items i on i.order_id = o.id where o.created_at >= timestamptz '$(day "$DATA_END" 90) 00:00+00' and o.created_at < timestamptz '$DATA_END 00:00+00'"); before $TODAY: $(value "select count(*) from shop.orders o join shop.order_items i on i.order_id = o.id where o.created_at >= timestamptz '$(day "$TODAY" 90) 00:00+00'")"

# ------------------------------------------------------------------------------------------------------------- 1. ANALYZE
newest="from shop.orders where created_at >= timestamptz '$(day "$TODAY" 7) 00:00+00' and created_at < timestamptz '$TODAY 00:00+00'"
expected() { value "explain select id $1" | awk '!done && match($0, / rows=[0-9]+/) { print substr($0, RSTART + 6, RLENGTH - 6); done = 1 }'; }
week_report() { # the app's report of the newest 7 days: its pages into $pages, the plan to the log
  local text; text=$(q -At -c "explain (analyze, buffers) $(report "$(day "$TODAY" 7)" "$TODAY" 10)" | tr -d '\r')
  echo "--- top products of the newest 7 days, $1"; echo "$text"
  pages=$(echo "$text" | pages_of)
}
before_rows=$(expected "$newest"); week_report "before ANALYZE"; before_pages=$pages

header "ANALYZE, one table after the other"
measure "an empty step" -c "select 1"
for table in orders order_items payments events reviews customers products inventory; do measure "$table" -c "analyze shop.$table"; done

week_report "after ANALYZE"
note ""
note "| The newest 7 days | Before ANALYZE | After | Really |"
note "|---|---|---|---|"
note "| Orders PostgreSQL expects | $before_rows | $(expected "$newest") | $(value "select count(*) $newest") |"
note "| Pages for their top 10 products | $before_pages | $pages | |"

# ----------------------------------------------------------------------------------------------------- 2. the stored views
stale=$(value "select max(day) from shop.mv_daily_sales")
header "Stored views"
measure "mv_product_rating, readers not blocked" -c "refresh materialized view concurrently shop.mv_product_rating"
measure "mv_product_rating, readers blocked" -c "refresh materialized view shop.mv_product_rating"
measure "mv_daily_sales, readers not blocked" -c "refresh materialized view concurrently shop.mv_daily_sales"
measure "mv_daily_sales, readers blocked" -c "refresh materialized view shop.mv_daily_sales"
measure "mv_daily_sales, readers not blocked, 32 MB work_mem" -c "set work_mem = '32MB'" -c "refresh materialized view concurrently shop.mv_daily_sales"

# The other way: a table instead of the view, and only its last 35 days again. The generated days, with their full number of orders
q -c "create table shop.trial_days as table shop.mv_daily_sales" -c "alter table shop.trial_days add primary key (day, category_id)" -c "analyze shop.trial_days"
from_day=$(day "$DATA_END" 35)
measure "a table with the same rows, only 35 days again" -c "begin" -c "delete from shop.trial_days where day >= '$from_day' and day < '$DATA_END'" \
  -c "with bounds as materialized (
        select min(id) as low, max(id) as high
        from (select id from shop.orders where created_at >= timestamptz '$from_day 00:00+00' and created_at < timestamptz '$DATA_END 00:00+00' offset 0) placed)
      insert into shop.trial_days
      select (o.created_at at time zone 'UTC')::date, p.category_id, count(distinct o.id), sum(i.quantity), sum(i.quantity * i.unit_price)
      from shop.orders o join shop.order_items i on i.order_id = o.id join shop.products p on p.id = i.product_id
      where o.status not in ('cancelled', 'returned') and o.created_at >= timestamptz '$from_day 00:00+00' and o.created_at < timestamptz '$DATA_END 00:00+00'
        and i.order_id between (select low from bounds) and (select high from bounds)
      group by 1, 2" -c "commit"
different() { value "select count(*) from ((($1) except all ($2)) union all (($2) except all ($1))) d"; }
note ""
note "- newest day in mv_daily_sales: before $stale, after $(value "select max(day) from shop.mv_daily_sales")"
note "- rows that differ between the view and the table with 35 days again: $(different "table shop.mv_daily_sales" "table shop.trial_days")"

# How long a reader waits at most while the smaller view is refreshed, both ways. Not in the table above: the reader reads, too
waits() {
  local flag; flag=$(mktemp)
  ( most=0; n=0
    while [ -e "$flag" ]; do
      a=$(date +%s%N); q -At -c "select average_rating from shop.mv_product_rating where product_id = 1" > /dev/null
      d=$((($(date +%s%N) - a) / 1000000)); n=$((n + 1)); if [ "$d" -gt "$most" ]; then most=$d; fi
    done; echo "$most ms at most ($n readings)" ) > /tmp/waits &
  local reader=$! from; sleep 0.3; from=$(date +%s%N)
  q -c "$1" > /dev/null
  took=$((($(date +%s%N) - from) / 1000000)); rm "$flag"; wait "$reader"
}
waits "refresh materialized view concurrently shop.mv_product_rating"; note "- a reader of mv_product_rating, not blocked: $(cat /tmp/waits), refresh $took ms"
waits "refresh materialized view shop.mv_product_rating"; note "- a reader of mv_product_rating, blocked: $(cat /tmp/waits), refresh $took ms"

# ---------------------------------------------------------------------------------------------------- 3. the finished lists
q -c "create table shop.trial_lists (
        way text, end_day date, days integer, rank integer, product_id integer not null, units bigint not null, revenue numeric not null,
        primary key (way, end_day, days, rank))"
six() { # last day: three reports as the app asks them, with 100 products
  for days in 7 30 90; do
    echo "insert into shop.trial_lists select 'six', '$1', $days, row_number() over (order by revenue desc, product_id), product_id, units, revenue
          from ($(report "$(day "$1" "$days")" "$1" 100)) t;"
  done
}
one() { # last day: the lines of 90 days read once, summed for all three periods at the same time
  local end="timestamptz '$1 00:00+00'" sums="" arms="" days
  for days in 7 30 90; do
    sums+=", sum(i.quantity) filter (where o.created_at >= $end - interval '$days days') as units_$days"
    sums+=", sum(i.quantity * i.unit_price) filter (where o.created_at >= $end - interval '$days days') as revenue_$days"
    arms+="${arms:+ union all }select $days as days, row_number() over (order by revenue desc, product_id) as rank, t.* from (
             select product_id, units_$days as units, revenue_$days as revenue from sums where revenue_$days is not null
             order by revenue desc, product_id limit 100) t"
  done
  echo "with bounds as materialized (
          select min(id) as low, max(id) as high
          from (select id from shop.orders where created_at >= $end - interval '90 days' and created_at < $end offset 0) placed),
        sums as materialized (
          select i.product_id $sums
          from shop.orders o join shop.order_items i on i.order_id = o.id
          where o.created_at >= $end - interval '90 days' and o.created_at < $end and o.status not in ('cancelled', 'returned')
            and i.order_id between (select low from bounds) and (select high from bounds)
          group by i.product_id)
        insert into shop.trial_lists select 'one', '$1', l.* from ($arms) l;"
}
header "Finished lists: 100 products each for 7, 30 and 90 days"
for end in "$DATA_END" "$TODAY"; do
  measure "until $end, three reports" -c "$(six "$end")"
  for memory in 4 16 32; do
    q -c "delete from shop.trial_lists where way = 'one' and end_day = '$end'"
    measure "until $end, one pass, $memory MB work_mem" -c "set work_mem = '${memory}MB'" -c "$(one "$end")"
  done
done
echo "--- one pass until $DATA_END"
q -At -c "explain (costs off) $(one "$DATA_END")"

# Is a finished list the same as the report? Every product, its place and its sums
list() { echo "select end_day, days, rank, product_id, units, revenue from shop.trial_lists where way = '$1'"; }
note ""
note "- places in the lists: $(value "select count(*) from ($(list one)) l"); different from the app's report: $(different "$(list six)" "$(list one)")"
text=$(q -At -c "analyze shop.trial_lists" -c "explain (analyze, buffers) select l.product_id, p.name, l.units, l.revenue
  from shop.trial_lists l join shop.products p on p.id = l.product_id
  where l.way = 'one' and l.end_day = '$DATA_END' and l.days = 90 and l.rank <= 10 order by l.rank" | tr -d '\r')
echo "--- reading a finished list"; echo "$text"
note "- pages to read the first 10 of a finished list, names included: $(echo "$text" | pages_of)"
note "- size of the lists: $(value "select pg_size_pretty(pg_total_relation_size('shop.trial_lists'))") with all ways tried"

[ "$(value "select count(*) from ($(list one)) l")" -gt 0 ] || { echo "no finished lists" >&2; exit 1; }
[ "$(different "$(list six)" "$(list one)")" = 0 ] || { echo "the finished lists differ from the report" >&2; exit 1; }
echo "trial done"
