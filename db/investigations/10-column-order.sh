#!/usr/bin/env bash
# Investigation 9, the trial: which column of an index comes first, how a condition must be written so that an index can be used, and
# when a GIN index pays for the product search.
# Loads the shop's orders, products and reviews with the data generator (the same seed and PostgreSQL version as the shop's database, so
# the same rows in the same order), builds one index after the other and asks the same questions each time. Where the app has a statement
# for a question, it comes from app/shop/sql.py. Pages, WAL and sizes carry over to the shop's database; times don't (other hardware).
#
# Runs only in the db workflow (input trial = 10-column-order). It drops and creates the database "trial".
set -euo pipefail
cd "$(dirname "$0")/.."

case "${PGHOST:-}" in 127.0.0.1 | localhost) ;; *) echo "refused: this trial runs only against the CI database on 127.0.0.1" >&2; exit 1 ;; esac

# The whole trial on a few thousand rows first: a mistake in it shows in seconds, not after the full load
size="${1:-full}"
if [ "$size" = full ]; then
  echo "== rehearsal with the small data"
  GITHUB_STEP_SUMMARY=/dev/null bash investigations/10-column-order.sh small > /tmp/rehearsal.log 2>&1 || { tail -40 /tmp/rehearsal.log; exit 1; }
  added=20000 changed=1000
else
  added=200 changed=20
fi

# No autovacuum: an ANALYZE of its own in the middle would blur the comparison. No full page images: they depend on the time of the last
# checkpoint, not on the index
psql -X -q -v ON_ERROR_STOP=1 -d postgres \
  -c "drop database if exists trial" -c "create database trial" \
  -c "alter system set effective_cache_size = '358MB'" -c "alter system set jit = off" -c "alter system set autovacuum = off" \
  -c "alter system set full_page_writes = off" -c "alter system set max_wal_size = '8GB'" -c "select pg_reload_conf()" > /dev/null
export PGDATABASE=trial PGTZ=UTC
q() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
value() { q -At -c "$1" | tr -d '\r'; }
summary="${GITHUB_STEP_SUMMARY:-/dev/stdout}"
note() { echo "$*"; [ "$summary" = /dev/stdout ] || echo "$*" >> "$summary"; }

echo "== schema and data ($size)"
bash migrate.sh > /dev/null
q -c "create extension if not exists pg_trgm" > /dev/null
# Only the keys: every index is measured alone
q -At -c "select format('drop index %s;', indexrelid::regclass) from pg_index
          where indrelid in ('shop.orders'::regclass, 'shop.products'::regclass) and not indisunique" | q > /dev/null
started=$SECONDS
export PGOPTIONS="-c synchronous_commit=off -c work_mem=32MB -c client_min_messages=warning"
q -f seed/functions.sql -c "select gen.init('$size')" -c "call gen.load_dimensions()" > /dev/null
q -c "call gen.load_orders()" > /dev/null & orders_job=$!
q -c "call gen.load_reviews()" > /dev/null & reviews_job=$!
wait "$orders_job"; wait "$reviews_job"
q -c "refresh materialized view shop.mv_product_rating" \
  -c "select setval(pg_get_serial_sequence('shop.orders', 'id'), (select max(id) from shop.orders))" \
  -c "select setval(pg_get_serial_sequence('shop.products', 'id'), (select max(id) from shop.products))" -c "vacuum (analyze)" > /dev/null
unset PGOPTIONS
echo "loaded in $((SECONDS - started)) s"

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
HISTORY="prepare lookup(integer, integer, integer) as $(statement order_history)"
BY_STATUS="prepare lookup(text, integer) as $(statement orders_by_status)"
SEARCH="prepare lookup(text, integer, jsonb, integer, integer) as $(statement product_search)"
MONTH_OF="prepare lookup(integer, timestamptz, timestamptz) as select count(*), sum(total) from shop.orders where customer_id = \$1 and created_at >= \$2 and created_at < \$3"
PERIOD="prepare lookup(timestamptz, timestamptz) as select count(*), sum(total) from shop.orders where created_at >= \$1 and created_at < \$2"
printf '%s\n' "$HISTORY" "$BY_STATUS" "$SEARCH"

