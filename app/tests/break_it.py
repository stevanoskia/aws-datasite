"""Breaks one thing at a time in a copy of the app and checks that its tests notice it.
Run by hand (the app workflow's "Run workflow" button); needs the same PostgreSQL as the tests.

    python tests/break_it.py [part of parts, such as 1/4]     the workflow runs four parts side by side, each with its own database"""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
M, S, D, OBS, SET, MOD, SV, PG, E, B, R, T = (
    f"shop/{name}.py" for name in "main sql database observe settings models service pages errors banner reports traces".split()
)
BASE = "shop/templates/base.html"
AWAY = "shop/templates/unavailable.html"
# For mistakes that quicker tests also catch: the slow test then runs on its own, so that it is seen to fail too
OUTAGE = ["tests/integration/test_outage.py"]
REAL_STEPS = ["tests/integration/test_request_steps.py"]
PRIVATE = ["tests/unit/test_traces.py::test_no_trace_holds_a_value_or_an_address"]
PAGER = "shop/templates/_pager.html"
MISTAKES = [
    (SV, "products locked in any order", "sorted(new.lines, key=lambda line: line.product_id)", "new.lines"),
    (SV, "order without transaction", "    with db.transaction():\n        prices", "    if True:\n        prices"),
    (SV, "missing stock ignored", "quantity=line.quantity) == 0:", "quantity=line.quantity) == -1:"),
    (SV, "unknown products ignored", "if len(prices) != len(lines):", "if False:"),
    (SV, "wrong total", "sum(prices[line.product_id] * line.quantity for", "sum(prices[line.product_id] for"),
    (M, "stock not given back", 'if change.status in ("cancelled", "returned"):', 'if change.status == "returned":'),
    (M, "any status change allowed", "if payment_status is None:", "if False:"),
    (SV, "page 1 skipped", "limit=page_size + look_ahead, offset=(page - 1) * page_size)", "limit=page_size + look_ahead, offset=page * page_size)"),
    (S, "the order history passes its index by", "where customer_id = %(customer_id)s\n    order by created_at desc", "where customer_id + 0 = %(customer_id)s\n    order by created_at desc"),
    (S, "an order's payments pass their index by", "from shop.payments\n    where order_id = %(order_id)s", "from shop.payments\n    where order_id + 0 = %(order_id)s"),
    (S, "a status change passes the index on payments by", "set status = %(status)s where order_id = %(order_id)s", "set status = %(status)s where order_id + 0 = %(order_id)s"),
    (S, "the list by status passes its index by", "where status = %(status)s\n    order by created_at, id", "where status || '' = %(status)s\n    order by created_at, id"),
    (S, "the event counts pass their index by", "where created_at >= %(start)s and created_at < %(end)s\n    group by", "where created_at + interval '0' >= %(start)s and created_at + interval '0' < %(end)s\n    group by"),
    (S, "the reviews of a product pass their index by", "from shop.reviews\n    where product_id = %(product_id)s", "from shop.reviews\n    where product_id + 0 = %(product_id)s"),
    (S, "all reviews of a product sorted for the newest", "from shop.reviews\n    where product_id = %(product_id)s\n    order by created_at desc, id desc", "from shop.reviews\n    where product_id = %(product_id)s\n    order by created_at + interval '0' desc, id desc"),
    (S, "the customer by email passes the index by", "where lower(email) = lower(%(email)s)", "where lower(email || '') = lower(%(email)s)"),
    (S, "the ends of the top products' period pass their index by", "from shop.orders where created_at >= %(start)s and created_at < %(end)s offset 0", "from shop.orders where created_at + interval '0' >= %(start)s and created_at + interval '0' < %(end)s offset 0"),
    (S, "the lowest order of the period searched from order 1", " offset 0) placed", ") placed"),
    (S, "the lines of all orders read for the top products", "        and i.order_id between (select low from bounds) and (select high from bounds)\n", ""),
    (S, "the last order of the period left out", "between (select low from bounds) and (select high from bounds)", "between (select low from bounds) and (select high - 1 from bounds)"),
    (S, "one plan for all periods possible", "    order by t.revenue desc, t.product_id\n    \"\"\",\n    prepare=False,\n", "    order by t.revenue desc, t.product_id\n    \"\"\",\n"),
    (S, "one plan for all statuses possible", "    limit %(limit)s\n    \"\"\",\n    prepare=False,\n", "    limit %(limit)s\n    \"\"\",\n"),
    (D, "a statement's own rule on preparing ignored", ", prepare=query.prepare)", ")"),
    (SV, "color ignored", 'Jsonb({"color": color}) if color else None', "None"),
    (E, "lost connections not handled", 'return KINDS["connection_lost"]  # no answer', 'return KINDS["database_error"]  # no answer'),
    (E, "a full pool not handled", 'Kind("pool_exhausted", 503,', 'Kind("pool_exhausted", 500,'),
    (E, "timeouts not handled", '    "57014": "statement_timeout",\n', ""),
    (E, "unknown customers not handled", '    "23503": "unknown_reference",\n', ""),
    (E, "a wait for a connection always blamed on busy ones", 'KINDS["pool_exhausted" if last == self.OPENED else last]', 'KINDS["pool_exhausted"]'),
    (E, "no attempt ended yet called a full pool", 'return KINDS["database_unreachable"]\n        return', 'return KINDS["pool_exhausted"]\n        return'),
    (E, "a failed attempt not recorded", "                record.failed(error)\n", "                pass\n"),
    (E, "a working attempt not recorded", "            record.succeeded()\n", ""),
    (E, "the pool's line with the address kept", '        if record.msg == "error connecting in %r: %s":\n            return False\n', ""),
    (E, "the role's limit called unreachable", '    ("too many connections for role", "connection_limit_role"),\n', ""),
    (E, "a wrong password called unreachable", '    ("password authentication failed", "login_failed"),\n', ""),
    (E, "a database that is starting is waited for", '{"database_unreachable", "database_starting", "login_failed"}', '{"database_unreachable", "login_failed"}'),
    (E, "a role's limit counts as the database away", '{"database_unreachable", "database_starting", "login_failed"}', '{"database_unreachable", "database_starting", "login_failed", "connection_limit_role"}'),
    (E, "the reason of an immediate answer lost", "            return error.kind  #", "            pass  #"),
    (D, "pause between attempts not capped", "        self.delay = min(self.delay, RETRY_PAUSE_MAX)\n", ""),
    (D, "the capped pool not used", "        self.pool = ShopPool(", "        self.pool = ConnectionPool("),
    (D, "the pool gives up after 5 minutes", "            reconnect_timeout=math.inf,\n", ""),
    (D, "connections not checked before they are lent", "            check=check,\n", ""),
    (D, "requests wait although the database is away", 'if down and not self.pool.get_stats().get("pool_available"):', "if False:"),
    (D, "requests refused although a connection is free", 'if down and not self.pool.get_stats().get("pool_available"):', "if down:"),
    (D, "the database's state not shown", "value=1 if self.record.last_attempt == ConnectRecord.OPENED else 0", "value=1"),
    (M, "pages answer a database failure in JSON", 'if request.url.path.startswith("/shop"):\n            return pages.unavailable', 'if False:\n            return pages.unavailable'),
    (PG, "a sent form is sent again by itself", 'kind.retry_after if request.method == "GET" else None', "kind.retry_after"),
    (PG, "a failed page not counted by its kind", "        stats.error = kind.name\n", "        pass\n"),
    (AWAY, "a failed page doesn't load again by itself", '<meta http-equiv="refresh" content="{{ refresh }}">', ""),
    (AWAY, "no hint to look in the order history", ">order history</a>", ">orders</a>"),
    (D, "outage: pause between attempts not capped", "        self.delay = min(self.delay, RETRY_PAUSE_MAX)\n", "", OUTAGE),
    (D, "outage: requests wait although the database is away", 'if down and not self.pool.get_stats().get("pool_available"):', "if False:", OUTAGE),
    (D, "outage: connections not checked before they are lent", "            check=check,\n", "", OUTAGE),
    (D, "outage: the database's state not shown", "value=1 if self.record.last_attempt == ConnectRecord.OPENED else 0", "value=1", OUTAGE),
    (M, "outage: pages answer a database failure in JSON", 'if request.url.path.startswith("/shop"):', "if False:", OUTAGE),
    (M, "database errors without a kind", "    app.add_exception_handler(psycopg.Error, database_failed)\n", ""),
    (M, "no Retry-After", 'headers = {"Retry-After": str(kind.retry_after)} if kind.retry_after else None', "headers = None"),
    (M, "health without the cause", '"error": problem.name, "version"', '"version"'),
    (OBS, "no request ID in the answer", '"request_id": stats.request_id if stats else None}', '"request_id": None}'),
    (OBS, "error answers not counted", "                self.metrics.errors.labels(stats.error, route).inc()\n", "                pass\n"),
    (OBS, "no error in the request's log line", '                fields["error"] = stats.error\n', "                pass\n"),
    (PG, "pages without escaping", 'templates.env.globals["cost"] = current_request.get', 'templates.env.globals["cost"] = current_request.get\ntemplates.env.autoescape = False'),
    (PG, "other web sites may order", "if not from_this_site(request):", "if False:"),
    (PG, "origin not checked", "return origin is None or origin ==", "return True or origin =="),
    (PG, "fetch site not checked", '("same-origin", "none")', '("same-origin", "none", "same-site", "cross-site")'),
    (PG, "reload places the order again", 'placed={placed[\'id\']}", status_code=303)', 'placed={placed[\'id\']}", status_code=200)'),
    (PG, "history of another customer", "service.order_history(db, customer, page_number, PAGE_SIZE, look_ahead=1)", "service.order_history(db, 1, page_number, PAGE_SIZE, look_ahead=1)"),
    (PG, "unknown product crashes the page", "        try:\n            with database.session() as db:\n                found = service.product(db, product_id)\n        except HTTPException as error:\n            return problem(request, error)\n", "        with database.session() as db:\n            found = service.product(db, product_id)\n"),
    (PG, "empty box is an error", "return int(text) if text else None", "return int(text)"),
    (PG, "next shown on a full last page", "len(rows) > page_size", "len(rows) >= page_size"),
    (SV, "search reads no extra row", "limit=page_size + look_ahead,\n        offset", "limit=page_size,\n        offset"),
    (PG, "wrong page address answered with JSON", 'if not request.url.path.startswith("/shop"):', "if True:"),
    (PG, "filters lost on the next page", '{"q": q, "color": color, "category_id": category, "size": size}', '{"q": q, "size": size}'),
    (PG, "color not searched on the page", "service.search_products(db, q, category, color or None,", "service.search_products(db, q, category, None,"),
    (PAGER, "previous goes to the wrong page", "dict(search, page=page - 1)", "dict(search, page=page)"),
    (BASE, "cost not shown", "<b>{{ used.db_queries }}</b>", "<b>0</b>"),
    (S, "stock below zero tried", "and quantity >= %(quantity)s", ""),
    (S, "order not locked", "where id = %(order_id)s for update", "where id = %(order_id)s"),
    (S, "other customers' orders shown", "where customer_id = %(customer_id)s\n", "where customer_id >= %(customer_id)s\n"),
    (S, "oldest orders first", "order by created_at desc, id desc\n    limit %(limit)s offset", "order by created_at, id\n    limit %(limit)s offset"),
    (S, "email in exact case only", "lower(email) = lower(%(email)s)", "email = %(email)s"),
    (S, "search in exact case only", "p.name ilike", "p.name like"),
    (S, "inactive products found", "where p.is_active\n      and", "where"),
    (S, "inactive products sold", "and is_active\n", "\n"),
    (S, "wildcards in the search text", "replace(\"%\", \"\\\\%\")", "replace(\"%\", \"%\")"),
    (S, "cancelled orders are sales", "and o.status not in ('cancelled', 'returned')", ""),
    (S, "last day included", "where created_at >= %(start)s and created_at < %(end)s\n    group by event_type", "where created_at >= %(start)s and created_at <= %(end)s + interval '1 day'\n    group by event_type"),
    (S, "statements without name", 'f"{first} /* {self.name} */ {rest}"', 'f"{first} {rest}"'),
    (D, "password read only once", "kwargs=settings.connection_kwargs,", "kwargs=settings.connection_kwargs(),"),
    (D, "app waits for the database", "self.pool.open(wait=False)", "self.pool.open(wait=True, timeout=5)"),
    (D, "errors not counted", "self.metrics.query_errors.labels(query.name, error.sqlstate or \"none\").inc()", "pass"),
    (OBS, "address as label", 'route = getattr(scope.get("route"), "path", "unmatched")', 'route = scope["path"]'),
    (OBS, "request ID not checked", 'sent if re.fullmatch(r"[A-Za-z0-9-]{1,64}", sent) else uuid.uuid4().hex', "sent or uuid.uuid4().hex"),
    (OBS, "address in the log", '"status": status,\n                "duration_ms"', '"status": status, "query": str(scope["query_string"]),\n                "duration_ms"'),
    (SET, "server not checked", 'env.get("DB_SSLMODE", "verify-full")', 'env.get("DB_SSLMODE", "require")'),
    (SET, "no statement timeout", " -c statement_timeout={self.statement_timeout_ms}", ""),
    (SET, "prepare setting ignored", '"prepare_threshold": self.prepare_threshold,', '"prepare_threshold": 5,'),
    (SET, "password kept", 'self.db_password_file.read_text(encoding="utf-8").strip()', '_once(self.db_password_file)'),
    (SET, "pool larger than the memory allows", 'env.get("POOL_MAX", "4")', 'env.get("POOL_MAX", "10")'),
    (B, "banner: a strange answer ends the reader", "except Exception as error:", "except OSError as error:"),
    (B, "banner: the last bar stays without an answer", "level, problem = 0, type(error).__name__", "level, problem = self.level, type(error).__name__"),
    (B, "banner: waits long for an answer", "timeout=PATIENCE)", "timeout=60)"),
    (B, "banner: every page asks Prometheus itself", "        return BARS[self.shown]", "        self._update()\n        return BARS[self.shown]"),
    (B, "banner: any number is a level", "if level not in BARS:", "if False:"),
    (B, "banner: maintenance looks like degraded", 'MAINTENANCE: Bar("maintenance"', 'MAINTENANCE: Bar("degraded"'),
    (B, "banner: asks for another figure", '"shop:banner_level"})', '"shop:banner_firing"})'),
    (B, "banner: the same problem logged every time", "if problem and not self.problem:", "if problem:"),
    (B, "banner: the level not measured", "shown.set_function(lambda: self.shown)", "pass"),
    (B, "banner: no sign that nothing answers", "lambda: 0 if self.problem else 1", "lambda: 1"),
    (B, "banner: the switch never ends", "time.time() < int(self.switch.read_text())", "0 < int(self.switch.read_text())"),
    (B, "banner: the switch only without an alert", "MAINTENANCE if self._switched_on() else self.level", "self.level or (MAINTENANCE if self._switched_on() else 0)"),
    (B, "banner: a strange switch file breaks the pages", "except OSError, ValueError:", "except OSError:"),
    (SET, "banner: switch not read", 'Path(env["BANNER_SWITCH"]) if env.get("BANNER_SWITCH") else None', "None"),
    (M, "banner: never started", "        banner.start()\n", ""),
    (SET, "banner: address not read", 'prometheus_address=env.get("PROMETHEUS_ADDRESS", "")', 'prometheus_address=""'),
    (BASE, "banner: not on the pages", "{% if bar %}", "{% if false %}"),
    (R, "reports: kept for ever", "if kept_at is None or clock() - kept_at >= self.keep:", "if kept_at is None:"),
    (R, "reports: never kept", "            self._kept[question] = (kept_at, data_from, rows)\n", ""),
    (R, "reports: the age counts from the end of the calculation", "                    rows = calculate()\n", "                    rows = calculate()\n                    read_at = clock()\n"),
    (R, "reports: the values don't belong to the question", "question = (report.name, *sorted(values.items()))", "question = (report.name,)"),
    (R, "reports: the report doesn't belong to the question", "question = (report.name, *sorted(values.items()))", "question = tuple(sorted(values.items()))"),
    (R, "reports: several calculations at a time", "threading.Lock() for report in reports", "threading.Semaphore(8) for report in reports"),
    (R, "reports: one calculation at a time for all reports together", "{report.name: threading.Lock() for report in reports}", "dict.fromkeys([report.name for report in reports], threading.Lock())"),
    (R, "reports: who waited calculates again", "                found = self._find(question)  # the one before", "                found = None  # the one before"),
    (R, "reports: waits without an end", "turn.acquire(timeout=self.patience)", "turn.acquire(timeout=15)"),
    (R, "reports: a kept answer waits for its turn too", "        found = self._find(question)\n        if not found and look_up", "        found = None\n        if not found and look_up"),
    (R, "reports: a failure keeps the turn", "            finally:\n                turn.release()\n        self", "            finally:\n                if question in self._kept:\n                    turn.release()\n        self"),
    (R, "reports: no limit for the memory", "while len(self._kept) > self.at_most:", "while False:"),
    (R, "reports: the newest answer goes first", "del self._kept[next(iter(self._kept))]", "self._kept.popitem()"),
    (R, "reports: an answer calculated again counts as old", "            self._kept.pop(question, None)  # added", "            pass  # added"),
    (R, "reports: a refusal not counted", '                self._answers.labels(report.name, "busy").inc()\n', ""),
    (R, "reports: a kept answer not counted", '        self._answers.labels(report.name, "kept").inc()\n', ""),
    (E, "reports: a busy report is an error of the app", '    if isinstance(error, ReportBusy):\n        return KINDS["report_busy"]\n', ""),
    (M, "reports: top products not limited to one calculation", "return report(response, sql.TOP_PRODUCTS, finished_list, start=period.start, end=period.end, limit=limit)", "return database.session().__enter__().all(sql.TOP_PRODUCTS, start=period.start, end=period.end, limit=limit)"),
    (M, "reports: the number of products left out of the question", "end=period.end, limit=limit)", "end=period.end, limit=10)"),
    (M, "reports: no age in the answer", '        response.headers["Age"] = str(int(age))\n', ""),
    (M, "reports: the setting ignored", "keep=settings.report_keep_seconds)", "keep=0)"),
    (R, "lists: looked up only while nothing is calculated", "if not found and look_up and (stored", "if not found and look_up and not self._turns[report.name].locked() and (stored"),
    (R, "lists: looked up for every request", "            self._keep(question, clock(), clock() - age, rows)\n", ""),
    (R, "lists: kept answers of a list look new", "self._keep(question, clock(), clock() - age, rows)", "self._keep(question, clock(), clock(), rows)"),
    (R, "lists: an old list is not kept", "self._keep(question, clock(), clock() - age, rows)", "self._keep(question, clock() - age, clock() - age, rows)"),
    (R, "lists: not counted", '            self._answers.labels(report.name, "stored").inc()\n', ""),
    (M, "lists: not looked up", "sql.TOP_PRODUCTS, finished_list, start", "sql.TOP_PRODUCTS, start"),
    (M, "lists: the age in every row", 'row.pop("age")', 'row["age"]'),
    (S, "lists: used however old they are", "\n      and l.calculated_at > now() - interval '4 days'", ""),
    (S, "lists: another period's list", "where l.start_day = %(start_day)s and l.end_day", "where %(start_day)s::date is not null and l.end_day"),
    (S, "lists: always all 100 products", " and l.rank <= %(limit)s", " and %(limit)s > 0"),
    (S, "lists: not in the order of the report", "order by l.rank", "order by l.product_id"),
    (S, "daily sales of a day too few", "where day >= %(start)s and day < %(end)s", "where day > %(start)s and day < %(end)s"),
    (MOD, "the running day in the default period", "end or datetime.now(UTC).date()", "end or datetime.now(UTC).date() + timedelta(days=1)"),
    (SET, "reports: the time not read from the settings", 'float(env.get("REPORT_KEEP_SECONDS", "300"))', "300"),
    (OBS, "traces: the address as the name", 'whole = Step(f"{method} {route}"', 'whole = Step(f"{method} {scope[\'path\']}"', PRIVATE),
    (OBS, "traces: the search text kept", '"http.route": route, "http.response', '"http.route": route, "url.query": scope["query_string"].decode(), "http.response', PRIVATE),
    (D, "traces: the database's message kept", "failed = error.sqlstate or type(error).__name__", "failed = str(error)", PRIVATE),
    (T, "traces: a request waits while the list is full", "self.waiting.put_nowait(trace)", "self.waiting.put(trace, timeout=2)"),
    (T, "traces: no limit for the memory", "queue.Queue(AT_MOST)", "queue.Queue()"),
    (T, "traces: sent by the request itself", "            self.waiting.put_nowait(trace)\n", "            self.waiting.put_nowait(trace)\n            self._send_waiting()\n"),
    (T, "traces: waits long for Tempo", "timeout=PATIENCE)", "timeout=60)"),
    (T, "traces: a refusal not noticed", "if answer.status != 200:", "if False:"),
    (T, "traces: a refusal in part not noticed", 'if int(partly.get("rejectedSpans") or 0):', "if False:"),
    (T, "traces: a strange answer ends the sender", "except Exception as error:", "except OSError as error:"),
    (T, "traces: the same problem logged every time", "if problem and not self.problem:", "if problem:"),
    (T, "traces: dropped ones count as sent", "(self.dropped if problem else self.sent)", "self.sent"),
    (T, "traces: a full list not counted", "            self.dropped.inc()\n", "            pass\n"),
    (T, "traces: the last ones not sent", "            self._send_waiting()\n        self._send_waiting()\n", "            self._send_waiting()\n"),
    (T, "traces: the time of day missing", "str(trace.began + round(", "str(round("),
    (T, "traces: steps not below their request", "_new_id(), root, {})", '_new_id(), "", {})'),
    (T, "traces: a failed step not marked", '        span["status"] = {"code": 2}  # Grafana shows it in red\n', ""),
    (OBS, "traces: a refusal marked as a failure", 'stats.error if status >= 500 else "")', "stats.error)"),
    (OBS, "traces: any request ID taken as a trace's ID", 'request_id if re.fullmatch(r"(?!0{32})[0-9a-f]{32}", request_id) else', "request_id or"),
    (OBS, "traces: an ID of zeros taken", '(?!0{32})', ""),
    (OBS, "traces: the log line doesn't name the trace", '                    fields["trace_id"] = trace_id\n', "                    pass\n"),
    (OBS, "traces: a duration names the request instead of its trace", 'exemplar = {"trace_id": trace_id}', 'exemplar = {"trace_id": request_id}'),
    (OBS, "traces: a duration names no trace", ".observe(seconds, exemplar)", ".observe(seconds)"),
    (OBS, "traces: durations without a trace name one", "            exemplar = None\n", '            exemplar = {"trace_id": request_id}\n'),
    (M, "traces: every reader gets the new format", 'choose_encoder(request.headers.get("accept", ""))', 'choose_encoder("application/openmetrics-text")'),
    (M, "traces: nobody gets the new format", 'choose_encoder(request.headers.get("accept", ""))', 'choose_encoder("")'),
    (OBS, "traces: the health checks traced", 'UNTRACED = ("/health", ', "UNTRACED = ("),
    (OBS, "traces: unknown addresses traced", '"/metrics", "unmatched")', '"/metrics")'),
    (OBS, "traces: collected although nobody takes them", "if self.traces.address and route not in", "if route not in"),
    (D, "traces: statements missing", "            add_step(query.name, started, failed)\n", ""),
    (D, "traces: a commit called a rollback", '                    name = "commit"\n', ""),
    (D, "traces: a wait in vain missing", '            add_step("wait for a connection", started, "pool_timeout")\n', ""),
    (R, "traces: the wait for a report missing", '            add_step("wait for the report\'s turn", started, "" if my_turn else "report_busy")\n', ""),
    (PG, "traces: the drawing of a page missing", '    add_step("make the page", started)\n', ""),
    (M, "traces: never started", "        traces.start()\n", ""),
    (M, "traces: not stopped with the app", "        traces.stop()  # the last requests are over\n", ""),
    (SET, "traces: address not read", 'traces_address=env.get("TRACES_ADDRESS", "")', 'traces_address=""'),
    (D, "traces, real database: a statement without its duration", "add_step(query.name, started, failed)", "add_step(query.name, time.perf_counter(), failed)", REAL_STEPS),
    (D, "traces, real database: the commit counted from the first statement", "                finally:\n                    started = time.perf_counter()\n", "                finally:\n                    pass\n", REAL_STEPS),
    (D, "traces, real database: no transaction at all", "            with self.connection.transaction():\n", "            if True:\n", REAL_STEPS),
    (MOD, "a product twice", "if len({line.product_id for line in self.lines}) != len(self.lines):", "if False:"),
    (MOD, "negative quantities", "quantity: int = Field(ge=1, le=100)", "quantity: int = Field(le=100)"),
    (MOD, "unknown fields accepted", 'extra="forbid"', 'extra="ignore"'),
    (MOD, "endless periods", "<= timedelta(days=366)", "<= timedelta(days=36600)"),
]  # fmt: skip
ONCE = "\n\n_kept = {}\n\n\ndef _once(path):\n    return _kept.setdefault(path, path.read_text().strip())\n"

