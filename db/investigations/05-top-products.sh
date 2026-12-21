#!/usr/bin/env bash
# Investigation 5, the trial: what makes the top products of a period cheaper. Indexes on orders and order_items, three
# other ways to write the statement, a lower random_page_cost and more work_mem, each for a week, a month and a quarter.
# Builds customers, products, orders, their lines and payments with the data generator (the same seed and PostgreSQL version
# as the shop's database, so the same rows in the same order), adds the orders placed by the traffic since, and measures
# twice: right after a VACUUM, as the generator left the shop's database, and after the status changes that the background
# traffic makes on the open orders (they lie in the last month of the generated data), which a VACUUM has not followed.
# Pages per call and sizes carry over to the shop's database; times don't (other hardware).
#
# Runs only in the db workflow (input trial = 05-top-products). It drops and creates the database "trial".
set -euo pipefail
cd "$(dirname "$0")/.."

case "${PGHOST:-}" in 127.0.0.1 | localhost) ;; *) echo "refused: this trial runs only against the CI database on 127.0.0.1" >&2; exit 1 ;; esac

psql -X -q -v ON_ERROR_STOP=1 -d postgres \
  -c "drop database if exists trial" -c "create database trial" \
  -c "alter system set effective_cache_size = '358MB'" -c "alter system set jit = off" -c "select pg_reload_conf()" > /dev/null
export PGDATABASE=trial
q() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
value() { q -At -c "$1" | tr -d '\r'; }
summary="${GITHUB_STEP_SUMMARY:-/dev/stdout}"
note() { echo "$*"; echo "$*" >> "$summary"; }
seconds() { awk -v a="$1" -v b="$(date +%s.%N)" 'BEGIN { printf "%.1f s", b - a }'; }

echo "== schema and generated orders"
bash migrate.sh > /dev/null
# The index this trial led to is a migration now: removed, so that "none" means none
q -c "drop index if exists shop.orders_created_at_idx" > /dev/null
# Without the limit that a later migration set: autovacuum would come between the measurements
q -c "alter table shop.orders reset (autovacuum_vacuum_scale_factor, autovacuum_vacuum_threshold)"
started=$(date +%s.%N)
PGOPTIONS="-c synchronous_commit=off -c work_mem=32MB -c client_min_messages=warning" q -f seed/functions.sql \
  -c "select gen.init('full')" -c "call gen.load_dimensions()" -c "call gen.load_orders()" > /dev/null
echo "generated in $(seconds "$started")"

# The traffic's orders since the load: about 14,000 on 16 working days, 3 lines each, still open, after the generated ones
q -c "select setval(pg_get_serial_sequence('shop.orders', 'id'), (select max(id) from shop.orders))" \
  -c "with o as (
        insert into shop.orders (customer_id, status, total, created_at, updated_at)
        select 1 + (g * 7919) % 500000, 'pending', 30, t, t
        from (select g, timestamptz '2026-11-27 07:00+00' + interval '21 days' * (g::double precision / 14000) as t
              from generate_series(1, 14000) g) s
        returning id)
      insert into shop.order_items (order_id, line_no, product_id, quantity, unit_price)
      select o.id, l, 1 + (o.id * 31 + l) % 100000, 1, 10 from o cross join generate_series(1, 3) l" \
  -c "vacuum (analyze)" -c "create extension if not exists pg_visibility" > /dev/null

read -r -d '' ORIGINAL <<'SQL' || true
select i.product_id, p.name, sum(i.quantity) as units, sum(i.quantity * i.unit_price) as revenue
from shop.orders o
join shop.order_items i on i.order_id = o.id
join shop.products p on p.id = i.product_id
where o.created_at >= $1 and o.created_at < $2
  and o.status not in ('cancelled', 'returned')