pages_of() { grep -m1 'Buffers: shared' | grep -o 'shared[^,]*' | grep -o '\(hit\|read\)=[0-9]*' | cut -d= -f2 | awk '{ s += $1 } END { print s + 0 }'; }
# The steps that read or sort, with their index; without the join to the ratings, which is the same everywhere
nodes_of() { grep '  (cost=' | sed -E 's/^ *(-> +)?//; s/  \(cost=.*//' | grep -E 'Scan|Sort|BitmapAnd|BitmapOr|Merge Append' | grep -vE 'mv_product_rating|Subquery' \
  | sed -E 's/ on (orders|products)( [a-z_0-9]+)?$//; s/ using / /; s/Bitmap Index Scan on /Bitmap Index Scan /' | awk '!seen[$0]++' | paste -sd, - | sed 's/,/, /g'; }

# One question: the whole plan to the log; its pages into $pages, its steps into $nodes, how often an index was entered into $searches, and all of it into $cell
ask() { # label, prepare, values, optionally the values of five calls before it: after those PostgreSQL may keep one plan for all values
  local text before=()
  if [ -n "${4:-}" ]; then
    before=(-c '\o /dev/null'); for _ in 1 2 3 4 5; do before+=(-c "execute lookup($4)"); done; before+=(-c '\o')
  fi
  text=$(q -At -c "$2" "${before[@]}" -c "explain (analyze, buffers) execute lookup($3)" | tr -d '\r')
  echo "--- $1, lookup($3)${4:+, after five times lookup($4)}"; echo "$text"
  figures "$1" "$text"
}
figures() { # label, plan
  pages=$(echo "$2" | pages_of); nodes=$(echo "$2" | nodes_of)
  searches=$(echo "$2" | awk '/Index Searches:/ { s += $3 } END { print s + 0 }')
  [ -n "$pages" ] && [ -n "$nodes" ] || { echo "no figures in the plan of: $1" >&2; exit 1; }
  cell="$pages: $nodes"
}

build() { # name, definition: as a migration on the shop's database builds it; sets $built and $bytes
  local from; from=$(date +%s.%N)
  PGOPTIONS="-c maintenance_work_mem=16MB -c max_parallel_maintenance_workers=0" q -c "create index concurrently $1 on shop.$2"
  built=$(awk -v a="$from" -v b="$(date +%s.%N)" 'BEGIN { printf "%.1f s", b - a }')
  [ "$(value "select indisvalid from pg_index where indexrelid = 'shop.$1'::regclass")" = t ] || { echo "$1 is not valid" >&2; exit 1; }
  bytes=$(value "select pg_size_pretty(pg_relation_size('shop.$1'))")
}
drop() { local name; for name in "$@"; do q -c "drop index concurrently shop.$name"; done; }

# What an index adds to a write that is taken back: the statement's own pages and WAL per row, without the foreign keys' checks. The VACUUM
# removes the rows again. By itself it leaves their index entries when only a few pages hold dead rows, and the next question would read those
write_cost() { # label, rows, table, statement; sets $cost
  local text
  text=$(q -At -c "begin" -c "explain (analyze, buffers, wal) $4" -c "rollback" | tr -d '\r')
  echo "--- write: $1"; echo "$text"
  cost="$(awk -v n="$(echo "$text" | pages_of)" -v of="$2" 'BEGIN { printf "%.1f", n / of }') pages, $(echo "$text" | grep -m1 'WAL:' | grep -o 'bytes=[0-9]*' | awk -F= -v of="$2" '{ printf "%.0f", $2 / of }') bytes"
  q -c "vacuum (index_cleanup on) shop.$3"
}
as_before() { # pages, label, prepare, values: a question from before the write test must not read more now (a new page or two of the table is fine)
  ask "$2, again" "$3" "$4"
  [ "$pages" -le $(($1 + $1 / 100 + 5)) ] || { echo "the write test left something behind: $2 read $1 pages, now $pages" >&2; exit 1; }
}

