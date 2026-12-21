#!/usr/bin/env bash
# When autovacuum should clean the orders and the events: today's settings against lower limits, over several days of traffic.
# Every order that moves on leaves a dead row and dead index entries, and the list of the oldest open orders reads past them.
# The orders come from the data generator's functions (the same seed, so the same orders in the same places), without their lines;
# their totals are made up. The events are the generator's. The settings of autovacuum are the shop's database's.
# Pages and sizes carry over to the shop's database; times don't (other hardware).
#
# Runs only in the db workflow (input trial = 07-cleanup). It drops and creates databases whose names start with "trial".
set -euo pipefail
cd "$(dirname "$0")/.."

case "${PGHOST:-}" in 127.0.0.1 | localhost) ;; *) echo "refused: this trial runs only against the CI database on 127.0.0.1" >&2; exit 1 ;; esac

# One round is about an hour of the shop's traffic: $passes times somebody lists the 20 oldest orders of a status and moves 5 of them on,
# and $placed new orders come
size="${1:-full}"
if [ "$size" = full ]; then
  echo "== rehearsal with the small data"
  GITHUB_STEP_SUMMARY=/dev/null bash investigations/07-cleanup.sh small > /tmp/rehearsal.log 2>&1 || { tail -40 /tmp/rehearsal.log; exit 1; }
  traffic=14000 passes=150 quiet=50 placed=85 days=10 rounds_per_day=12 often=2000 daily=6000 events_added=45000 events_limit=2000
else
  traffic=100 passes=6 quiet=5 placed=20 days=2 rounds_per_day=2 often=20 daily=40 events_added=500 events_limit=100
fi

summary="${GITHUB_STEP_SUMMARY:-/dev/stdout}"
note() { echo "$*"; echo "$*" >> "$summary"; }
q() { psql -X -q -v ON_ERROR_STOP=1 "$@"; }
value() { q -At -F ' ' -c "$1" | tr -d '\r'; }

# Autovacuum as on the shop's database, except that it looks every second instead of every 15: an hour of traffic takes a moment here.
# Off until the data is there
psql -X -q -v ON_ERROR_STOP=1 -d postgres -c "alter system set autovacuum = off" -c "select pg_reload_conf()" > /dev/null
for database in trial_base trial_orders trial_events trial_rule trial_today trial_rows trial_often trial_daily trial_quiet_today trial_quiet_rows; do
  PGOPTIONS="-c client_min_messages=warning" psql -X -q -v ON_ERROR_STOP=1 -d postgres -c "drop database if exists $database"
done
psql -X -q -v ON_ERROR_STOP=1 -d postgres -c "create database trial_base" \
  -c "alter system set effective_cache_size = '358MB'" -c "alter system set jit = off" -c "alter system set max_wal_size = '8GB'" \
  -c "alter system set full_page_writes = off" -c "alter system set autovacuum_naptime = 1" \
  -c "alter system set autovacuum_vacuum_scale_factor = 0.1" -c "alter system set autovacuum_analyze_scale_factor = 0.05" \
  -c "alter system set vacuum_cost_page_miss = 5" -c "alter system set log_autovacuum_min_duration = 0" -c "select pg_reload_conf()" > /dev/null

echo "== schema and data ($size)"
started=$SECONDS
export PGOPTIONS="-c synchronous_commit=off -c work_mem=32MB -c maintenance_work_mem=256MB -c client_min_messages=warning"
( export PGDATABASE=trial_base; bash migrate.sh > /dev/null; q -f seed/functions.sql -c "select gen.init('$size')" > /dev/null
  # The limit this trial led to is a migration now: removed, so that "today's settings" means the server's
  q -c "alter table shop.orders reset (autovacuum_vacuum_scale_factor, autovacuum_vacuum_threshold)" )
psql -X -q -v ON_ERROR_STOP=1 -d postgres -c "create database trial_orders template trial_base" -c "create database trial_events template trial_base"

