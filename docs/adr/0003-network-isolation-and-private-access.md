# ADR-0003: Network isolation and private access

## Context
The application, the database and the dashboards must not be reachable from the internet, and people may reach them only from the company
network or VPN. The servers still need outbound access for updates, container images and the AWS management agent. The budget is small.

## Decision

**One VPC, three tiers in two availability zones.** What a tier can reach is decided by its route table:

| Tier | Route out | Used by |
|---|---|---|
| public | internet gateway | the NAT instance only |
| app | NAT instance (outbound only), S3 gateway endpoint | app and monitoring servers |
| db | none (only the VPC's own local route) | RDS |

- **Security groups:** the app and database groups name each other, and so do the monitoring server's and the database's (port 5432, for the
  database exporter, [ADR-0009](0009-metrics-prometheus-grafana.md)); the NAT instance accepts only the app subnets' ranges. The VPC's default group
  has no rules, and no group accepts anything from the internet.
- **Outbound:** a NAT instance (Amazon Linux with iptables) that forwards only traffic from the two app subnets.
- **Evidence:** VPC flow logs of all accepted and rejected traffic, in a private S3 bucket, kept 30 days.
- **Private access:** AWS Systems Manager (SSM) Session Manager. The agent on the server dials out, so no inbound port, public IP, SSH key or
  bastion host is needed. A dedicated **operator role** may open sessions only
  - on servers tagged with the project,
  - from the company's public address (`aws:SourceIp`), which is kept out of the repository,
  - may resume only its own sessions, and only from the same address (resuming hands out a new token for an open session,
    like starting one),
  - and may end its own sessions from any network.

  A session forwards one port to the laptop: the app on the server itself, or the database through the server. Without traffic it ends after
  60 minutes, set in the Session Manager preferences (document `SSM-SessionManagerRunShell`, AWS default 20). [`scripts/tunnel.ps1`](../../scripts/tunnel.ps1) opens either one (`app` or `db`), after checking the login, the server, the
  database and the local port. A database taking its daily backup (15:00-15:30 UTC) is let through, since it accepts connections
  meanwhile; a stopped one is refused with the running hours, any other state by its name. It reads the profile names from environment
  variables, so they stay out of the repository. It writes a line to `logs/tunnels.log` when a tunnel opens and when it ends, with the
  time and the reason, newest first. For the end it asks AWS when the session ended there, so a timeout is logged as one, with its own
  time, even if the tunnel's window is closed much later. The file stays on the laptop (git-ignored), because the messages hold
  internal addresses.

The operator role and the Session Manager preferences are managed in `00-bootstrap`, which is applied only by hand, not in
`10-network`, which the pipeline applies: so the pipeline doesn't manage the access path into the servers. They were created in
`10-network` and moved with a `removed` block (`destroy = false`: forgotten there, not deleted) and `import` blocks in `00-bootstrap`.
A test checks that only `00-bootstrap` calls the module and that the `removed` block keeps `destroy = false`. The CI apply role may not
change the operator role or the preferences (explicit deny, ADR-0001). The operator role carries no permissions boundary: the project's
boundary denies sessions, so with it every tunnel would be refused; its own policy is the limit.

Code: [`modules/network`](../../terraform/modules/network/main.tf), [`modules/nat-instance`](../../terraform/modules/nat-instance/main.tf),
[`modules/operator-access`](../../terraform/modules/operator-access/main.tf), [`live/10-network`](../../terraform/live/10-network/main.tf),
[`live/00-bootstrap`](../../terraform/live/00-bootstrap/main.tf).

**Who gets in:** a person needs an identity in this AWS account, the operator role, and the company network. **Who does not:** anyone on the
internet (no route, no rule), and an identity in the account that uses the operator role from another network.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| NAT gateway | About $34/month; the NAT instance costs a tenth of that. Trade-off below |
| Interface VPC endpoints instead of NAT | About $8/month each, and SSM alone needs three |
| S3 route for the database tier | Nothing needs it, and it reached any bucket. It existed at first and was removed |
| Site-to-Site VPN + internal load balancer | About $55/month; needs the company's network team |
| AWS Client VPN | At least $73/month per subnet |
| Public load balancer limited to company addresses | Still publicly addressable |
| Bastion host with SSH | An open port and keys to manage |

Prices are estimates for eu-north-1.

## Consequences
- **Single point of failure:** one NAT instance in one zone. If it stops, servers lose outbound access and SSM; the database keeps running.
- **Capacity:** AWS had no `t4g.micro` in one zone on the first attempt, and the apply failed after 52 minutes of retries. The zone is now a variable.
- **Address changes:** if the company's public address changes, the operator role stops working until the list is updated.
- **The address is checked when a session starts or is resumed.** A running session is not checked again; in the test, an open tunnel
  ended with the change of network and was not resumed.
- **"Own session" means the same role session.** AWS compares the session's owner tag with `aws:userid` (role ID and role session
  name). The AWS CLI renews the operator role's 1-hour credentials about 15 minutes before they expire, each time under a new role
  session name. After that, older sessions can't be resumed or ended from the command line; they end after 60 minutes without traffic.