customers=$(value "select customers from gen.settings"); products=$(value "select products from gen.settings")
large=1; middle=6; small=$((customers / 2))
month="'2026-09-01', '2026-10-01'"; week="'2026-10-05', '2026-10-12'"; day="'2026-10-07', '2026-10-08'"

note "### Investigation 9: column order, conditions and GIN, on generated data ($size)"
note ""
note "- orders: $(value "select count(*) from shop.orders"), $(value "select relpages from pg_class where oid = 'shop.orders'::regclass") pages; customers with orders: $(value "select count(distinct customer_id) from shop.orders"), statuses: $(value "select count(distinct status) from shop.orders")"
note "- orders of the large customer ($large): $(value "select count(*) from shop.orders where customer_id = $large"), of the middle one ($middle): $(value "select count(*) from shop.orders where customer_id = $middle"), of the small one ($small): $(value "select count(*) from shop.orders where customer_id = $small")"
note "- orders in September: $(value "select count(*) from shop.orders where created_at >= '2026-09-01' and created_at < '2026-10-01'"), in the week: $(value "select count(*) from shop.orders where created_at >= '2026-10-05' and created_at < '2026-10-12'"), on the day: $(value "select count(*) from shop.orders where created_at >= '2026-10-07' and created_at < '2026-10-08'")"
note ""
note "Each cell: pages read, then the plan."

# --------------------------------------------------------------------------------------------- 1. the customer first, or the date first
note ""
note "#### 1. The customer first, or the date first"
note ""
note "| Index on orders | Size | Build | Newest 20 of the middle customer | Of the small one | Of the large one | September of the large customer | September of the middle one | All orders of a week | Per new order |"
note "|---|---|---|---|---|---|---|---|---|---|"
NEW_ORDERS="insert into shop.orders (customer_id, status, total, created_at)
  select gen.pick_customer(1, 97, g, $customers), 'pending', 30, timestamptz '2026-11-27 07:00+00' + interval '1 minute' * g from generate_series(1, $added) g"
order_row() { # label, size, build
  local cells="" c first
  for c in $middle $small $large; do ask "orders, $1, newest of customer $c" "$HISTORY" "$c, 20, 0"; cells+=" $cell |"; done; first=$pages
  for c in $large $middle; do ask "orders, $1, September of customer $c" "$MONTH_OF" "$c, $month"; cells+=" $cell |"; done
  ask "orders, $1, a week" "$PERIOD" "$week"; cells+=" $cell |"
  write_cost "$1, $added new orders" "$added" orders "$NEW_ORDERS"
  as_before "$first" "orders, $1, newest of customer $large" "$HISTORY" "$large, 20, 0"
  note "| $1 | $2 | $3 |$cells $cost |"
}
order_row none "" ""
build customer_date "orders (customer_id, created_at)"; order_row "(customer_id, created_at)" "$bytes" "$built"
build date_brin "orders using brin (created_at) with (pages_per_range = 128)"; order_row "the same and BRIN (created_at), as in the shop" "+ $bytes" "$built"
drop customer_date date_brin
build date_customer "orders (created_at, customer_id)"; order_row "(created_at, customer_id)" "$bytes" "$built"
drop date_customer

