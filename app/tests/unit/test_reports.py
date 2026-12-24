"""Kept report answers: how long they live, and that a report is calculated only once at a time. No database needed."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta

import pytest

from shop import reports
from shop.database import Database
from shop.errors import ReportBusy
from shop.observe import Metrics
from shop.reports import KeptReports
from shop.settings import Settings
from shop.sql import EVENT_COUNTS, TOP_PRODUCTS

WEEK = {"start": "2026-10-25", "end": "2026-11-01", "limit": 10}
MONTH = {**WEEK, "start": "2026-10-02"}


class Calculation:
    """Stands in for a statement: counts its runs and, once `hold` was called, runs until `finish`."""

    def __init__(self, rows=None) -> None:
        self.rows = rows or [{"product_id": 1}]
        self.runs = 0
        self.started = threading.Event()
        self.may_end = threading.Event()
        self.may_end.set()

    def hold(self):
        self.may_end.clear()
        return self

    def finish(self) -> None:
        self.may_end.set()

    def __call__(self):
        self.runs += 1
        self.started.set()
        assert self.may_end.wait(20)
        return self.rows


@pytest.fixture
def now(monkeypatch):
    """A clock that only the test moves."""
    now = [1000.0]
    monkeypatch.setattr(reports, "clock", lambda: now[0])
    return now


def kept(keep: float = 300, **changes) -> KeptReports:
    return KeptReports([TOP_PRODUCTS, EVENT_COUNTS], Metrics(), keep=keep, **changes)


def test_an_answer_is_kept_for_its_time_and_not_longer(now):
    store, week = kept(), Calculation()
    assert store.get(TOP_PRODUCTS, WEEK, week) == (week.rows, 0)
    now[0] += 299
    assert store.get(TOP_PRODUCTS, WEEK, week) == (week.rows, 299)
    assert week.runs == 1
    now[0] += 1
    assert store.get(TOP_PRODUCTS, WEEK, week) == (week.rows, 0)
    assert week.runs == 2


def test_the_age_counts_from_before_the_calculation(now):
    """The database answers with the data of the statement's start: a slow report is already old when it is done."""
    store = kept()

    def slow():
        now[0] += 20
        return []

    assert store.get(TOP_PRODUCTS, WEEK, slow) == ([], 20)


def test_every_value_and_the_report_belong_to_the_question(now):
    store = kept()
    questions = [(TOP_PRODUCTS, WEEK), (TOP_PRODUCTS, MONTH), (TOP_PRODUCTS, {**WEEK, "end": "2026-10-31"})]
    questions += [(TOP_PRODUCTS, {**WEEK, "limit": 5}), (EVENT_COUNTS, WEEK)]
    for number, (report, values) in enumerate(questions):
        assert store.get(report, values, Calculation([number]))[0] == [number]
    for number, (report, values) in enumerate(questions):
        assert store.get(report, values, Calculation(["calculated again"]))[0] == [number]


def test_the_same_question_at_the_same_time_is_calculated_once():
    store, week = kept(), Calculation().hold()
    with ThreadPoolExecutor(8) as threads:
        answers = [threads.submit(store.get, TOP_PRODUCTS, WEEK, week) for _ in range(8)]
        assert week.started.wait(5)
        time.sleep(0.2)  # the others are waiting now
        week.finish()
        assert [answer.result(5)[0] for answer in answers] == [week.rows] * 8
    assert week.runs == 1


def test_a_report_is_calculated_once_at_a_time_and_does_not_block_the_other_report():
    store, week, month, events = kept(), Calculation().hold(), Calculation(["month"]), Calculation(["events"])
    with ThreadPoolExecutor(3) as threads:
        first = threads.submit(store.get, TOP_PRODUCTS, WEEK, week)
        assert week.started.wait(5)
        second = threads.submit(store.get, TOP_PRODUCTS, MONTH, month)
        assert threads.submit(store.get, EVENT_COUNTS, WEEK, events).result(5)[0] == ["events"]
        assert not month.started.wait(0.3), "two calculations of one report at the same time"
        week.finish()
        assert (first.result(5)[0], second.result(5)[0]) == (week.rows, ["month"])


