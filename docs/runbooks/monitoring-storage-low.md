# Runbook: the monitoring server's disk fills up

- **Trigger:** CloudWatch alarm `aws-datasite-obs-storage-low`: the root disk of the monitoring server is more than 80 % full
  (`disk_used_percent` in the namespace `aws-datasite/servers`, sent by the CloudWatch agent) for two 5-minute values in a row
- **Severity:** warning: the shop isn't affected, and hours to days are left, unless something is running away

## What it detects
Less than 4 of 20 GB are free. On a full disk Prometheus and Tempo can't write any more, Docker can't start a container, and Grafana can't
send its alerts. That last failure would be mailed by [monitoring-silent](monitoring-silent.md), but only after it has happened.

## Why this threshold
- About 25 % is used in normal operation (5 of 20 GB: the system, the images, a month of metrics).
- Prometheus deletes its oldest figures at 12 GB by itself. Tempo deletes traces after a week, whatever their size: it knows no limit in
  bytes. So a sudden growth is most likely Tempo's.
- 80 % leaves 4 GB, enough to look first and to pull a new image if one is needed.
- The figure comes from CloudWatch and not from Grafana, which needs this disk itself. While the server is off, the alarm keeps its state.

## Investigation steps
1. Grafana (`.\scripts\tunnel.ps1 grafana`), dashboard *Servers*, the disk panel over 7 days: a slow rise (more is kept) or a jump (one
   program writes without end)?
2. What takes the room? With an administrator's login, a session on the server:
   ```powershell
   aws ssm start-session --target (aws ec2 describe-instances --filters "Name=tag:Name,Values=aws-datasite-obs" "Name=instance-state-name,Values=running" --query "Reservations[0].Instances[0].InstanceId" --output text)
   ```
   Then, there:
   ```bash
   sudo docker system df -v | head -40
   sudo du -xh --max-depth=3 /var/lib/docker/volumes | sort -h | tail -8
   sudo du -xh --max-depth=2 / 2>/dev/null | sort -h | tail -12
   ```
   The volumes are `datasite-obs_prometheus-data`, `datasite-obs_tempo-data` and `datasite-obs_grafana-data`.
3. Tempo is large: were there load tests in the last week, or does the app send more steps per request than before?
4. Prometheus is close to 12 GB: that is its limit, and it stays there.

## Fix / mitigation
- **Old images:** `sudo docker image prune --all` removes the images that no container uses.
- **Tempo:** keep the traces for a shorter time. `block_retention` stands twice in
  [`tempo.yaml`](../../terraform/modules/observability/files/obs/tempo.yaml); both must be the same. Through the pipeline. Tempo looks for old traces
  once an hour, and deletes them an hour later.
- **Everything is needed:** a larger `volume_size` in [`modules/observability`](../../terraform/modules/observability/variables.tf). The disk can grow
  while the server runs, but the file system has to be enlarged on it (`sudo growpart`, `sudo xfs_growfs /`). It can't shrink.

## Recovery check
The disk panel is below 80 %, and the OK email has come.

## Tested
| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-25 | Replay of the rule over the agent's figures since 2026-12-24 (165 values of 5 minutes) | never | | 25.2 to 25.5 % used |
