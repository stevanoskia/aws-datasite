"""The steps of a request, with a stand-in for Tempo that keeps what it is sent, and one for the database's connections.

What would hurt: personal data in a trace, a request that waits for the monitoring or fails because of it, memory that fills up
while Tempo is away, and a trace that names the wrong step."""

import asyncio
import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from psycopg import errors
from psycopg_pool import PoolTimeout

from shop import traces
from shop.database import ShopPool
from shop.main import create_app
from shop.observe import Metrics
from shop.settings import Settings
from shop.traces import Step, Trace, Traces

SENT_EVERY, PATIENCE = 0.05, 0.5  # the real ones, 2 s each, would make the tests wait
STATUS_CHANGE = ["wait for a connection", "begin", "lock_order", "set_order_status", "set_payment_status"]


class Tempo:
    """Keeps the messages. `answer` is what it says to one, `pause` how long it takes for that."""

    def __init__(self) -> None:
        self.answer, self.pause, self.messages = (200, b"{}"), 0.0, []
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                (status, answer), pause = stand_in.answer, stand_in.pause
                time.sleep(pause)
                if status == 200 and not pause:
                    stand_in.messages.append((self.path, self.headers["Content-Type"], body))
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(answer)))
                    self.end_headers()
                    self.wfile.write(answer)
                except OSError:
                    pass  # the app has stopped waiting

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.address = f"127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def spans(self) -> list[dict]:
        return [
            span
            for _, _, body in list(self.messages)
            for part in json.loads(body)["resourceSpans"]
            for scope in part["scopeSpans"]
            for span in scope["spans"]
        ]

    def trace(self, trace_id: str) -> tuple[dict, list[dict]]:
        """The request's own entry and its steps, once they have arrived."""
        wait_for(lambda: any(span["traceId"] == trace_id for span in self.spans()), f"the trace {trace_id}")
        spans = [span for span in self.spans() if span["traceId"] == trace_id]
        (whole,) = [span for span in spans if not span["parentSpanId"]]
        steps = [span for span in spans if span["parentSpanId"]]
        assert {step["parentSpanId"] for step in steps} <= {whole["spanId"]}
        assert len({span["spanId"] for span in spans}) == len(spans)
        return whole, steps


class Connection:
    """A database connection that answers every statement with one row. `failing`: statement -> its error."""

    def __init__(self, failing: dict[str, Exception]) -> None:
        self.failing = failing
        self.rowcount = 1

    @contextmanager
    def transaction(self):
        yield

    @contextmanager
    def cursor(self, row_factory):  # noqa: ARG002 (as the real one)
        yield self

    def execute(self, text: bytes, values: dict, prepare: bool | None) -> None:  # noqa: ARG002
        name = text.decode().split("/* ")[1].split(" */")[0]
        time.sleep(0.002)
        if name in self.failing:
            raise self.failing[name]

    def fetchall(self) -> list[dict]:
        return [{"id": 1, "status": "pending", "total": 1, "created_at": datetime(2026, 1, 1, tzinfo=UTC)}]


def wait_for(check, what: str) -> None:
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, f"not within 10 s: {what}"
        time.sleep(0.01)


def attributes(span: dict) -> dict:
    return {entry["key"]: next(iter(entry["value"].values())) for entry in span["attributes"]}


def new_id(number: int) -> str:
    return f"{number:032x}"


@pytest.fixture(scope="module")
def shop(run_app, tmp_path_factory):
    """One app for all tests here, with stand-ins: the client, Tempo, and the errors of the database's stand-in. The error of a
    statement can be put in there by its name; "connection": no connection is free."""
    tempo, failing = Tempo(), {}

    @contextmanager
    def connection(self, timeout=None):  # noqa: ARG001
        time.sleep(0.002)
        if "connection" in failing:
            raise failing["connection"]
        yield Connection(failing)

    password = tmp_path_factory.mktemp("secret") / "password"
    password.write_text("unused")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(traces, "EVERY", SENT_EVERY)
        patch.setattr(traces, "PATIENCE", PATIENCE)
        patch.setattr(ShopPool, "connection", connection)
        patch.setattr(ShopPool, "get_stats", lambda self: {"pool_size": 1, "pool_available": 1})  # noqa: ARG005

        def start(address: str):
            return run_app(Settings("127.0.0.1", password, db_port=1, traces_address=address, version="v1"))

        yield start(tempo.address), tempo, failing, start
    tempo.stop()


@pytest.fixture
def client(shop):
    """The app, with a Tempo that works, has nothing yet, and gets nothing more of the test before."""
    client, tempo, failing, _ = shop
    failing.clear()
    tempo.answer, tempo.pause = (200, b"{}"), 0.0
    marker = uuid.uuid4().hex
    change_status(client, marker)
    tempo.trace(marker)
    tempo.messages.clear()
    return client