# ------------------------------------------------------------------------ 2. no condition on the first column: PostgreSQL 18's skip scan
note ""
note "#### 2. No condition on the first column"
note ""
note "| Index on orders | Size | All orders of a day | Index entered | All orders of a week | Index entered | The 20 oldest pending orders | Index entered |"
note "|---|---|---|---|---|---|---|---|"
skip_row() { # label, size
  local cells=""
  ask "skip, $1, a day" "$PERIOD" "$day"; cells+=" $cell | $searches |"
  ask "skip, $1, a week" "$PERIOD" "$week"; cells+=" $cell | $searches |"
  ask "skip, $1, oldest pending" "$BY_STATUS" "'pending', 20"; cells+=" $cell | $searches |"
  note "| $1 | $2 |$cells"
}
skip_row none ""
for columns in "created_at" "status, created_at" "created_at, status" "customer_id, created_at"; do
  build trial_idx "orders ($columns)"; skip_row "($columns)" "$bytes"; drop trial_idx
done

# ----------------------------------------------------------------------------------------------- 3. the same question, written differently
build customer_date "orders (customer_id, created_at)"
build open_orders "orders (status, created_at, id) where status <> 'delivered'"
build date_brin "orders using brin (created_at) with (pages_per_range = 128)"
note ""
note "#### 3. The same question, written differently, with the shop's indexes"
note ""
note "| Question | Condition | Pages and plan |"
note "|---|---|---|"
ask_plain() { # question, condition, statement
  local text
  text=$(q -At -c "explain (analyze, buffers) $3" | tr -d '\r')
  echo "--- written: $1, $2"; echo "$text"
  figures "$1, $2" "$text"
  note "| $1 | \`$2\` | $cell |"
}
same() { # question, two statements that must return the same rows
  [ "$(value "select count(*) from (($2) except all ($3)) d")$(value "select count(*) from (($3) except all ($2)) d")" = 00 ] || { echo "not the same answer: $1" >&2; exit 1; }
}
COLUMNS="select id, status, total, created_at from shop.orders where"
RANGE="created_at >= '2026-10-07' and created_at < '2026-10-08'"
same "a day" "$COLUMNS $RANGE" "$COLUMNS created_at::date = '2026-10-07'"
ask_plain "The orders of a day" "$RANGE" "$COLUMNS $RANGE"
ask_plain "The orders of a day" "created_at::date = '2026-10-07'" "$COLUMNS created_at::date = '2026-10-07'"
NEWEST="order by created_at desc, id desc limit 20"
same "a customer" "$COLUMNS customer_id = $middle" "$COLUMNS customer_id = $middle::numeric"
ask_plain "A customer's newest orders" "customer_id = $middle" "$COLUMNS customer_id = $middle $NEWEST"
ask_plain "A customer's newest orders" "customer_id = $middle::numeric" "$COLUMNS customer_id = $middle::numeric $NEWEST"
OLDEST="order by created_at, id limit 20"
OPEN="status in ('pending', 'paid', 'shipped')"
each() { echo "(select id, status, total, created_at from shop.orders where status = '$1' $OLDEST)"; }
APART="select * from ($(each pending) union all $(each paid) union all $(each shipped)) o $OLDEST"
same "open orders" "$COLUMNS $OPEN $OLDEST" "$APART"
same "open orders, left out" "$COLUMNS $OPEN" "$COLUMNS status not in ('delivered', 'cancelled', 'returned')"
ask_plain "The 20 oldest pending orders" "status = 'pending'" "$COLUMNS status = 'pending' $OLDEST"
ask_plain "The 20 oldest open orders" "$OPEN" "$COLUMNS $OPEN $OLDEST"
ask_plain "The 20 oldest open orders" "status not in ('delivered', 'cancelled', 'returned')" "$COLUMNS status not in ('delivered', 'cancelled', 'returned') $OLDEST"
ask_plain "The 20 oldest open orders" "each status apart, 20 of each, then the oldest of these" "$APART"
ask_plain "The 20 oldest pending orders" "lower(status) = 'pending'" "$COLUMNS lower(status) = 'pending' $OLDEST"
ask_plain "The 20 oldest pending or delivered orders" "status in ('pending', 'delivered')" "$COLUMNS status in ('pending', 'delivered') $OLDEST"
drop customer_date open_orders date_brin