def test_who_waits_too_long_is_refused_and_a_kept_answer_never_waits():
    store, week, month = kept(patience=0.2), Calculation().hold(), Calculation()
    store.get(TOP_PRODUCTS, {**WEEK, "limit": 1}, Calculation(["kept"]))
    with ThreadPoolExecutor(1) as threads:
        first = threads.submit(store.get, TOP_PRODUCTS, WEEK, week)
        assert week.started.wait(5)
        asked = time.monotonic()
        with pytest.raises(ReportBusy):
            store.get(TOP_PRODUCTS, MONTH, month)
        assert 0.15 <= time.monotonic() - asked < 2  # 0.2, but clocks are not that exact
        assert month.runs == 0
        assert store.get(TOP_PRODUCTS, {**WEEK, "limit": 1}, month)[0] == ["kept"]
        week.finish()
        first.result(5)
    assert store.get(TOP_PRODUCTS, MONTH, month)[0] == month.rows  # its turn came back


def test_a_failure_is_not_kept_and_the_next_one_may_try():
    store, week = kept(patience=0.2), Calculation()

    def fails():
        raise TimeoutError("cancelled after 30 s")

    with pytest.raises(TimeoutError):
        store.get(TOP_PRODUCTS, WEEK, fails)
    assert store.get(TOP_PRODUCTS, WEEK, week)[0] == week.rows


def test_only_so_many_answers_are_kept_and_the_oldest_goes_first(now):
    store = kept(at_most=2)
    for limit in (1, 2, 3):
        now[0] += 1
        store.get(TOP_PRODUCTS, {**WEEK, "limit": limit}, Calculation([limit]))
    again = Calculation(["again"])
    assert [store.get(TOP_PRODUCTS, {**WEEK, "limit": limit}, again)[0] for limit in (3, 2)] == [[3], [2]]
    assert store.get(TOP_PRODUCTS, {**WEEK, "limit": 1}, again)[0] == ["again"]


def test_an_answer_calculated_again_is_a_new_one(now):
    store = kept(at_most=2)
    for limit in (1, 2):
        store.get(TOP_PRODUCTS, {**WEEK, "limit": limit}, Calculation([limit]))
    now[0] += 300
    for limit in (1, 3):  # 1 is new again, so 2 is the oldest when 3 comes
        store.get(TOP_PRODUCTS, {**WEEK, "limit": limit}, Calculation([limit, "new"]))
    assert store.get(TOP_PRODUCTS, {**WEEK, "limit": 1}, Calculation(["again"]))[0] == [1, "new"]


def test_a_finished_answer_is_taken_without_a_calculation(now):
    store, week = kept(), Calculation()
    assert store.get(TOP_PRODUCTS, WEEK, week, lambda: (["finished"], 7200.0)) == (["finished"], 7200)
    now[0] += 299  # kept for its 5 minutes from now on, although its data is older
    assert store.get(TOP_PRODUCTS, WEEK, week, lambda: pytest.fail("looked up again")) == (["finished"], 7499)
    now[0] += 1
    assert store.get(TOP_PRODUCTS, WEEK, week, lambda: (["newer"], 60.0)) == (["newer"], 60)
    assert week.runs == 0


def test_without_a_finished_answer_the_report_is_calculated(now):
    store, week = kept(), Calculation()
    assert store.get(TOP_PRODUCTS, WEEK, week, lambda: None) == (week.rows, 0)
    assert week.runs == 1


def test_a_finished_answer_never_waits_behind_a_calculation():
    store, week = kept(patience=0.2), Calculation().hold()
    with ThreadPoolExecutor(1) as threads:
        first = threads.submit(store.get, TOP_PRODUCTS, WEEK, week)
        assert week.started.wait(5)
        assert store.get(TOP_PRODUCTS, MONTH, Calculation(), lambda: (["finished"], 0.0))[0] == ["finished"]
        week.finish()
        first.result(5)


def test_nothing_is_kept_with_a_time_of_0():
    store, week = kept(keep=0), Calculation()
    for _ in range(3):
        store.get(TOP_PRODUCTS, WEEK, week)
    assert week.runs == 3


def test_the_time_is_a_setting():
    env = {"DB_HOST": "db", "DB_PASSWORD_FILE": "x"}
    assert Settings.from_env(env).report_keep_seconds == 300
    assert Settings.from_env({**env, "REPORT_KEEP_SECONDS": "0"}).report_keep_seconds == 0


# --- Through the API -----------------------------------------------------------------------


