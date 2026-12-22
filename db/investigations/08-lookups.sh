#!/usr/bin/env bash
# Investigation 8, the trial: which index serves the 10 newest reviews of a product, and which one finds a customer by email address.
# Loads the customers, products and reviews with the data generator (the same seed and PostgreSQL version as the shop's database, so the
# same rows in the same order) and tries one index after the other: size, build time, pages per request, and what it adds to a new review.
# The statements come from app/shop/sql.py. Pages, WAL and sizes carry over to the shop's database; times don't (other hardware).
#
# Runs only in the db workflow (input trial = 08-lookups). It drops and creates the database "trial".
set -euo pipefail
cd "$(dirname "$0")/.."

case "${PGHOST:-}" in 127.0.0.1 | localhost) ;; *) echo "refused: this trial runs only against the CI database on 127.0.0.1" >&2; exit 1 ;; esac

# The whole trial on a few thousand rows first: a mistake in it shows in seconds, not after the full load
size="${1:-full}"
if [ "$size" = full ]; then
  echo "== rehearsal with the small data"
  GITHUB_STEP_SUMMARY=/dev/null bash investigations/08-lookups.sh small > /tmp/rehearsal.log 2>&1 || { tail -40 /tmp/rehearsal.log; exit 1; }
  sample=100 added=1000 later=15000
else
  sample=5 added=20 later=100
fi

# No autovacuum: an ANALYZE of its own in the middle would blur the comparison of the estimates. No full page images: they depend on
# the time of the last checkpoint, not on the index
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
q -c "create extension if not exists pgstattuple" > /dev/null
# Only the keys, so that "none" means none, also after the indexes this trial leads to are migrations
q -At -c "select format('drop index %s;', indexrelid::regclass) from pg_index
          where indrelid in ('shop.customers'::regclass, 'shop.reviews'::regclass) and not indisprimary" | q > /dev/null
started=$SECONDS
PGOPTIONS="-c synchronous_commit=off -c work_mem=32MB -c client_min_messages=warning" q -f seed/functions.sql \
  -c "select gen.init('$size')" -c "call gen.load_dimensions()" -c "call gen.load_reviews()" \
  -c "select setval(pg_get_serial_sequence('shop.reviews', 'id'), (select max(id) from shop.reviews))" \
  -c "select setval(pg_get_serial_sequence('shop.customers', 'id'), (select max(id) from shop.customers))" \
  -c "vacuum (analyze) shop.customers" -c "vacuum (analyze) shop.reviews" > /dev/null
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
REVIEWS="prepare lookup(integer, integer) as $(statement product_reviews)"
CUSTOMERS="prepare lookup(text) as $(statement customers_by_email)"
echo "$REVIEWS"; echo "$CUSTOMERS"

products=$(value "select products from gen.settings")
customers=$(value "select customers from gen.settings")
# A product in the middle of the requests (half of them ask for a more popular one), and one hardly anybody buys
declare -A PRODUCT=([popular]=1 [middle]=$((products / 8)) [rare]=$products)

pages_of() { grep -m1 'Buffers: shared' | grep -o 'shared[^,]*' | grep -o '\(hit\|read\)=[0-9]*' | cut -d= -f2 | awk '{ s += $1 } END { print s + 0 }'; }
nodes_of() { grep -o '\(Parallel Seq Scan\|Seq Scan\|Bitmap Heap Scan\|Index Scan Backward\|Index Scan\|Index Only Scan Backward\|Index Only Scan\|Incremental Sort\)' | awk '!seen[$0]++' | paste -sd, - | sed 's/,/, /g'; }

# One request: the whole plan to the log, its pages into $pages, its nodes into $nodes and the rows PostgreSQL expected into $expected
request() {
  local label="$1" prepare="$2" values="$3" mode="${4:-auto}" text
  text=$(q -At -c "$prepare" -c "set plan_cache_mode = $mode" -c "explain (analyze, buffers) execute lookup($values)" | tr -d '\r')
  echo "--- $label, lookup($values), $mode"; echo "$text"
  pages=$(echo "$text" | pages_of); nodes=$(echo "$text" | nodes_of)
  expected=$(echo "$text" | awk '/Scan/ && match($0, / rows=[0-9]+/) { print substr($0, RSTART + 6, RLENGTH - 6); exit }')
}

# The mean, median and highest pages of many requests; the values come from a query that returns one list of values per row
many() {
  local prepare="$1" list="$2"
  { echo "$prepare;"; q -At -c "select format('explain (analyze, buffers) execute lookup(%s);', v) from ($list) as s (v)" | tr -d '\r'; } | q -At | tr -d '\r' \
    | awk '/^ *Buffers: shared/ && !done { n = 0; line = $0; sub(/,.*/, "", line); while (match(line, /(hit|read)=[0-9]+/)) { part = substr(line, RSTART, RLENGTH); sub(/.*=/, "", part); n += part; line = substr(line, RSTART + RLENGTH) } print n; done = 1 } /^Execution Time/ { done = 0 }' \
    | sort -n | awk '{ v[NR] = $1; s += $1 } END { printf "%.1f / %d / %d (%d requests)", s / NR, v[int((NR + 1) / 2)], v[NR], NR }'
}