# Everything the tests read: the connection budget compares the deploy script and Grafana's data sources with the logins
FOLDERS = ["app", "db", "terraform/modules"]
# The quick tests first: a mistake they catch skips the slow ones (the outage alone takes about 25 s)
ALL_TESTS = ["tests/unit", "tests/integration"]


def copy(tmp: str) -> None:
    for folder in FOLDERS:
        shutil.copytree(ROOT / folder, Path(tmp, folder), ignore=shutil.ignore_patterns(".venv", "__pycache__", ".terraform"))


def result(tmp: str, tests: list[str]) -> tuple[str, str]:
    """passed, failed (a test noticed something) or broken (the tests could not run), and pytest's line about it."""
    command = [sys.executable, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider", *tests]
    try:
        run = subprocess.run(command, cwd=Path(tmp, "app"), capture_output=True, text=True, timeout=300, env=os.environ)
    except subprocess.TimeoutExpired:
        return "broken", "timeout"
    failed = [line for line in run.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))]
    outcome = {0: "passed", 1: "failed" if failed else "broken"}.get(run.returncode, "broken")
    return outcome, (failed or run.stdout.splitlines() or ["-"])[-1]


# A test that fails in every copy would "catch" every mistake
with tempfile.TemporaryDirectory() as tmp:
    copy(tmp)
    outcome, reason = result(tmp, ALL_TESTS)
    if outcome != "passed":
        sys.exit(f"the tests don't pass without a mistake, so this run would prove nothing: {reason}")
    print("without a mistake all tests pass", flush=True)

part, parts = map(int, (sys.argv[1] if len(sys.argv) > 1 else "1/1").split("/"))
mine = MISTAKES[part - 1 :: parts]
missed = 0
for file, name, old, new, *only in mine:
    with tempfile.TemporaryDirectory() as tmp:
        copy(tmp)
        path = Path(tmp, "app", file)
        text = path.read_text(encoding="utf-8")
        if text.count(old) != 1:
            print("NOT APPLIED", file, "|", name, "|", text.count(old), "places")
            missed += 1
            continue
        path.write_text(text.replace(old, new) + (ONCE if "_once(" in new else ""), encoding="utf-8")
        outcome, reason = result(tmp, only[0] if only else ALL_TESTS)
    caught = outcome == "failed"
    print("caught     " if caught else "MISSED     ", file, "|", name, "|", reason[:140], flush=True)
    missed += not caught
print(len(mine) - missed, "of", len(mine), "caught;", len(MISTAKES), "in all parts")
sys.exit(1 if missed else 0)