class StandIn:
    """A database that answers every statement with its values, and notes which ones ran."""

    def __init__(self) -> None:
        self.ran = []
        self.lists = {}  # the finished lists: (first day, end) -> age
        self.may_end = threading.Event()
        self.may_end.set()

    def all(self, query, **values):
        if query.name == "top_products_list":
            age = self.lists.get((str(values["start_day"]), str(values["end_day"])))
            return [] if age is None else [{"product_id": n, "age": age} for n in range(values["limit"])]
        self.ran.append(query.name)
        assert self.may_end.wait(20)
        return [{name: str(value) for name, value in values.items()}]


@pytest.fixture
def api(run_app, tmp_path, monkeypatch):
    password_file = tmp_path / "password"
    password_file.write_text("unused")
    monkeypatch.setattr(reports, "PATIENCE", 0.3)
    database = StandIn()
    monkeypatch.setattr(Database, "session", lambda self, timeout=None: nullcontext(database))
    return run_app(Settings(db_host="127.0.0.1", db_port=1, db_password_file=password_file)), database


PERIOD = "start=2026-10-25&end=2026-11-01"


@pytest.mark.parametrize("report, runs", [("top-products", 1), ("events", 1), ("daily-sales", 2)])
def test_the_two_heavy_reports_are_kept_and_daily_sales_are_not(api, report, runs):
    client, database = api
    first, second = (client.get(f"/reports/{report}?{PERIOD}") for _ in range(2))
    assert (first.status_code, second.status_code) == (200, 200)
    assert first.json() == second.json()
    assert len(database.ran) == runs
    assert ("age" in second.headers) == (runs == 1)
    metrics = client.get("/metrics").text
    counted = f'shop_report_answers_total{{report="{database.ran[0]}",source="kept"}} 1.0' in metrics
    assert counted == (runs == 1)


def test_a_finished_list_answers_its_period_and_only_that(api):
    client, database = api
    database.lists[("2026-10-25", "2026-11-01")] = 9000.7
    answer = client.get(f"/reports/top-products?{PERIOD}&limit=3")
    assert answer.json() == [{"product_id": 0}, {"product_id": 1}, {"product_id": 2}]
    assert answer.headers["age"] == "9000" and database.ran == []
    metrics = client.get("/metrics").text
    assert 'shop_report_answers_total{report="top_products",source="stored"} 1.0' in metrics
    assert 'shop_report_answers_total{report="top_products",source="calculated"} 0.0' in metrics
    client.get("/reports/top-products?start=2026-10-25&end=2026-10-31&limit=3")
    assert database.ran == ["top_products"]


def test_without_a_period_the_finished_days_are_meant(api):
    """The day that is still running is left out: the upkeep makes lists of finished days only."""
    client, database = api
    today = datetime.now(UTC).date()
    database.lists[(str(today - timedelta(days=30)), str(today))] = 0.0
    client.get("/reports/top-products")
    assert database.ran == [] or datetime.now(UTC).date() != today  # midnight passed meanwhile


def test_other_values_are_another_question_for_the_api(api):
    client, _ = api
    addresses = [f"/reports/top-products?{PERIOD}", f"/reports/top-products?{PERIOD}&limit=5"]
    addresses += ["/reports/top-products?start=2026-10-24&end=2026-11-01", f"/reports/events?{PERIOD}"]
    addresses += ["/reports/events?start=2026-10-25&end=2026-10-31"]
    answers = [client.get(address).text for address in addresses]
    assert len(set(answers)) == len(addresses)


def test_a_busy_report_is_refused_by_name_and_other_requests_go_on(api):
    client, database = api
    database.may_end.clear()
    with ThreadPoolExecutor(1) as threads:
        first = threads.submit(client.get, f"/reports/top-products?{PERIOD}")
        deadline = time.monotonic() + 5
        while not database.ran:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        busy = client.get(f"/reports/top-products?{PERIOD}&limit=5", headers={"X-Request-ID": "busy-1"})
        database.may_end.set()
        assert first.result(5).status_code == 200
    assert (busy.status_code, busy.json()["error"], busy.json()["request_id"]) == (503, "report_busy", "busy-1")
    assert busy.headers["retry-after"] == "5"
    assert database.ran == ["top_products"]
    metrics = client.get("/metrics").text
    assert 'shop_report_answers_total{report="top_products",source="busy"} 1.0' in metrics
    assert 'shop_errors_total{kind="report_busy",route="/reports/top-products"} 1.0' in metrics