# --------------------------------------------------------------------------------------------------------- 4. GIN for the product search
number=$((products / 2 + 321)); [ "$size" = full ] || number=77
weight=$(value "select attributes ->> 'weight_g' from shop.products where id = $((products / 2))")
declare -A FIND=(
  [word]="'%Lamp%', null, null, 20, 0"
  [colour]="'%Lamp%', null, '{\"color\": \"teal\"}', 20, 0"
  [weight]="'%%', null, '{\"weight_g\": $weight}', 20, 0"
  [number]="'%$number%', null, null, 20, 0"
  [nothing]="'%Sofa%', null, null, 20, 0"
  [short]="'%zq%', null, null, 20, 0"
)
note ""
note "#### 4. The product search"
note ""
note "- products: $products, $(value "select relpages from pg_class where oid = 'shop.products'::regclass") pages; with \"lamp\" in the name: $(value "select count(*) from shop.products where name ilike '%Lamp%'"), of these teal: $(value "select count(*) from shop.products where name ilike '%Lamp%' and attributes @> '{\"color\": \"teal\"}'"), with the weight $weight: $(value "select count(*) from shop.products where attributes @> '{\"weight_g\": $weight}'"), with \"$number\" in the name: $(value "select count(*) from shop.products where name ilike '%$number%'")"
note ""
note "| Index on products | Size | \"lamp\" | \"lamp\", teal | The exact weight | \"$number\" | \"sofa\" (no product) | \"zq\" (two letters, no product) | \"lamp\" after five \"lamp\" | \"$number\" after five \"lamp\" | Per new product | Per new price |"
note "|---|---|---|---|---|---|---|---|---|---|---|---|"
search_row() { # label, size, the GIN indexes
  local cells="" what name new first
  for what in word colour weight number nothing short; do ask "search, $1, $what" "$SEARCH" "${FIND[$what]}"; cells+=" $cell |"; done
  for what in word number; do ask "search, $1, $what" "$SEARCH" "${FIND[$what]}" "${FIND[word]}"; cells+=" $cell |"; done
  ask "search, $1, word" "$SEARCH" "${FIND[word]}"; first=$pages
  # A GIN index first collects new entries in a list and sorts them in later. Without the list, a write shows all of its work
  for name in "${@:3}"; do q -c "alter index shop.$name set (fastupdate = off)"; done
  write_cost "$1, $changed new products" "$changed" products "insert into shop.products (category_id, sku, name, description, price, attributes)
    select category_id, 'NEW-' || id, name || ' new', description, price, attributes from shop.products where id <= $changed"; new="$cost"
  write_cost "$1, $changed new prices" "$changed" products "update shop.products set price = price + 1 where id <= $changed"
  as_before "$first" "search, $1, word" "$SEARCH" "${FIND[word]}"
  note "| $1 | $2 |$cells $new | $cost |"
}
search_row none ""
build name_trgm "products using gin (name gin_trgm_ops)"; search_row "GIN (name), word parts" "$bytes" name_trgm
drop name_trgm
build attributes_path "products using gin (attributes jsonb_path_ops)"; search_row "GIN (attributes), values only" "$bytes" attributes_path
drop attributes_path
build attributes_all "products using gin (attributes)"; search_row "GIN (attributes), names and values" "$bytes" attributes_all
drop attributes_all
build name_trgm "products using gin (name gin_trgm_ops)"; first="$bytes"
build attributes_path "products using gin (attributes jsonb_path_ops)"; search_row "the first two together" "$first + $bytes" name_trgm attributes_path
drop name_trgm attributes_path

[ "$(value "select count(*) from pg_index where indrelid in ('shop.orders'::regclass, 'shop.products'::regclass) and not indisunique")" = 0 ] || { echo "an index was left behind" >&2; exit 1; }
echo "trial done"
