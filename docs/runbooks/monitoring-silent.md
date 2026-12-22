# Runbook: the monitoring has fallen silent

- **Trigger:** CloudWatch alarm `aws-datasite-obs-silent`: no heartbeat from Grafana for 15 minutes, on a working day between 07:00 and
  19:00. The heartbeat is a Grafana rule (`heartbeat`) that always fires and sends one message a minute to a topic without any email
- **Severity:** warning: the shop may be fine, but nobody would be told if it weren't. Grafana's alerts about the database and the app don't
  reach anybody, and the shop's banner comes only by its switch. The CloudWatch alarms about the database instance still work

## What it detects
The heartbeat goes the way of every alert: Prometheus answers, Grafana works out the rule, and the message leaves with the server's role
through the NAT server. No message means that one of these has stopped, so an alert would not get through either. It says nothing about
the shop or the database.

## Why this threshold
- A changed file restarts Grafana for about a minute, and in the morning Grafana is ready about a minute after the server's start. Neither
  leaves three periods of 5 minutes in a row without a message.
- At any other time the server is off. The alarm then keeps its state and mails nothing.
- If the server doesn't start in the morning, the email comes at about 07:15.

## Investigation steps
1. Do the servers run, and do they answer? (Single-line commands; they only read.)
   ```powershell
   aws ec2 describe-instances --filters "Name=tag:project,Values=aws-datasite" "Name=instance-state-name,Values=pending,running,stopping,stopped" --query "Reservations[].Instances[].[Tags[?Key=='Name']|[0].Value,State.Name]" --output table
   aws ssm describe-instance-information --query "InstanceInformationList[].[ComputerName,PingStatus,LastPingDateTime]" --output table
   ```
   - **`aws-datasite-obs` isn't running:** nothing on it can send.
   - **`aws-datasite-nat` isn't running, or the servers aren't `Online`:** nothing gets out of the network.
2. Has "Database down" been mailed too, although the shop works? Then Grafana runs, and Prometheus has stopped: without it no rule gets
   an answer ([db-down](db-down.md)).
3. What did they write last?
   ```powershell
   aws logs tail /datasite/obs --since 1h --log-stream-names grafana | Select-Object -Last 20
   aws logs tail /datasite/obs --since 1h --log-stream-names prometheus | Select-Object -Last 20
   ```
   Grafana writes several lines a minute, so an old last line is the moment it stopped. Lines with `level=error` about `sns` mean that it
   runs, but its messages are refused or don't get out.
4. Did something change? The last runs of the `infra` workflow.

## Fix / mitigation
With an administrator's login:
- **A server is off:** start it (this is the monitoring server; the other one is `aws-datasite-nat`), then look at its schedule
  ([ADR-0004](../adr/0004-servers-and-automatic-stop.md)):
  ```powershell
  aws ec2 start-instances --instance-ids (aws ec2 describe-instances --filters "Name=tag:Name,Values=aws-datasite-obs" "Name=instance-state-name,Values=stopped" --query "Reservations[0].Instances[0].InstanceId" --output text)
  ```
- **Grafana or Prometheus has stopped:** run the server's association once more, which starts its containers again:
  ```powershell
  aws ssm start-associations-once --association-ids (aws ssm list-associations --association-filter-list key=AssociationName,value=datasite-obs-stack --query "Associations[0].AssociationId" --output text)
  ```
- **Its messages are refused:** a change of the server's role or of the topics (`40-observability`): revert the commit
  ([deployment.md](../deployment.md)).

## Recovery check
The messages come again, several in 5 minutes, and the OK email follows:
```powershell
aws cloudwatch get-metric-statistics --namespace AWS/SNS --metric-name NumberOfMessagesPublished --dimensions Name=TopicName,Value=aws-datasite-heartbeat --start-time (Get-Date).ToUniversalTime().AddHours(-1).ToString("s") --end-time (Get-Date).ToUniversalTime().ToString("s") --period 300 --statistics Sum --query "sort_by(Datapoints,&Timestamp)[].[Timestamp,Sum]" --output table
```

## Tested
The workflow `alerts` stops Prometheus, and then Grafana, whenever the rules change, and watches the heartbeat
([ADR-0013](../adr/0013-database-alerts.md)).

| Date | How it was triggered | Fired after | Recovered after | Notes |
|---|---|---|---|---|
| 2026-12-22 | The alarm's formula over real figures of 9 to 22 December that come once a minute while the server runs | not at all | | 144 values on every working day, none at night or on a weekend; no alarm is right |
| 2026-12-22 | The same formula over a topic that has never sent anything, as if the server didn't start | 15 min | | No figures count as no message |
| 2026-12-22 | Workflow `alerts`, at the servers' own times: Prometheus stopped | | 39 s after Prometheus' start | There is no CloudWatch in the workflow: it counts the heartbeats, and none came any more. `db-down` was mailed |
| 2026-12-22 | Workflow `alerts`: Grafana stopped and started | | 37 s after Grafana's start | The start sent no email |
| 2026-12-22 | On the server: Grafana's container stopped for 18 minutes | 15 min 19 s | 1 min 44 s after its start | One email when it fired, one when it was over |