build() { # name, definition: as a migration on the shop's database builds it; sets $built and $bytes
  local from; from=$(date +%s.%N)
  PGOPTIONS="-c maintenance_work_mem=16MB -c max_parallel_maintenance_workers=0" q -c "create $2"
  built=$(awk -v a="$from" -v b="$(date +%s.%N)" 'BEGIN { printf "%.1f s", b - a }')
  [ "$(value "select indisvalid from pg_index where indexrelid = 'shop.$1'::regclass")" = t ] || { echo "$1 is not valid" >&2; exit 1; }
  bytes=$(value "select pg_size_pretty(pg_relation_size('shop.$1'))")
}

# --------------------------------------------------------------------------------------------------------------------- the reviews
note "### Investigation 8: a product's newest reviews, a customer by email, on generated data ($size)"
note ""
note "- reviews: $(value "select count(*) from shop.reviews"), $(value "select pg_size_pretty(pg_table_size('shop.reviews'))"), $(value "select relpages from pg_class where oid = 'shop.reviews'::regclass") pages"
for p in popular middle rare; do
  note "- reviews of the $p product (${PRODUCT[$p]}): $(value "select count(*) from shop.reviews where product_id = ${PRODUCT[$p]}")"
done
note ""
note "| Index on reviews | Size | Build | Popular | Middle | Rare | As the traffic asks: mean / median / most | One plan for all values, popular | Plan (popular; middle) |"
note "|---|---|---|---|---|---|---|---|---|"

reviews_row() { # label, size, build time
  local cells="" first=""
  for p in popular middle rare; do
    request "reviews, $1, $p" "$REVIEWS" "${PRODUCT[$p]}, 10"; cells+=" $pages |"
    case $p in popular) first="$nodes" ;; middle) first+="; $nodes" ;; esac
  done
  local traffic; traffic=$(many "$REVIEWS" "select gen.pick_product(1, 99, g, $products) || ', 10' from generate_series(1, $sample) g")
  request "reviews, $1, popular" "$REVIEWS" "1, 10" force_generic_plan
  note "| $1 | $2 | $3 |$cells $traffic | $pages | $first |"
}

