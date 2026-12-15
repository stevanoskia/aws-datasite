# ADR-0014: A banner on the shop's pages while it has a problem

## Context
Alerts tell the operator that something is wrong ([ADR-0013](0013-database-alerts.md)); a visitor only sees a slow page or an error and
doesn't know whether to wait, to try again or to report it. The monitoring already knows the answer: Prometheus holds one number for it,
`shop:banner_level` (0 none, 1 degraded, 2 maintenance), worked out from the alerts a visitor would notice. The pages should say it, and
the monitoring must never become a reason for the shop to be slow or down: it runs on one small server of its own. Maintenance that is
planned is known before anything fails, so no alert announces it: the operator must be able to say it.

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
- **A switch for planned maintenance,** above the alerts. The workflow [`banner`](../../.github/workflows/banner.yml), started by hand, runs a fixed script on
  the app server ([`banner.sh`](../../terraform/modules/app-deploy/scripts/banner.sh), SSM document `datasite-banner`) that takes one of two words:

  | Word | Effect |
  |---|---|
  | `maintenance` | Every page shows the maintenance bar from its next load on, whatever the alerts say |
  | `automatic` | The alerts decide again |

  The switch is a file with the time at which it ends, 12 hours after the click. The app can read it and not change it, and looks at it for
  every page, so it works without Prometheus and at once. The script then loads a page and reports success only if the bar is on it; else it
  restores what was there before. A new version of the app starts with the same switch.
- **The end after 12 hours** is there for a switch that is forgotten: the servers stop at 19:00 and start at 07:00, so no day begins with
  the bar of the day before.
- **What can be seen of it:** the metrics `shop_banner_level` (the bar that is shown, the switch included) and `shop_banner_source_up` (1 while the questions are
  answered), and one log line when the level of the alerts changes, when the answers stop and when they are back. The switch is recorded by the
  workflow, whose runs are named after the word, and by SSM.

## Alternatives considered
| Option | Pros | Cons | Why not chosen |
|---|---|---|---|
| Ask Prometheus for each page | Always up to date | Every page waits for the monitoring, and traffic on the shop becomes traffic on it | A page must not depend on the monitoring |
| Grafana calls the app when an alert changes (webhook) | No asking; seconds faster | A way into the app that must be protected; a missed call leaves a wrong bar until the next one | A question repeated every 30 seconds corrects itself |
| The app judges its own error rate and speed | No monitoring needed | A second set of limits beside the alerts', which would disagree with them | One place decides |
| The browser asks, with JavaScript | Open pages change without a reload | An address for the level that anybody can call, and the first script on the pages | The pages are drawn on the server |
| The switch as a setting of the app, changed by a deployment | No new script | The app restarts to announce maintenance, and again to end it | Two short outages for a text |
| The switch as a silent alert in Grafana | One source for the level | Doesn't work while the monitoring is down, which maintenance may be about; needs somebody in Grafana | The switch must work alone |
| The switch in memory (`/run`), gone when the server stops | No end time needed | The folder that the container reads is gone after every night, and with it the certainty that the app starts | An end time does the same without that risk |
| A switch without an end | Longer maintenance in one go | Forgotten once, it tells visitors for days not to come | Longer maintenance is one more click |
| Keep the last bar while there is no answer | The bar doesn't vanish with the monitoring | An old bar could stay for hours after the problem is over | A wrong warning is worse than none |

## Consequences
- **The bar is up to a minute late:** Prometheus works the level out every 30 seconds and the app asks every 30 seconds, on top of the time
  the alert itself needs. A page that is already open changes when it is loaded again.
- **It stays for about five minutes after the last problem,** because the alerts about errors and speed look at the last five minutes. That is
  also the time in which a problem that comes back is still the same one.
- **No bar is not a promise.** It is missing too when the monitoring can't be reached; `shop_banner_source_up` tells the difference.
- **A database that is away gives no bar:** that alert isn't one of the banner's, because the pages then say themselves that the shop can't
  answer.
- **A new monitoring server has a new address.** The app learns it with its next start of a version, so it has to be deployed again; until
  then there is no bar.
- **The deploy user can switch the bar** without an approval, like it can deploy. It can't choose the text or the time.
- **A version from before the switch doesn't show it.** The workflow then says so and nothing has changed; the version has to be deployed again, or
  a newer one.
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
- Tests of the switch: the app shows the bar above any level and without Prometheus, ends it at the time in the file, and takes a damaged file for no
  switch; the script with stand-ins for the server's programs (12 hours, off, off twice, a deployment in between, an app that doesn't show
  it, an app that is down, another word); SSM takes the two words only; the deploy user may run this document and still no other; the
  workflow's messages, and that other text is refused before it reaches the server. 27 deliberate mistakes, all caught. One was missed
  at first: the script without the number of the app's port.

**On the servers,** with a load test that asks for more than the database can answer (`read-heavy`, 5 per second for 5 minutes):

| Event | Time (Berlin) |
|---|---|
| Grafana: too slow, too many errors | 14:10:00 |
| The bar is on the pages | 14:10:25 |
| Grafana: no free connection | 14:11:00 |
| The last failed request | 14:13:29 |
| The last alert is over | 14:18:15 |
| The bar is gone | 14:18:55 |

One incident for the three alerts, so the level stayed at 1. The order form was opened 25 times meanwhile and took 13 ms at most. The operator's
emails named the same alerts.

The switch on the servers, run by hand four times:

| Check | Result |
|---|---|
| `maintenance` | The bar was on the page the script loaded, at once; 11 to 23 seconds after the click, the time GitHub needs to start a run |
| `maintenance` again, while it is on | Again 12 hours from then |
| `automatic` | The bar is gone, `shop_banner_level` is 0 |
| The app meanwhile | No restart, no server error |
| IAM policy simulator, deploy role | `datasite-banner` allowed, `datasite-migrate` still denied |

One click meant as "off" announced maintenance again, because the form had `maintenance` preselected. Now it is `automatic`, so a click without a
choice does no harm.

## Outcome and further improvements
Visitors are told about a problem by the same alerts that tell the operator, and about planned maintenance by the operator, without the shop
depending on the monitoring. Recommended: an end time and a reason in the maintenance text, when longer maintenance is planned.
