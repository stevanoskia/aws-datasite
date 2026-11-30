#!/usr/bin/env bash
# Prints the database's CPU credit balance: the newest 5-minute average of the last 15 minutes, or "unknown".
# Used by the load-test pipeline before and after a run. DB_INSTANCE names the database.
#
# A burstable instance (db.t4g.micro) earns credits while idle and spends them above its baseline. With few credits
# left the CPU is throttled (in unlimited mode: the extra is charged), and a measurement shows that instead of the queries.
set -euo pipefail

start="$(date -u -d '-15 minutes' +%Y-%m-%dT%H:%M:%SZ)"
end="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
value="$(aws cloudwatch get-metric-statistics --namespace AWS/RDS --metric-name CPUCreditBalance \
  --dimensions "Name=DBInstanceIdentifier,Value=${DB_INSTANCE:?DB_INSTANCE must name the database}" \
  --start-time "$start" --end-time "$end" --period 300 --statistics Average \
  --query 'sort_by(Datapoints, &Timestamp)[-1].Average' --output text)"

# Only a number leaves this script
if [[ "$value" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
  printf '%.1f\n' "$value"
else
  echo unknown
fi