# What one index adds to a new review: many of them as the traffic writes them, taken back; the statement's own pages, without the foreign keys' checks
writes=""
new_reviews() {
  local text
  text=$(q -At -c "begin" -c "explain (analyze, buffers, wal) insert into shop.reviews (product_id, customer_id, rating, title, body)
      select gen.pick_product(1, 98, g, $products), gen.pick_customer(1, 97, g, $customers), 5, 'Loadgen review', 'Written by the load test.'
      from generate_series(1, $added) g" -c "rollback" | tr -d '\r')
  echo "--- $1, $added new reviews"; echo "$text"
  writes+="| $1 | $(awk -v n="$(echo "$text" | pages_of)" -v of="$added" 'BEGIN { printf "%.1f", n / of }') | $(echo "$text" | grep -m1 'WAL:' | grep -o 'bytes=[0-9]*' | awk -F= -v of="$added" '{ printf "%.0f", $2 / of }') |"$'\n'
}

reviews_row none "" ""
new_reviews none
declare -A REVIEW_INDEX=(
  ["(product_id)"]="(product_id)"
  ["(product_id, created_at)"]="(product_id, created_at)"
  ["(product_id, created_at, id)"]="(product_id, created_at, id)"
  ["(product_id, created_at, id) with the whole review"]="(product_id, created_at, id) include (customer_id, rating, title, body)"
)
for label in "(product_id)" "(product_id, created_at)" "(product_id, created_at, id)" "(product_id, created_at, id) with the whole review"; do
  build trial_idx "index concurrently trial_idx on shop.reviews ${REVIEW_INDEX[$label]}"
  reviews_row "$label" "$bytes" "$built"
  new_reviews "$label"
  if [[ "$label" == *whole* ]]; then
    # The app accepts texts of up to 5,000 characters. Random letters: a repeated word would be compressed
    long=$(q -At -c "begin" -c "insert into shop.reviews (product_id, customer_id, rating, title, body)
      select 1, 1, 5, 'Long', left(string_agg(md5(g::text), ''), 5000) from generate_series(1, 200) g" -c "rollback" 2>&1 | tr -d '\r' || true)
    echo "--- a review of 5,000 characters: ${long:-accepted}"
    refused=$(echo "$long" | grep -m1 'ERROR' || echo "accepted")
  fi
  q -c "drop index concurrently shop.trial_idx"
done
note ""
note "- a review of 5,000 characters with the last index: $refused"
note ""
note "| Index on reviews | Pages visited per new review | WAL bytes per new review |"
note "|---|---|---|"
while IFS= read -r line; do [ -z "$line" ] || note "$line"; done <<< "$writes"

# New reviews come for every product, so they go into every part of the index: what that does to its size
q -c "create index grow_1 on shop.reviews (product_id)" -c "create index grow_2 on shop.reviews (product_id, created_at)" \
  -c "create index grow_3 on shop.reviews (product_id, created_at, id)" > /dev/null
sizes() { value "select string_agg(pg_size_pretty(pg_relation_size('shop.' || n)) || ' (' || (select round(s.avg_leaf_density::numeric) from pgstatindex('shop.' || n) s) || ' % full)', ' | ' order by n) from unnest(array['grow_1', 'grow_2', 'grow_3']) n"; }
note ""
note "| | (product_id) | (product_id, created_at) | (product_id, created_at, id) |"
note "|---|---|---|---|"
note "| after the build | $(sizes) |"
q -c "do \$\$ begin
  for g in 1 .. $later loop
    insert into shop.reviews (product_id, customer_id, rating, title, body, created_at)
    values (gen.pick_product(1, 96, g, $products), gen.pick_customer(1, 95, g, $customers), 5, 'Loadgen review', 'Written by the load test.',
      timestamptz '2026-11-27 07:00+00' + interval '21 days' * (g::double precision / $later));
  end loop;
end \$\$" > /dev/null
note "| after $later more reviews, one by one | $(sizes) |"
q -c "drop index shop.grow_1, shop.grow_2, shop.grow_3" > /dev/null

# --------------------------------------------------------------------------------------------------------------------- the customers
note ""
note "- customers: $(value "select count(*) from shop.customers"), $(value "select pg_size_pretty(pg_table_size('shop.customers'))"), $(value "select relpages from pg_class where oid = 'shop.customers'::regclass") pages; addresses with capitals: $(value "select count(*) from shop.customers where email <> lower(email)"); addresses that exist twice when capitals don't count: $(value "select count(*) from (select from shop.customers group by lower(email) having count(*) > 1) d")"
note ""
note "| Index on customers | Size | Build | Rows expected before ANALYZE | Pages before ANALYZE | Rows expected after | Pages after | As the traffic asks: mean / median / most | One plan for all values | Plan before; after |"
note "|---|---|---|---|---|---|---|---|---|---|"
# An address with capitals, asked for without them
wanted=$(value "select lower(email) from shop.customers where email <> lower(email) order by id limit 1")
customers_row() { # label, size, build time
  local before before_rows before_nodes after after_rows after_nodes traffic
  request "customers, $1, before analyze" "$CUSTOMERS" "'$wanted'"; before=$pages before_rows=$expected before_nodes="$nodes"
  q -c "analyze shop.customers"
  request "customers, $1, after analyze" "$CUSTOMERS" "'$wanted'"; after=$pages after_rows=$expected after_nodes="$nodes"
  traffic=$(many "$CUSTOMERS" "select quote_literal('user' || gen.pick_customer(1, 94, g, $customers) || '@example.com') from generate_series(1, $sample) g")
  request "customers, $1" "$CUSTOMERS" "'$wanted'" force_generic_plan
  note "| $1 | $2 | $3 | $before_rows | $before | $after_rows | $after | $traffic | $pages | $before_nodes; $after_nodes |"
}
customers_row none "" ""
declare -A CUSTOMER_INDEX=(
  ["(email)"]="index concurrently trial_idx on shop.customers (email)"
  ["(lower(email))"]="index concurrently trial_idx on shop.customers (lower(email))"
  ["unique (lower(email))"]="unique index concurrently trial_idx on shop.customers (lower(email))"
  ["hash (lower(email))"]="index concurrently trial_idx on shop.customers using hash (lower(email))"
)
for label in "(email)" "(lower(email))" "unique (lower(email))" "hash (lower(email))"; do
  build trial_idx "${CUSTOMER_INDEX[$label]}"
  customers_row "$label" "$bytes" "$built"
  if [[ "$label" == unique* ]]; then
    twice=$(q -c "begin" -c "insert into shop.customers (email, full_name, country) values (upper('$wanted'), 'Second Account', 'DE')" -c "rollback" 2>&1 | tr -d '\r' || true)
    refused=$(echo "$twice" | grep -m1 'ERROR' || echo "accepted")
  fi
  # Dropping the index drops the statistics of its expression too: the next one starts without them, as on the shop's database
  q -c "drop index concurrently shop.trial_idx"
done
note ""
note "- the same address again in capitals, with the unique index: $refused"

[ "$(value "select count(*) from pg_index where indrelid in ('shop.customers'::regclass, 'shop.reviews'::regclass) and not indisprimary")" = 0 ] || { echo "an index was left behind" >&2; exit 1; }
echo "trial done"