- **A tunnel doesn't survive the laptop's sleep, and it shows the error only when something uses it.** The time of the error alone
  therefore misleads, so the log also notes the laptop's standby times while the tunnel was open (Windows System log). A tunnel whose
  window was closed has no end line.
- **A tunnel's window can still look open after the 60 minutes.** The timeout gets into the log only when the tunnel is used or
  closed. AWS stores when a session ended but not why, so the script calls it a timeout if AWS ended the session first and it had
  been open for at least 60 minutes. Checking every minute instead would show it at once, at the price of a background task and
  constant calls; it was left out.
- **The account's admin role is not bound by the address rule.** It stays as the emergency path.
- **Only people with an AWS identity get in.** A colleague can't simply open the dashboards in a browser.

## Validation
Offline module tests run in the pipeline before every plan. Checked against AWS on 2026-11-23, 2026-11-24, 2026-12-02, 2026-12-04, 2026-12-07 and 2026-12-15:

| Check | Result |
|---|---|
| Db route table | only the local route |
| Inbound security group rules | NAT: only the two app subnets; app, test and default groups: none |
| Connection attempts from a company laptop to the NAT on 22, 80, 443 | 3 REJECT in the flow logs |
| Attempts from other internet addresses on the NAT | 252 REJECT from 172 addresses; none accepted on a port below 1024 |
| Private server without a public IP online in SSM | yes, so outbound through the NAT works |
| Session through the operator role | opened; HTTPS out accepted, SSH out rejected (flow logs) |
| Operator role, IAM policy simulator | 5 of 5: allowed only for project servers from the company address |
| Resume, end and data stream of an own session, IAM policy simulator | Before the resume rule: all three allowed from an outside address. After: resume from outside `implicitDeny`; resume from the company address, end and data stream from both allowed |
| A new session from another network (company VPN off) | Refused: `AccessDeniedException`, "no identity-based policy allows the ssm:StartSession action". CloudTrail records the refused `StartSession` with the operator role and an address outside the company list; a session from the company address a minute later was allowed |
| An open tunnel while the laptop changes to another network | The tunnel ended ("connection was forcibly closed by the remote host") and was not resumed; DBeaver lost its connection |
| Three tunnels open while the laptop slept for 5 minutes | Each failed on its next use, up to 21 minutes after the laptop woke up, with the same message; the program's exit code was 0. AWS still listed the sessions as connected |
| The tunnel log, with a stand-in for the AWS CLI | A lost connection, a refused start, a normal end and Ctrl+C are each logged as such; Ctrl+C still lets the program end its session. Three tunnels writing at the same time lose no line. 24 of 24 planted mistakes caught. The standby times read from the real Windows log match the sleep above |
| The end of a tunnel compared with AWS, with a stand-in for the AWS CLI | A timeout noticed later by Ctrl+C or by an error, an end before 60 minutes, the evening stop, a session AWS still shows as open and a missing answer are each logged as such. 19 of 19 planted mistakes caught |
| The same with the real session times of one day | Of five ends logged before as Ctrl+C or lost connection, two were timeouts, noticed 40 and 20 minutes later; the other three kept their reason. The question to AWS takes about 2 seconds, 6 if the session is still open there |
| Ctrl+C on a real tunnel | Logged as closed; AWS ended the session in the same second |
| Resuming an own open session by hand (`aws ssm resume-session`), same role session | From the company address: allowed. From a phone hotspot (company VPN off), 33 s later: `AccessDeniedException`, "no identity-based policy allows the ssm:ResumeSession action". Ending the same session from the hotspot: allowed. CloudTrail records all three with the operator role and the same role session |
| Resuming a session opened under an earlier role session | Refused from the company address too: the owner check, not the address, decides |
| Moving the operator role to `00-bootstrap` | Plans: `10-network` 0 to add, 0 to change, 0 to destroy, the 3 resources "no longer managed, but will not be destroyed"; `00-bootstrap` 3 to import, 3 to change (the `layer` tag on the role and the document; the role policy only marked sensitive, its value unchanged), 0 to destroy. Afterwards the role's trust, boundary, session length and policy and the document's content are byte-for-byte the same as before; only the tag reads `00-bootstrap`. Both stacks' next plans: no changes. Simulator results unchanged; a tunnel opened through the operator role |
| The operator role protected from the CI apply role, without the boundary (ADR-0001) | Simulator: changing the role's policy or trust, passing it, and changing or deleting the preferences document: explicit deny for the apply role. Afterwards the role's policy, trust and the document are unchanged, only the boundary is gone; a tunnel opened through it |

## Outcome and further improvements
The isolation works as designed in all checks above. Recommended improvement: a second NAT instance in the other zone, if outbound access must survive a failure.