@pytest.fixture
def tempo(client, shop):  # noqa: ARG001 (in the state that `client` leaves it in)
    return shop[1]


@pytest.fixture
def failing(client, shop) -> dict[str, Exception]:  # noqa: ARG001
    return shop[2]


def change_status(client, trace_id: str):
    return client.put("/orders/4711234/status", json={"status": "paid"}, headers={"X-Request-ID": trace_id})


def counted(client, before: dict[str, float] | None = None) -> dict[str, float]:
    lines = [line for line in client.get("/metrics").text.splitlines() if line.startswith("shop_traces_total")]
    now = {line.split('"')[1]: float(line.split()[-1]) for line in lines}
    return {result: number - (before or {}).get(result, 0) for result, number in now.items()}


# --- What a trace says -----------------------------------------------------------------------


def test_a_request_s_id_finds_its_steps_in_their_order(client, tempo):
    before = time.time_ns()
    answer = change_status(client, new_id(1))
    after = time.time_ns()
    assert (answer.status_code, answer.headers["x-request-id"]) == (200, new_id(1))
    whole, steps = tempo.trace(new_id(1))
    assert [step["name"] for step in steps] == [*STATUS_CHANGE, "commit"]
    assert (whole["name"], whole["kind"]) == ("PUT /orders/{order_id}/status", 2)
    assert attributes(whole) == {
        "http.request.method": "PUT",
        "http.route": "/orders/{order_id}/status",
        "http.response.status_code": "200",
    }
    # One after the other, inside the request, at the right time of day; a statement of the stand-in takes 2 ms
    times = [(int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])) for span in (whole, *steps)]
    (began, ended), *inside = times
    assert before - 50_000_000 <= began <= ended <= after + 50_000_000
    edges = [began, *(edge for step in inside for edge in step), ended]
    assert edges == sorted(edges)
    took = {step["name"]: end - start for step, (start, end) in zip(steps, inside, strict=True)}
    assert all(took[name] >= 1_500_000 for name in STATUS_CHANGE if name != "begin")
    assert not any("status" in span for span in (whole, *steps))  # nothing failed

    path, kind, body = tempo.messages[-1]
    assert (path, kind) == ("/v1/traces", "application/json")
    resource = json.loads(body)["resourceSpans"][0]["resource"]
    assert attributes(resource) == {"service.name": "shop", "service.version": "v1"}


def test_the_step_that_failed_is_marked(client, tempo, failing):
    failing["set_payment_status"] = errors.QueryCanceled("canceled: customer 4711234")
    assert change_status(client, new_id(2)).status_code == 504
    whole, steps = tempo.trace(new_id(2))
    assert [step["name"] for step in steps] == [*STATUS_CHANGE, "rollback"]
    assert {step["name"]: (step["status"], attributes(step)) for step in steps if "status" in step} == {
        "set_payment_status": ({"code": 2}, {"error.type": "57014"})
    }
    assert whole["status"] == {"code": 2}
    assert (attributes(whole)["http.response.status_code"], attributes(whole)["error.type"]) == ("504", "statement_timeout")


def test_a_refusal_has_its_kind_but_is_no_failure(client, tempo):
    answer = client.put("/orders/1/status", json={"status": "delivered"}, headers={"X-Request-ID": new_id(3)})
    assert answer.status_code == 409
    whole, steps = tempo.trace(new_id(3))
    assert attributes(whole)["error.type"] == "conflict" and "status" not in whole
    assert [step["name"] for step in steps] == [*STATUS_CHANGE[:3], "rollback"]


def test_a_wait_in_vain_for_a_connection_is_a_step(client, tempo, failing):
    failing["connection"] = PoolTimeout("no free connection")
    assert change_status(client, new_id(4)).status_code == 503
    _, steps = tempo.trace(new_id(4))
    assert [(step["name"], attributes(step)) for step in steps] == [("wait for a connection", {"error.type": "pool_timeout"})]


def test_the_wait_for_a_report_and_the_drawing_of_a_page_are_steps(client, tempo):
    client.get("/reports/events", headers={"X-Request-ID": new_id(5)})
    client.get("/shop/order", headers={"X-Request-ID": new_id(6)})
    names = [[step["name"] for step in tempo.trace(new_id(number))[1]] for number in (5, 6)]
    assert names == [["wait for the report's turn", "wait for a connection", "event_counts"], ["make the page"]]


