#!/usr/bin/env bash
# Investigation 4, the trial: which index on events.created_at serves the event counts of a week.
# Builds the events table with the data generator (the same seed and PostgreSQL version as the shop's database, so the
# same rows in the same order), adds the events written by the traffic since, and then tries one index after the other:
# size, build time, and the plan of the endpoint's statement for several time windows.
# Pages per call and sizes carry over to the shop's database; times don't (other hardware).
#
# Runs only in the db workflow (input trial = 04-event-counts). It drops and creates the database "trial".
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

echo "== schema and generated events"
bash migrate.sh > /dev/null
# The index this trial led to is a migration now: removed, so that "none" means none
q -c "drop index if exists shop.events_created_at_idx" > /dev/null
# The events had their key when this was measured; a later migration removed it
q -c "alter table shop.events add constraint events_pkey primary key (id)" > /dev/null
started=$(date +%s)
PGOPTIONS="-c synchronous_commit=off -c work_mem=32MB -c client_min_messages=warning" q -f seed/functions.sql \
  -c "select gen.init('full')" -c "call gen.load_events()" > /dev/null
echo "generated in $(( $(date +%s) - started )) s"

# The traffic's events since the load: about 70,000 on 16 working days, in time order, after the generated ones
q -c "select setval(pg_get_serial_sequence('shop.events', 'id'), (select max(id) from shop.events))" \
  -c "insert into shop.events (event_type, session_id, created_at)
      select (array['view', 'view', 'view', 'search', 'add_to_cart', 'checkout', 'login'])[1 + g % 7], gen_random_uuid(),
             timestamptz '2026-11-27 07:00+00' + interval '21 days' * (g::double precision / 70000)
      from generate_series(1, 70000) g" \
  -c "vacuum (analyze) shop.events" > /dev/null

COUNTS="select event_type, count(*) as events, count(distinct session_id) as sessions from shop.events
  where created_at >= \$1 and created_at < \$2 group by event_type order by event_type"
declare -A WINDOW=(
  ["1 day"]="'2026-10-31', '2026-11-01'"
  ["7 days, the endpoint"]="'2026-10-25', '2026-11-01'"
  ["30 days"]="'2026-10-02', '2026-11-01'"
  ["90 days"]="'2026-08-03', '2026-11-01'"
  ["1 day of the traffic"]="'2026-12-17', '2026-12-18'"
)
ORDER=("1 day" "7 days, the endpoint" "30 days" "90 days" "1 day of the traffic")

note "### Investigation 4: events by time, on generated data"
note ""
note "$(value "select format('%s rows, %s pages, table %s, primary key %s; correlation of created_at %s',
  c.reltuples::bigint, c.relpages, pg_size_pretty(pg_table_size(c.oid)), pg_size_pretty(pg_relation_size('shop.events_pkey')),
  round(s.correlation::numeric, 4)) from pg_class c join pg_stats s on s.schemaname = 'shop' and s.tablename = 'events' and s.attname = 'created_at'
  where c.oid = 'shop.events'::regclass")"
note ""
for w in "${ORDER[@]}"; do
  note "- rows in $w: $(value "select count(*) from shop.events where created_at >= (array[${WINDOW[$w]}]::timestamptz[])[1] and created_at < (array[${WINDOW[$w]}]::timestamptz[])[2]")"
done
note ""
note "| Index | Size | Build | Window | Pages | Plan | Time (CI) |"
note "|---|---|---|---|---|---|---|"

# One plan, printed in full to the log, and one line of the table: pages are the top node's (workers included)
plan() {
  local label="$1" window="$2" extra="${3:-set plan_cache_mode = auto}" text pages ms nodes
  text=$(q -At -c "prepare counts(timestamptz, timestamptz) as $COUNTS" -c "$extra" \
    -c "explain (analyze, buffers, settings) execute counts(${WINDOW[$window]})")
  echo "--- $label, $window"; echo "$text"
  pages=$(echo "$text" | grep -m1 'Buffers: shared' | grep -o 'shared[^,]*' | grep -o '\(hit\|read\)=[0-9]*' | cut -d= -f2 | awk '{ s += $1 } END { print s + 0 }')
  ms=$(echo "$text" | grep -o 'Execution Time: [0-9.]*' | grep -o '[0-9.]*$')
  nodes=$(echo "$text" | grep -o '\(Seq Scan\|Bitmap Heap Scan\|Bitmap Index Scan\|Index Scan\|Index Only Scan\)' | sort -u | paste -sd, -)
  note "| $label | $4 | $5 | $window | $pages | $nodes | $ms ms |"
}

for w in "${ORDER[@]}"; do plan "none" "$w" "" "" ""; done

