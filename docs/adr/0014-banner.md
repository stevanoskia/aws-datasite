# ADR-0014: A banner on the shop's pages while it has a problem

## Context
Alerts tell the operator that something is wrong ([ADR-0013](0013-database-alerts.md)); a visitor only sees a slow page or an error and
doesn't know whether to wait, to try again or to report it. The monitoring already knows the answer: Prometheus holds one number for it,
`shop:banner_level` (0 none, 1 degraded, 2 maintenance), worked out from the alerts a visitor would notice. The pages should say it, and
the monitoring must never become a reason for the shop to be slow or down: it runs on one small server of its own.

## Decision
- **One bar above the content of every page,** from the template all pages share
  ([`base.html`](../../app/shop/templates/base.html)), with a fixed text for each level:

  | Level | Text |
  |---|---|
  | 1 degraded | "The shop may be slow, and some requests may fail. The team has been told." |
  | 2 maintenance | "The shop is under maintenance. Please try again later." |

  It is only text: no page and no order is blocked at any level. The API's answers stay as they are.
- **The app asks, in the background** ([`banner.py`](../../app/shop/banner.py)): one thread puts the question to Prometheus every 30 seconds
  and waits at most 2 seconds for the answer. A page only reads the last result, so it never waits for the monitoring. The app knows no
  alert and no limit; those stay in one place, the monitoring's files.
- **No usable answer, no bar.** Prometheus away, too slow, just started (no level yet) or answering something else: the bar disappears with
  that question, and the next good answer counts again.
- **The address** is a parameter in SSM, `/datasite/obs/prometheus`, made by the monitoring's stack. The deploy script reads it when it starts
  a version and hands it to the container. If it can't be read, the deployment goes on and the app runs without a banner, so the shop can
  be built and run before the monitoring exists. The app server's role may read this parameter and the database's address, no other.
- **What can be seen of it:** the metrics `shop_banner_level` and `shop_banner_source_up` (1 while the questions are answered), and one log line
  when the bar changes, when the answers stop and when they are back.

## Alternatives considered
| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Ask Prometheus for each page | Always up to date | Every page waits for the monitoring, and traffic on the shop becomes traffic on it | A page must not depend on the monitoring |
| Grafana calls the app when an alert changes (webhook) | No asking; seconds faster | A way into the app that must be protected; a missed call leaves a wrong bar until the next one | A question repeated every 30 seconds corrects itself |
| The app judges its own error rate and speed | No monitoring needed | A second set of limits beside the alerts', which would disagree with them | One place decides |
| The browser asks, with JavaScript | Open pages change without a reload | An address for the level that anybody can call, and the first script on the pages | The pages are drawn on the server |
| Keep the last bar while there is no answer | The bar doesn't vanish with the monitoring | An old bar could stay for hours after the problem is over | A wrong warning is worse than none |

## Consequences
- **The bar is up to a minute late:** Prometheus works the level out every 30 seconds and the app asks every 30 seconds, on top of the time
  the alert itself needs. It disappears as late. A page that is already open changes when it is loaded again.
- **No bar is not a promise.** It is missing too when the monitoring can't be reached; `shop_banner_source_up` tells the difference.
- **A database that is away gives no bar:** that alert isn't one of the banner's, because the pages then say themselves that the shop can't
  answer.
- **A new monitoring server has a new address.** The app learns it with its next start of a version, so it has to be deployed again; until
  then there is no bar.
- **No cost** and no new opening: the app server could already reach Prometheus, where it sends its figures.

## Validation
- Tests with a stand-in for Prometheus ([`test_banner.py`](../../app/tests/unit/test_banner.py)): each level gives its bar, on the form, the history,
  the error pages, and not in the API; seven kinds of unusable answers (no level, an unknown one, an error, another program's page, nothing)
  take the bar away, and the next good answer brings it back; a Prometheus that needs 5 seconds takes the bar away and holds no page up; one
  that stops, a wrong address and no address leave the shop running; the log says each change once and never the address.
- Tests of the deployment: the container gets the address under the name the app reads; without it the version is deployed all the same; the
  role may read the two addresses only; both stacks use the same parameter name.
- 28 deliberate mistakes, each planted alone in a copy, all caught: 13 in the app (they are in
  [`break_it.py`](../../app/tests/break_it.py)), 15 in the deployment and in the live test. One was missed at first: pages that ask Prometheus
  themselves. The test didn't time the first page, the only one that waited, and does now.
- The workflow [`alerts`](../../.github/workflows/alerts.yml) runs the whole chain: the app fails for real, Grafana's alerts fire, Prometheus works the
  level out, and the test reads the bar from the app's page, and that it is gone after the alerts are over.

## Outcome and further improvements
Visitors are told about a problem by the same alerts that tell the operator, without the shop depending on the monitoring. Recommended next: a
switch for maintenance that is planned, which no alert announces.