def test_requests_at_the_same_time_keep_their_steps_apart(client, tempo):
    ids = [new_id(number) for number in range(100, 120)]
    with ThreadPoolExecutor(8) as people:
        assert {answer.status_code for answer in people.map(lambda trace_id: change_status(client, trace_id), ids)} == {200}
    for trace_id in ids:
        assert [step["name"] for step in tempo.trace(trace_id)[1]] == [*STATUS_CHANGE, "commit"]


# --- From a chart of the durations to the request --------------------------------------------

# What Alloy asks for (its default order: OpenMetrics first)
AS_ALLOY = (
    "application/openmetrics-text;version=1.0.0;q=0.6,"
    "application/openmetrics-text;version=0.0.1;q=0.5,text/plain;version=0.0.4;q=0.4"
)
MARK = re.compile(r"^shop_http_request_duration_seconds_bucket\{(.*?)\} \S+ # \{(.*?)\} (\S+)", re.MULTILINE)


def marks(client) -> dict[str, tuple[str, float]]:
    """trace ID -> route and duration, as they stand next to the durations."""
    answer = client.get("/metrics", headers={"Accept": AS_ALLOY})
    assert answer.headers["content-type"].startswith("application/openmetrics-text") and answer.text.endswith("# EOF\n")
    found = {}
    for labels, mark, seconds in MARK.findall(answer.text):
        name, trace_id = mark.split("=")
        assert name == "trace_id"
        found[trace_id.strip('"')] = (re.search('route="(.*?)"', labels)[1], float(seconds))
    return found


def test_a_duration_names_the_trace_of_its_request(client, tempo, capsys):
    """Also for a request whose own ID is no trace's ID: then it is the one from the log line."""
    change_status(client, new_id(70))
    route, seconds = marks(client)[new_id(70)]
    whole, _ = tempo.trace(new_id(70))
    assert route == "/orders/{order_id}/status"
    assert abs(seconds - (int(whole["endTimeUnixNano"]) - int(whole["startTimeUnixNano"])) / 1e9) < 0.001
    capsys.readouterr()
    client.get("/customers/1", headers={"X-Request-ID": "order-page-9"})
    (line,) = [json.loads(text) for text in capsys.readouterr().out.splitlines() if "order-page-9" in text]
    assert marks(client)[line["trace_id"]][0] == "/customers/{customer_id}"


def test_only_requests_with_a_trace_are_named(client, shop):
    for address in ("/health", "/metrics", "/static/shop.css", "/unknown"):
        client.get(address)
    assert not {"/health", "/metrics", "unmatched"} & {route for route, _ in marks(client).values()}
    without = shop[3]("")  # no address of Tempo
    change_status(without, new_id(71))
    assert marks(without) == {}


def test_a_reader_of_the_old_format_still_gets_it(client):
    change_status(client, new_id(72))
    for accept in ("*/*", "text/plain;version=0.0.4"):
        answer = client.get("/metrics", headers={"Accept": accept})
        assert answer.headers["content-type"].startswith("text/plain; version=0.0.4")
        assert "shop_http_request_duration_seconds_bucket" in answer.text and "trace_id" not in answer.text


# --- What it must not say --------------------------------------------------------------------


def test_no_trace_holds_a_value_or_an_address(client, tempo, failing):
    client.get("/customers", params={"email": "anna.secret@example.com"})
    client.get("/customers/4711234/orders")
    client.get("/products", params={"q": "secretlamp", "color": "teal"})
    client.get("/shop", params={"q": "secretlamp", "category_id": "secret"})
    client.get("/shop/history", params={"customer_id": "4711234"})
    client.post("/shop/order", data={"customer_id": "4711234", "product_id": "secret"})
    client.get("/customers/secret")
    failing["add_event"] = errors.CheckViolation("Failing row contains (4711234, anna.secret@example.com)")
    event = {"customer_id": 4711234, "session_id": str(uuid.uuid4()), "event_type": "search", "payload": {"q": "secretlamp"}}
    assert client.post("/events", json=event).status_code == 409
    change_status(client, new_id(9))
    tempo.trace(new_id(9))  # the last one is there, so all are
    everything = b"".join(body for _, _, body in tempo.messages)
    names = {span["name"] for span in tempo.spans()}
    assert {"GET /customers", "GET /shop/history", "POST /shop/order", "customers_by_email", "add_event"} <= names
    for private in (b"secret", b"4711234", b"example.com", b"teal", b"127.0.0.1"):
        assert private not in everything, private


def test_the_monitoring_s_own_requests_and_unknown_addresses_make_no_trace(client, tempo):
    for address in ("/health", "/metrics", "/static/shop.css", "/unknown/anna.secret"):
        client.get(address)
    change_status(client, new_id(10))
    tempo.trace(new_id(10))
    assert {span["traceId"] for span in tempo.spans()} == {new_id(10)}