declare -A CANDIDATE=(
  [brin128]="using brin (created_at) with (pages_per_range = 128)"
  [brin32]="using brin (created_at) with (pages_per_range = 32)"
  [btree]="using btree (created_at)"
)
for key in brin128 brin32 btree; do
  started=$(date +%s.%N)
  PGOPTIONS="-c maintenance_work_mem=16MB -c max_parallel_maintenance_workers=0" \
    q -c "create index concurrently trial_events_idx on shop.events ${CANDIDATE[$key]}"
  built=$(awk -v a="$started" -v b="$(date +%s.%N)" 'BEGIN { printf "%.1f s", b - a }')
  size=$(value "select pg_size_pretty(pg_relation_size('shop.trial_events_idx'))")
  [ "$(value "select indisvalid from pg_index where indexrelid = 'shop.trial_events_idx'::regclass")" = "t" ] || { echo "$key: index not valid" >&2; exit 1; }
  for w in "${ORDER[@]}"; do plan "$key" "$w" "" "$size" "$built"; done
  plan "$key, one plan for all values" "7 days, the endpoint" "set plan_cache_mode = force_generic_plan" "$size" "$built"
  echo "--- $key: insert one event, undone"
  q -At -c "begin" -c "explain (analyze, buffers, wal) insert into shop.events (event_type, session_id) values ('login', gen_random_uuid())" -c "rollback" \
    | grep -E 'WAL:|Buffers:|Execution Time' | sed "s/^/- $key, one insert: /" | tee -a "$summary" || true
  q -c "drop index concurrently shop.trial_events_idx"
done

# Rows added after a BRIN index was built belong to no summarized range: every query reads them until they are summarized
note ""
note "#### BRIN and rows added after the build"
q -c "create index trial_events_idx on shop.events using brin (created_at) with (pages_per_range = 128)" \
  -c "insert into shop.events (event_type, session_id, created_at)
      select 'view', gen_random_uuid(), timestamptz '2026-12-18 07:00+00' + interval '12 hours' * (g::double precision / 45000)
      from generate_series(1, 45000) g" -c "analyze shop.events" > /dev/null
WINDOW["the newest day"]="'2026-12-18', '2026-12-19'"
note "45,000 rows (about 10 days of the traffic) added after the build:"
note ""
note "| Index | Size | Build | Window | Pages | Plan | Time (CI) |"
note "|---|---|---|---|---|---|---|"
plan "brin128, newer rows not summarized" "7 days, the endpoint" "" "" ""
plan "brin128, newer rows not summarized" "the newest day" "" "" ""
note ""
note "- ranges summarized by brin_summarize_new_values: $(value "select brin_summarize_new_values('shop.trial_events_idx')")"
note ""
note "| Index | Size | Build | Window | Pages | Plan | Time (CI) |"
note "|---|---|---|---|---|---|---|"
plan "brin128, summarized" "7 days, the endpoint" "" "" ""
plan "brin128, summarized" "the newest day" "" "" ""
q -c "drop index shop.trial_events_idx"

# autosummarize: when a row lands in the next range, autovacuum summarizes the full one before it, whether or not the table
# needs a vacuum. On the shop's database autovacuum never gets to this table (too few inserts for its threshold).
# The pages of the 7-day window show it without changing anything: every range that is not summarized is read too.
note ""
note "#### BRIN with autosummarize"
q -c "alter system set autovacuum_naptime = '5s'" -c "select pg_reload_conf()" > /dev/null
q -c "create index trial_events_idx on shop.events using brin (created_at) with (pages_per_range = 128, autosummarize = on)" > /dev/null
note "- definition: $(value "select pg_get_indexdef('shop.trial_events_idx'::regclass)")"
summarized=$(q -At -c "prepare counts(timestamptz, timestamptz) as $COUNTS" -c "explain (analyze, buffers) execute counts('2026-10-25', '2026-11-01')" | grep -m1 'Buffers: shared' | grep -o '\(hit\|read\)=[0-9]*' | cut -d= -f2 | awk '{ s += $1 } END { print s + 0 }')
note "- 7 days, all summarized at the build: $summarized pages"
q -c "insert into shop.events (event_type, session_id, created_at)
      select 'view', gen_random_uuid(), timestamptz '2026-12-19 07:00+00' + interval '12 hours' * (g::double precision / 45000)
      from generate_series(1, 45000) g" > /dev/null
started=$(date +%s)
for _ in $(seq 1 24); do
  pages=$(q -At -c "prepare counts(timestamptz, timestamptz) as $COUNTS" -c "explain (analyze, buffers) execute counts('2026-10-25', '2026-11-01')" | grep -m1 'Buffers: shared' | grep -o '\(hit\|read\)=[0-9]*' | cut -d= -f2 | awk '{ s += $1 } END { print s + 0 }')
  echo "  $(( $(date +%s) - started )) s after 45,000 more rows: $pages pages"
  [ "$pages" -le $(( summarized + 128 )) ] && break
  sleep 5
done
note "- 7 days, $(( $(date +%s) - started )) s after 45,000 more rows: $pages pages (at most one open range, 128 pages, may stay unsummarized)"
note "- ranges brin_summarize_new_values still found: $(value "select brin_summarize_new_values('shop.trial_events_idx')")"
q -c "drop index shop.trial_events_idx" -c "alter system reset autovacuum_naptime" -c "select pg_reload_conf()" > /dev/null
[ "$(value "select count(*) from pg_index where indrelid = 'shop.events'::regclass and not indisprimary")" = "0" ] || { echo "an index was left behind" >&2; exit 1; }
echo "trial done"