group by i.product_id, p.name
order by revenue desc, i.product_id
limit $3
SQL
# Sum the lines per product first and look up the names of the ten only: the group is a number, not a number and a name
read -r -d '' GROUPED <<'SQL' || true
select t.product_id, p.name, t.units, t.revenue
from (
  select i.product_id, sum(i.quantity) as units, sum(i.quantity * i.unit_price) as revenue
  from shop.orders o
  join shop.order_items i on i.order_id = o.id
  where o.created_at >= $1 and o.created_at < $2
    and o.status not in ('cancelled', 'returned')
  group by i.product_id
  order by revenue desc, i.product_id
  limit $3
) t
join shop.products p on p.id = t.product_id
order by t.revenue desc, t.product_id
SQL
# The same, and the lines only between the lowest and the highest order number of the period: always right, cheap only
# while order numbers grow with time, because then that range of order_items' primary key is one stretch of the table
read -r -d '' RANGED <<'SQL' || true
select t.product_id, p.name, t.units, t.revenue
from (
  select i.product_id, sum(i.quantity) as units, sum(i.quantity * i.unit_price) as revenue
  from shop.orders o
  join shop.order_items i on i.order_id = o.id
  where o.created_at >= $1 and o.created_at < $2
    and o.status not in ('cancelled', 'returned')
    and i.order_id between (select min(id) from shop.orders where created_at >= $1 and created_at < $2)
                       and (select max(id) from shop.orders where created_at >= $1 and created_at < $2)
  group by i.product_id
  order by revenue desc, i.product_id
  limit $3
) t
join shop.products p on p.id = t.product_id
order by t.revenue desc, t.product_id
SQL
# The same range, its two ends found in one pass over the period's orders. Written as min(id) of a plain table, PostgreSQL
# looks for the lowest order number by walking the primary key from order 1 until an order lies in the period (it doesn't
# know that order numbers grow with time); "offset 0" keeps the inner select apart, so the ends come from the time index
read -r -d '' BOUNDED <<'SQL' || true
with b as materialized (
  select min(id) as low, max(id) as high
  from (select id from shop.orders where created_at >= $1 and created_at < $2 offset 0) w
)
select t.product_id, p.name, t.units, t.revenue
from (
  select i.product_id, sum(i.quantity) as units, sum(i.quantity * i.unit_price) as revenue
  from shop.orders o
  join shop.order_items i on i.order_id = o.id
  where o.created_at >= $1 and o.created_at < $2
    and o.status not in ('cancelled', 'returned')
    and i.order_id between (select low from b) and (select high from b)
  group by i.product_id
  order by revenue desc, i.product_id
  limit $3
) t
join shop.products p on p.id = t.product_id
order by t.revenue desc, t.product_id
SQL
# The same range with its two ends as values ($4 and $5), as the app would send them after asking for them first: a range
# between two subquery results is guessed as 0.5 % of the table, a range between two values is read from the statistics
read -r -d '' LITERAL <<'SQL' || true
select t.product_id, p.name, t.units, t.revenue
from (
  select i.product_id, sum(i.quantity) as units, sum(i.quantity * i.unit_price) as revenue
  from shop.orders o
  join shop.order_items i on i.order_id = o.id
  where o.created_at >= $1 and o.created_at < $2
    and o.status not in ('cancelled', 'returned')
    and i.order_id between $4 and $5
  group by i.product_id
  order by revenue desc, i.product_id
  limit $3
) t
join shop.products p on p.id = t.product_id
order by t.revenue desc, t.product_id
SQL
declare -A QUERY=([original]="$ORIGINAL" [grouped]="$GROUPED" [ranged]="$RANGED" [bounded]="$BOUNDED" [literal]="$LITERAL")
QUERIES=(original grouped ranged bounded literal)
# Every statement takes the same five values: start, end, how many, lowest and highest order number of the period

declare -A WINDOW=(
  ["7 days"]="'2026-10-25', '2026-11-01'"
  ["30 days"]="'2026-10-02', '2026-11-01'"
  ["90 days"]="'2026-08-03', '2026-11-01'"
)
WINDOWS=("7 days" "30 days" "90 days")
in_window() { echo "created_at >= (array[${WINDOW[$1]}]::timestamptz[])[1] and created_at < (array[${WINDOW[$1]}]::timestamptz[])[2]"; }
# The ends of each period's range (status changes keep the order numbers, so they hold for both states)
declare -A BOUNDS
for w in "${WINDOWS[@]}"; do
  BOUNDS[$w]=$(value "select format('%s, %s', min(id), max(id)) from (select id from shop.orders where $(in_window "$w") offset 0) s")
done

# The statements give the same ten products: functions, so that EXCEPT can compare them
for name in "${QUERIES[@]}"; do
  q -c "create function top_$name(timestamptz, timestamptz, bigint, bigint, bigint)
        returns table (pid bigint, pname text, punits bigint, prevenue numeric) language sql stable as \$f\$ ${QUERY[$name]} \$f\$" > /dev/null
done

note "### Investigation 5: top products of a period, on generated data"
note ""
note "$(value "select format('orders %s rows, %s pages, table %s, primary key %s; order_items %s rows, %s pages, table %s, primary key %s',
  o.reltuples::bigint, o.relpages, pg_size_pretty(pg_table_size(o.oid)), pg_size_pretty(pg_relation_size('shop.orders_pkey')),
  i.reltuples::bigint, i.relpages, pg_size_pretty(pg_table_size(i.oid)), pg_size_pretty(pg_relation_size('shop.order_items_pkey')))
  from pg_class o, pg_class i where o.oid = 'shop.orders'::regclass and i.oid = 'shop.order_items'::regclass")"