@pytest.mark.parametrize("own_id", ["order-page-7", "ABCDEF" + "0" * 26, "0" * 32])
def test_an_id_that_is_no_trace_id_gets_one_and_the_log_names_both(client, tempo, capsys, own_id):
    assert change_status(client, own_id).headers["x-request-id"] == own_id
    wait_for(tempo.spans, "the trace")
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"request"' in line]
    (line,) = [line for line in lines if line["message"] == "request" and line["request_id"] == own_id]
    assert {span["traceId"] for span in tempo.spans()} == {line["trace_id"]} and own_id not in line["trace_id"]


# --- Tempo is away, refuses or hangs ---------------------------------------------------------


@pytest.mark.parametrize(
    ("trouble", "reason"),
    [
        ((429, b"slow down"), "status 429"),
        ((200, b'{"partialSuccess": {"rejectedSpans": "3"}}'), "taken in part only"),
        ((200, b"not json"), "JSONDecodeError"),
    ],
)
def test_traces_that_are_refused_are_dropped_and_the_next_ones_sent(client, tempo, capsys, trouble, reason):
    before = counted(client)
    capsys.readouterr()
    tempo.answer = trouble
    for number in range(20, 23):
        assert change_status(client, new_id(number)).status_code == 200
        wait_for(lambda dropped=number - 19: counted(client, before)["dropped"] == dropped, "counted as dropped")
    tempo.answer = (200, b'{"partialSuccess": {}}')
    change_status(client, new_id(23))
    wait_for(lambda: counted(client, before) == {"sent": 1, "dropped": 3}, "the last one sent")
    said = [json.loads(line) for line in capsys.readouterr().out.splitlines() if '"traces ' in line]
    assert [(line["message"], line.get("reason")) for line in said] == [
        ("traces not sent", reason),  # once, not for every message
        ("traces sent again", None),
    ]


def test_no_request_waits_for_a_tempo_that_hangs(client, tempo):
    before = counted(client)
    tempo.pause = 3.0
    started = time.monotonic()
    for number in range(30, 50):
        assert change_status(client, new_id(number)).status_code == 200
    assert time.monotonic() - started < 2  # 20 requests of about 10 ms; one wait for Tempo would take 3 s
    wait_for(lambda: counted(client, before)["dropped"] >= 1, "given up after PATIENCE")


def test_the_waiting_traces_are_limited(monkeypatch, tempo):
    monkeypatch.setattr(traces, "AT_MOST", 5)
    metrics = Metrics()
    store = Traces(tempo.address, "v1", metrics.traces)  # not started: nobody takes them away
    step = Step("GET /", 1.0, 2.0)
    started = time.monotonic()
    for number in range(8):
        store.add(Trace(new_id(number + 1), step, 0, {}, []))
    assert time.monotonic() - started < 1  # and the request that finds the list full doesn't wait
    assert store.waiting.qsize() == 5
    assert metrics.registry.get_sample_value("shop_traces_total", {"result": "dropped"}) == 3


def test_a_stop_sends_what_still_waits(monkeypatch, tempo):
    monkeypatch.setattr(traces, "EVERY", 60.0)
    store = Traces(tempo.address, "v1", Metrics().traces)
    store.start()
    store.add(Trace(new_id(60), Step("GET /", 1.0, 2.0), 0, {}, []))
    store.stop()
    assert [span["traceId"] for span in tempo.spans()] == [new_id(60)]


def test_the_app_stops_its_sender(tempo, monkeypatch):
    """The app's own end calls stop(): with a pause of a minute between messages, only that can have sent the trace."""
    monkeypatch.setattr(traces, "EVERY", 60.0)
    app = create_app(Settings("127.0.0.1", "unused", db_port=1, traces_address=tempo.address))

    async def live() -> None:
        async with app.router.lifespan_context(app):
            sender = next(m.kwargs["traces"] for m in app.user_middleware if "traces" in m.kwargs)
            sender.add(Trace(new_id(61), Step("GET /", 1.0, 2.0), 0, {}, []))

    asyncio.run(live())
    assert [span["traceId"] for span in tempo.spans()] == [new_id(61)]


def test_without_an_address_nothing_is_collected(shop, capsys):
    client = shop[3]("")
    assert change_status(client, "order-page-8").status_code == 200
    assert counted(client) == {"sent": 0, "dropped": 0}
    said = capsys.readouterr().out
    assert "traces off: no address of Tempo" in said and "trace_id" not in said


def test_the_address_comes_from_the_environment():
    env = {"DB_HOST": "db", "DB_PASSWORD_FILE": "x"}
    assert Settings.from_env(env).traces_address == ""
    assert Settings.from_env({**env, "TRACES_ADDRESS": "10.30.11.9:4318"}).traces_address == "10.30.11.9:4318"