load_orders() {
  export PGDATABASE=trial_orders
  q -c "alter table shop.orders drop constraint orders_customer_id_fkey" \
    -c "create table later as select pg_get_indexdef(indexrelid) as definition, indexrelid::regclass::text as name
        from pg_index where indrelid = 'shop.orders'::regclass and not indisprimary" > /dev/null
  [ "$(value "select count(*) from later")" = 3 ] || { echo "expected 3 indexes besides the key of the orders" >&2; exit 1; }
  q -At -c "select format('drop index %s;', name) from later" | q
  q -c "insert into shop.orders (id, customer_id, status, total, created_at, updated_at) overriding system value
      select id, gen.pick_customer(s.seed, 23, id, s.customers),
        case
          when id > s.orders * 0.95 and gen.r(s.seed, 26, id) < 0.02 then 'pending'
          when id > s.orders * 0.95 and gen.r(s.seed, 26, id) < 0.06 then 'paid'
          when id > s.orders * 0.95 and gen.r(s.seed, 26, id) < 0.12 then 'shipped'
          when gen.r(s.seed, 27, id) < 0.010 then 'cancelled'
          when gen.r(s.seed, 27, id) < 0.014 then 'returned'
          else 'delivered'
        end,
        10 + id % 500, gen.moment(s.starts_at, s.ends_at, id, s.orders),
        gen.moment(s.starts_at, s.ends_at, id, s.orders) + interval '1 hour' * (72 * gen.r(s.seed, 28, id))
      from gen.settings s cross join lateral generate_series(1, s.orders) id"
  # The shop's database holds 5,006 / 10,016 / 14,820 of them after its load
  open="$(value "select count(*) filter (where status = 'pending'), count(*) filter (where status = 'paid'), count(*) filter (where status = 'shipped') from shop.orders")"
  if [ "$size" = full ] && [ "$open" != "5006 10016 14820" ]; then echo "not the generator's orders: $open open" >&2; exit 1; fi
  # The background traffic's orders since the load, still pending
  q -c "select setval('shop.orders_id_seq', (select max(id) from shop.orders))" \
    -c "insert into shop.orders (customer_id, status, total, created_at, updated_at)
        select 1 + (g * 7919) % (select customers from gen.settings), 'pending', 30, t, t
        from (select g, timestamptz '2026-11-27 07:00+00' + interval '21 days' * (g::double precision / $traffic) as t from generate_series(1, $traffic) g) s" > /dev/null
  q -At -c "select definition || ';' from later" | q
  # The traffic of an hour, as the shop's background traffic works: a list, then up to 5 of its orders move on. The pages of every
  # list are written down. Each step is a transaction of its own
  q <<'SQL'
create table lists (hour int, status text, pages int, ms numeric);
create procedure traffic(n int, passes int, placed int) language plpgsql as $$
declare
  open_status text;
  plan json;
  ids bigint[];
begin
  for p in 1 .. passes loop
    open_status := (array['shipped', 'paid', 'pending'])[1 + p % 3];
    execute format('explain (analyze, buffers, timing off, format json) select id, customer_id, status, total, created_at
      from shop.orders where status = %L order by created_at, id limit 20', open_status) into plan;
    insert into lists values (n, open_status, (plan->0->'Plan'->>'Shared Hit Blocks')::int + (plan->0->'Plan'->>'Shared Read Blocks')::int, (plan->0->>'Execution Time')::numeric);
    commit;
    execute format('select array(select id from shop.orders where status = %L order by created_at, id limit 5)', open_status) into ids;
    update shop.orders set status = case open_status when 'pending' then 'paid' when 'paid' then 'shipped' else 'delivered' end, updated_at = now()
      where id = any (ids);
    commit;
  end loop;
  insert into shop.orders (customer_id, status, total, created_at, updated_at)
    select 1 + (g * 104729::bigint) % (select customers from gen.settings), 'pending', 30, t, t
    from (select g, timestamptz '2026-12-18 08:00+00' + interval '1 hour' * (n - 1 + g::double precision / placed) as t from generate_series(1, placed) g) s;
end
$$;
SQL
  q -c "vacuum (analyze) shop.orders"
}

load_events() {
  export PGDATABASE=trial_events
  q -c "drop index shop.events_created_at_idx" -c "call gen.load_events()" > /dev/null
  # In a session of its own: the loading session reports its last rows when it ends, and after the VACUUM they would count as new ones
  q -c "vacuum (analyze) shop.events" \
    -c "create index events_created_at_idx on shop.events using brin (created_at) with (pages_per_range = 128, autosummarize = on)" > /dev/null
}
load_orders & orders=$!
load_events & events=$!
wait "$orders"; wait "$events"
for database in trial_rule trial_today trial_rows trial_often trial_daily trial_quiet_today trial_quiet_rows; do
  psql -X -q -v ON_ERROR_STOP=1 -d postgres -c "create database $database template trial_orders strategy file_copy"
done
unset PGOPTIONS
echo "ready after $((SECONDS - started)) s"

LIST() { echo "explain (analyze, buffers, costs off, timing off) select id, customer_id, status, total, created_at from shop.orders where status = '$1' order by created_at, id limit 20"; }
# The pages of the top node of each plan
pages() { awk '/^[A-Z]/ && !/^Planning|^Execution/ { top = 1 } top && /Buffers: shared/ { sub(/, temp.*/, ""); n = split($0, a, /[ =]/); s = 0; for (i = 1; i < n; i++) if (a[i] == "hit" || a[i] == "read") s += a[i + 1]; printf "%s ", s; top = 0 }'; }
round() { q -c "call traffic($1, ${2:-$passes}, $placed)"; } # <hour> [lists in it]
lists() { q -At -c "$(LIST pending)" -c "$(LIST paid)" -c "$(LIST shipped)" | pages; }

# ---------------------------------------------------------------------------------------------------------------------
# 1. Does a VACUUM clean the indexes at all? With dead rows in less than 2 % of the table's pages, PostgreSQL leaves the indexes out.
echo "== the 2 % rule"
export PGDATABASE=trial_rule
note "### When autovacuum should clean ($size)"
note ""
note "#### 1. One VACUUM of the orders after $((passes * 5 * 3)) changed orders"
note ""
note "| | Pages per list: pending, paid, shipped | What the VACUUM says |"
note "|---|---|---|"
fresh=$(lists); note "| Before the changes | $fresh | |"
for n in 1 2 3; do round "$n"; done
worn=$(lists); note "| After them | $worn | |"
says() { echo "$1" | grep -oE "index scan [a-z ]*: .*|avg read rate.*|buffer usage: .*|elapsed: .*" | paste -sd';' - | sed 's/;/; /g'; }
plain=$(q -c "vacuum (verbose, process_toast false) shop.orders" 2>&1); echo "$plain"
after=$(lists); note "| \`VACUUM\` | $after | $(says "$plain") |"
full=$(q -c "vacuum (verbose, process_toast false, index_cleanup on) shop.orders" 2>&1); echo "$full"
after=$(lists); note "| \`VACUUM (INDEX_CLEANUP ON)\` | $after | $(says "$full") |"

# ---------------------------------------------------------------------------------------------------------------------
# 2. Several days of traffic with today's settings and with lower limits. Autovacuum has to start by itself.
echo "== $days days of traffic"
clean_after() { echo "alter table shop.orders set (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = $1$2)"; }
PGDATABASE=trial_rows q -c "$(clean_after "$often" "")"
PGDATABASE=trial_quiet_rows q -c "$(clean_after "$often" "")"
PGDATABASE=trial_often q -c "$(clean_after "$often" ", vacuum_index_cleanup = on")"
PGDATABASE=trial_daily q -c "$(clean_after "$daily" ", vacuum_index_cleanup = on")"
psql -X -q -v ON_ERROR_STOP=1 -d postgres -c "alter system set autovacuum = on" -c "select pg_reload_conf()" > /dev/null

simulate() { # <database> <dead rows after which autovacuum has to come, 0 = never> [lists per hour]
  export PGDATABASE="$1"
  local n dead runs now waited came=0
  for n in $(seq 1 $((days * rounds_per_day))); do
    round "$n" "${3:-$passes}"
    read -r dead runs < <(value "select n_dead_tup, autovacuum_count from pg_stat_user_tables where relid = 'shop.orders'::regclass")
    if [ "$2" -gt 0 ] && [ "$dead" -gt "$2" ]; then
      for waited in $(seq 1 240); do
        now=$(value "select autovacuum_count from pg_stat_user_tables where relid = 'shop.orders'::regclass")
        if [ "$now" -gt "$runs" ]; then came=$((came + 1)); break; fi
        [ "$waited" -lt 240 ] || { echo "$1: autovacuum did not come after $dead dead rows" >&2; exit 1; }
        sleep 0.25
      done
    fi
    # The counters start again every evening on the shop's database: a day that ends below the limit is not carried over
    if [ $((n % rounds_per_day)) = 0 ]; then q -c "select pg_stat_reset_single_table_counters('shop.orders'::regclass)" > /dev/null; fi
    # ... which also resets how often autovacuum came: counted here
    echo "$n $came" > "/tmp/$1.came"
  done
}
started=$SECONDS
simulate trial_today 0 & today=$!
simulate trial_rows "$often" & rows=$!
simulate trial_often "$often" & often_too=$!
simulate trial_daily "$daily" & daily_too=$!
wait "$today"; wait "$rows"; wait "$often_too"; wait "$daily_too"
# When the old orders are worked off, only as many orders move on as new ones come: a third
simulate trial_quiet_today 0 "$quiet" & quiet_today=$!
simulate trial_quiet_rows "$often" "$quiet" & quiet_rows=$!
wait "$quiet_today"; wait "$quiet_rows"
echo "simulated in $((SECONDS - started)) s"
[ "$(PGDATABASE=trial_today value "select sum(autovacuum_count) from pg_stat_user_tables where relid = 'shop.orders'::regclass")" = 0 ] || { echo "autovacuum came with today's settings too" >&2; exit 1; }

day() { PGDATABASE="$1" value "select format('%s (%s ms)', round(avg(pages), 1), round(avg(ms), 2)) from lists where (hour - 1) / $rounds_per_day + 1 = $2"; }
note ""
note "#### 2. Pages per list of 20 open orders, mean of each day ($((passes * rounds_per_day)) lists, $((passes * 5 * rounds_per_day)) changed and $((placed * rounds_per_day)) new orders a day)"
note ""
note "| Day | Today's settings | Cleaned after $often dead rows | Cleaned after $often, indexes always too | Cleaned after $daily, indexes always too |"
note "|---|---|---|---|---|"
for n in $(seq 1 "$days"); do note "| $n | $(day trial_today "$n") | $(day trial_rows "$n") | $(day trial_often "$n") | $(day trial_daily "$n") |"; done
note "| All pages of the lists | $(for d in trial_today trial_rows trial_often trial_daily; do PGDATABASE=$d value "select sum(pages) from lists"; done | paste -sd'|' - | sed 's/|/ | /g') |"

note ""
note "The same with a third of the changes, $((quiet * 5 * rounds_per_day)) a day, as when no old orders are left:"
note ""
note "| Day | Today's settings | Cleaned after $often dead rows |"
note "|---|---|---|"
for n in $(seq 1 "$days"); do note "| $n | $(day trial_quiet_today "$n") | $(day trial_quiet_rows "$n") |"; done

# The time index keeps the lowest and highest time of each 128 pages: rows that move into freed space can widen them
WINDOW() { echo "explain (analyze, buffers, costs off, timing off) select min(id), max(id) from (select id from shop.orders where created_at >= '$1' and created_at < '$2' offset 0) placed"; }
state() {
  export PGDATABASE="$1"
  local runs
  runs=$(cut -d' ' -f2 "/tmp/$1.came" 2> /dev/null || echo 0)
  set -- "$2" "$runs"
  note "| $1 | $2 | $(value "select pg_size_pretty(pg_relation_size('shop.orders'))" ) | $(value "select pg_size_pretty(pg_relation_size('shop.orders_status_created_at_id_idx'))") | $(value "select pg_size_pretty(pg_relation_size('shop.orders_customer_id_created_at_idx'))") | $(q -At -c "$(WINDOW 2026-10-25 2026-11-01)" -c "$(WINDOW 2026-10-02 2026-11-01)" -c "$(WINDOW 2026-08-03 2026-11-01)" -c "$(WINDOW 2026-12-18 2026-12-25)" | pages) |"
}
note ""
note "#### 3. The orders after $days days"
note ""
note "| | Autovacuum came | Table | Index of the open orders | Index of the customers' orders | Pages for the orders of a week, a month, a quarter of the generated data, and of the new orders |"
note "|---|---|---|---|---|---|"
state trial_orders "Before"
state trial_today "Today's settings"
state trial_rows "Cleaned after $often dead rows"
state trial_often "Cleaned after $often, indexes always too"
state trial_daily "Cleaned after $daily, indexes always too"
state trial_quiet_today "Today's settings, a third of the changes"
state trial_quiet_rows "Cleaned after $often dead rows, a third of the changes"

# ---------------------------------------------------------------------------------------------------------------------
# 3. The events: ranges of the time index that were never summarized, because the server stopped before autovacuum took the work
echo "== events"
export PGDATABASE=trial_events
COUNTS="explain (analyze, buffers, costs off, timing off) select event_type, count(*) as events, count(distinct session_id) as sessions from shop.events
  where created_at >= '2026-10-25' and created_at < '2026-11-01' group by event_type order by event_type"
note ""
note "#### 4. The event counts of a week, when ranges of the index stay unfinished"
note ""
note "| | Pages |"
note "|---|---|"
note "| Before | $(q -At -c "$COUNTS" | pages) |"
q -c "alter index shop.events_created_at_idx set (autosummarize = off)" \
  -c "insert into shop.events (event_type, session_id, created_at)
      select 'view', gen_random_uuid(), timestamptz '2026-12-18 08:00+00' + interval '10 days' * (g::double precision / $events_added) from generate_series(1, $events_added) g" \
  -c "alter index shop.events_created_at_idx set (autosummarize = on)"
sleep 5
[ "$(value "select autovacuum_count from pg_stat_user_tables where relid = 'shop.events'::regclass")" = 0 ] || { echo "autovacuum came to the events with today's settings too" >&2; exit 1; }
note "| After $events_added new events whose ranges nobody summarized | $(q -At -c "$COUNTS" | pages) |"
q -c "alter table shop.events set (autovacuum_vacuum_insert_scale_factor = 0, autovacuum_vacuum_insert_threshold = $events_limit)"
for waited in $(seq 1 240); do
  [ "$(value "select autovacuum_count from pg_stat_user_tables where relid = 'shop.events'::regclass")" -gt 0 ] && break
  [ "$waited" -lt 240 ] || { echo "autovacuum did not come to the events" >&2; exit 1; }
  sleep 0.25
done
note "| After autovacuum came by itself (from $events_limit new events), $(value "select round(total_autovacuum_time) from pg_stat_user_tables where relid = 'shop.events'::regclass") ms | $(q -At -c "$COUNTS" | pages) |"
note "| After \`brin_summarize_new_values\`, which found $(value "select brin_summarize_new_values('shop.events_created_at_idx')") more ranges | $(q -At -c "$COUNTS" | pages) |"
echo "trial done"