note "- correlation with the order on disk: orders.created_at $(value "select round(correlation::numeric, 4) from pg_stats where schemaname = 'shop' and tablename = 'orders' and attname = 'created_at'"), order_items.order_id $(value "select round(correlation::numeric, 4) from pg_stats where schemaname = 'shop' and tablename = 'order_items' and attname = 'order_id'")"
for w in "${WINDOWS[@]}"; do
  note "- $w: $(value "select format('%s orders (%s open, %s cancelled or returned), %s lines between their lowest and highest order number (%s to %s)',
    count(*), count(*) filter (where status in ('pending', 'paid', 'shipped')), count(*) filter (where status in ('cancelled', 'returned')),
    (select count(*) from shop.order_items i where i.order_id between min(o.id) and max(o.id)), min(id), max(id))
    from shop.orders o where $(in_window "$w")")"
  for name in grouped ranged bounded literal; do
    args="${WINDOW[$w]}, 10, ${BOUNDS[$w]}"
    differ=$(value "select count(*) from ((select * from top_original($args) except all select * from top_$name($args))
      union all (select * from top_$name($args) except all select * from top_original($args))) d")
    [ "$differ" = "0" ] || { echo "$name gives other products than the original for $w ($differ rows differ)" >&2; exit 1; }
  done
done
note "- the grouped, the ranged, the bounded and the literal statement give the same ten products as the original in every window"

# One plan: printed in full to the log (stderr), its line of the table to stdout. Pages and temporary pages are the top
# node's (workers included); heap fetches are summed over the plan's index-only scans.
plan() {
  local label="$1" name="$2" window="$3" extra="${4:-set plan_cache_mode = auto}" text first pages temp fetches ms scans
  text=$(q -At -c "prepare top(timestamptz, timestamptz, bigint, bigint, bigint) as ${QUERY[$name]}" -c "$extra" \
    -c "explain (analyze, buffers, settings) execute top(${WINDOW[$window]}, 10, ${BOUNDS[$window]})")
  { echo "--- $label, $name, $window"; echo "$text"; } >&2
  # awk, not grep: a plan without heap fetches or temporary pages must give 0, not end the script (pipefail)
  first=$(echo "$text" | awk '/Buffers: shared/ { print; exit }')
  pages=$(echo "$first" | awk 'match($0, /shared[^,]*/) { n = split(substr($0, RSTART, RLENGTH), a, /[ =]/)
    for (i = 1; i < n; i++) if (a[i] == "hit" || a[i] == "read") s += a[i + 1] } END { print s + 0 }')
  temp=$(echo "$first" | awk 'match($0, /temp[^,]*/) { n = split(substr($0, RSTART, RLENGTH), a, /[ =]/)
    for (i = 1; i < n; i++) if (a[i] == "written") s += a[i + 1] } END { print s + 0 }')
  fetches=$(echo "$text" | awk 'match($0, /Heap Fetches: [0-9]+/) { s += substr($0, RSTART + 14, RLENGTH - 14) } END { print s + 0 }')
  ms=$(echo "$text" | awk 'match($0, /Execution Time: [0-9.]+/) { print substr($0, RSTART + 16, RLENGTH - 16) }')
  scans=$(echo "$text" | { grep -oE '(Seq Scan|Index Only Scan|Bitmap Index Scan|Index Scan|Bitmap Heap Scan)( using [a-z_]+)? on [a-z_]+' || true; } \
    | sed -E 's/ using ([a-z_]+)/ (\1)/' | sort -u | paste -sd ';' - | sed 's/;/; /g')
  echo "| $label | $name | $window | $pages | $temp | $fetches | $scans | $ms ms |"
}

# Candidates: A finds the period's orders, B also answers from the index what the join needs of an order, C adds an index
# with everything the sum needs of a line, D is a BRIN index (orders are written in time order, but their status changes)
build() {
  local key="$1"
  export PGOPTIONS="-c maintenance_work_mem=16MB -c max_parallel_maintenance_workers=0"
  case "$key" in
    none) ;;
    A) q -c "create index concurrently trial_orders_time on shop.orders (created_at)" ;;
    B) q -c "create index concurrently trial_orders_time on shop.orders (created_at) include (status, id)" ;;
    C) q -c "create index concurrently trial_orders_time on shop.orders (created_at) include (status, id)" \
         -c "create index concurrently trial_items on shop.order_items (order_id) include (product_id, quantity, unit_price)" ;;
    D) q -c "create index concurrently trial_orders_time on shop.orders using brin (created_at)" ;;
  esac
  unset PGOPTIONS
  [ "$(value "select count(*) from pg_index where indexrelid::regclass::text like 'shop.trial_%' and not indisvalid")" = "0" ] \
    || { echo "$key: an index is not valid" >&2; exit 1; }
}
drop_all() { q -c "drop index concurrently if exists shop.trial_orders_time" -c "drop index concurrently if exists shop.trial_items" > /dev/null; }
sizes() { value "select coalesce(string_agg(format('%s %s', c.relname, pg_size_pretty(pg_relation_size(c.oid))), ', ' order by c.relname), '-')
  from pg_class c where c.relnamespace = 'shop'::regnamespace and c.relname like 'trial_%' and c.relkind = 'i'"; }

# Visibility of the pages that hold the 30-day window's orders: an index-only scan reads the table for every page that is not all-visible
visible() { value "select format('%s of %s pages all-visible', count(*) filter (where v.all_visible), count(*))
  from pg_visibility_map('shop.orders') v
  where v.blkno between (select min((ctid::text::point)[0])::bigint from shop.orders where $(in_window "30 days"))
                    and (select max((ctid::text::point)[0])::bigint from shop.orders where $(in_window "30 days"))"; }

# Each candidate in turn: build it, run every statement for every window and once with one plan for all values, drop it.
# The two tables of a state are written when it is done, so that their lines don't mix.
measure() {
  local state="$1" key name w started row
  local -a built=() rows=()
  note ""
  note "#### $state"
  note ""
  note "- orders of the 30-day window: $(visible)"
  for key in none A B C D; do
    started=$(date +%s.%N); build "$key"
    built+=("| $key | $(sizes) | $(seconds "$started") |")
    for name in "${QUERIES[@]}"; do
      for w in "${WINDOWS[@]}"; do rows+=("$(plan "$key" "$name" "$w")"); done
      rows+=("$(plan "$key, one plan for all values" "$name" "30 days" "set plan_cache_mode = force_generic_plan")")
    done
    # random_page_cost 4 (the default; the shop's parameter group leaves it) prices a read out of order as 4 reads in order: with 1.1 (common for
    # SSDs) the planner may look up each order's lines through order_items' primary key instead of reading the whole table
    if [ "$key" = B ]; then
      for name in original grouped; do
        for w in "${WINDOWS[@]}"; do rows+=("$(plan "$key, random_page_cost 1.1" "$name" "$w" "set random_page_cost = 1.1")"); done
      done
      # work_mem 4 MB (the default): sums of up to 100,000 products don't fit, so the lines are sorted on disk first
      for name in bounded literal; do
        for w in "${WINDOWS[@]}"; do rows+=("$(plan "$key, work_mem 32MB" "$name" "$w" "set work_mem = '32MB'")"); done
      done
    fi
    drop_all
  done
  note ""
  note "| Index | Size | Build (CI) |"
  note "|---|---|---|"
  for row in "${built[@]}"; do note "$row"; done
  note ""
  note "| Index | Statement | Window | Pages | Temp written | Heap fetches | Scans | Time (CI) |"
  note "|---|---|---|---|---|---|---|---|"
  for row in "${rows[@]}"; do note "$row"; done
}

measure "Right after a VACUUM (as the generator left the shop's database)"

# The background traffic moves the open orders on, oldest first: pending -> paid -> shipped -> delivered. Each change is a new
# version of the row, and the page it leaves is no longer all-visible. No VACUUM follows (autovacuum's limit for orders is
# about a million changes, and the counters start at zero every evening).
started=$(date +%s.%N)
changed=0
for step in "paid pending" "shipped paid" "delivered shipped"; do
  set -- $step
  n=$(value "with u as (update shop.orders set status = '$1', updated_at = updated_at + interval '1 day'
              where status = '$2' and created_at < '2026-11-01' returning 1) select count(*) from u")
  changed=$((changed + n))
done
note ""
note "- status changes of the open generated orders, as the background traffic makes them: $changed in $(seconds "$started")"
measure "After the status changes, without a VACUUM"

[ "$(value "select count(*) from pg_class where relnamespace = 'shop'::regnamespace and relname like 'trial_%'")" = "0" ] \
  || { echo "an index was left behind" >&2; exit 1; }
echo "trial done"
