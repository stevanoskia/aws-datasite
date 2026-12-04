"""Tests that need no database: they also run on the laptop before every push."""

import json
import socket
import time
from contextlib import nullcontext
from html import unescape

import pytest
from psycopg import errors

from shop.database import Database
from shop.settings import Settings
from shop.sql import like_pattern


def free_port() -> int:
    """A port where nothing listens: the database can't be reached there."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        return free.getsockname()[1]


@pytest.fixture(scope="module")
def client(run_app, tmp_path_factory):
    """An app whose database can't be reached."""
    port = free_port()
    password_file = tmp_path_factory.mktemp("secret") / "password"
    password_file.write_text("unused")
    return run_app(Settings(db_host="127.0.0.1", db_port=port, db_password_file=password_file, pool_timeout=0.5))


def test_the_connection_is_encrypted_and_the_server_checked_by_default(tmp_path):
    password_file = tmp_path / "password"
    password_file.write_text("first\n")
    settings = Settings.from_env({"DB_HOST": "db", "DB_PASSWORD_FILE": str(password_file)})
    assert settings.connection_kwargs()["sslmode"] == "verify-full"


def test_a_changed_password_is_used_for_new_connections(tmp_path):
    password_file = tmp_path / "password"
    password_file.write_text("first\n")
    settings = Settings.from_env({"DB_HOST": "db", "DB_PASSWORD_FILE": str(password_file)})
    assert settings.connection_kwargs()["password"] == "first"
    password_file.write_text("second\n")
    assert settings.connection_kwargs()["password"] == "second"


def test_the_password_is_not_in_the_settings_text(tmp_path):
    password_file = tmp_path / "password"
    password_file.write_text("do-not-show")
    assert "do-not-show" not in repr(Settings(db_host="db", db_password_file=password_file))


def test_prepared_statements_can_be_switched_off():
    env = {"DB_HOST": "db", "DB_PASSWORD_FILE": "x"}
    assert Settings.from_env({**env, "PREPARE_THRESHOLD": "off"}).prepare_threshold is None
    assert Settings.from_env({**env, "PREPARE_THRESHOLD": "0"}).prepare_threshold == 0


def test_search_text_is_taken_literally():
    assert like_pattern("50%_a\\b") == "%50\\%\\_a\\\\b%"


def test_without_a_database_the_app_says_so(client):
    health = client.get("/health")
    assert health.status_code == 503
    assert (health.json()["status"], health.json()["error"]) == ("database not available", "database_unreachable")
    answer = client.get("/orders/1", headers={"X-Request-ID": "no-database-1"})
    assert answer.status_code == 503
    # the cause, not "no free connection": the request waited for the pool, which can't connect
    expected = {"detail": "the database can't be reached", "error": "database_unreachable", "request_id": "no-database-1"}
    assert answer.json() == expected
    assert answer.headers["retry-after"] == "5"
    metrics = client.get("/metrics").text
    assert 'shop_errors_total{kind="database_unreachable",route="/orders/{order_id}"}' in metrics


def test_the_log_names_the_cause_but_not_the_database_address(run_app, tmp_path, capfd):
    port = free_port()
    password_file = tmp_path / "password"
    password_file.write_text("unused")
    client = run_app(Settings(db_host="127.0.0.1", db_port=port, db_password_file=password_file, pool_timeout=0.5))
    deadline = time.monotonic() + 20
    while 'shop_db_connect_failures_total{kind="database_unreachable"}' not in client.get("/metrics").text:
        assert time.monotonic() < deadline, "no failed connection was counted"
        time.sleep(0.1)
    assert client.get("/orders/1", headers={"X-Request-ID": "log-unreachable"}).status_code == 503
    output = capfd.readouterr().out
    lines = [json.loads(line) for line in output.splitlines() if line.startswith("{")]
    assert any(line["message"] == "database connection failed" and line["error"] == "database_unreachable" for line in lines)
    (request,) = [line for line in lines if line.get("request_id") == "log-unreachable" and line["message"] == "request"]
    assert request["error"] == "database_unreachable"
    # the pool's own line has the server's address and the message
    assert f"port {port}" not in output and "error connecting" not in output


def connect_failed(client, kind: str = "database_unreachable") -> None:
    """Waits until the pool's first attempt to open a connection has failed."""
    deadline = time.monotonic() + 20
    while f'shop_db_connect_failures_total{{kind="{kind}"}}' not in client.get("/metrics").text:
        assert time.monotonic() < deadline, "no failed connection was counted"
        time.sleep(0.1)


def test_once_the_database_is_known_to_be_away_requests_are_answered_at_once(run_app, tmp_path):
    password_file = tmp_path / "password"
    password_file.write_text("unused")
    client = run_app(Settings(db_host="127.0.0.1", db_port=free_port(), db_password_file=password_file, pool_timeout=5))
    connect_failed(client)
    assert "shop_database_up 0.0" in client.get("/metrics").text
    for address in ("/orders/1", "/health"):
        started = time.monotonic()
        answer = client.get(address)
        assert (answer.status_code, answer.json()["error"]) == (503, "database_unreachable")
        assert time.monotonic() - started < 1, f"{address} waited for the pool (5 s) although the database is away"


def test_without_a_database_pages_say_so_in_html(client):
    connect_failed(client)
    page = client.get("/shop", headers={"X-Request-ID": "page-no-database"})
    assert (page.status_code, page.headers["retry-after"]) == (503, "5")
    assert page.headers["content-type"].startswith("text/html")
    text = unescape(page.text)
    assert "The database can't be reached." in text and "database_unreachable" in text and "page-no-database" in text
    assert '<meta http-equiv="refresh" content="5">' in text  # a page that was only read tries again by itself
    form = {"customer_id": "1", "product_id": "1", "quantity": "1", "payment_method": "card"}
    sent = client.post("/shop/order", data=form)
    assert sent.status_code == 503 and sent.headers["content-type"].startswith("text/html")
    assert "order history" in sent.text and "http-equiv" not in sent.text  # a sent order is never sent again by itself
    assert 'shop_errors_total{kind="database_unreachable",route="/shop"}' in client.get("/metrics").text


class Failing:
    """A stand-in database whose every statement fails with the given error."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def all(self, *_, **__):
        raise self.error

    one = run = all


@pytest.mark.parametrize(
    "error, status, kind, retry",
    [
        (errors.QueryCanceled(), 504, "statement_timeout", None),
        (errors.AdminShutdown(), 503, "connection_lost", "1"),
        (errors.DeadlockDetected(), 503, "transaction_conflict", "1"),
        (errors.UndefinedColumn(), 500, "query_failed", None),
        (ValueError("a mistake in the app"), 500, "internal_error", None),
    ],
)
def test_a_failed_request_names_its_cause_and_request(client, monkeypatch, error, status, kind, retry):
    monkeypatch.setattr(Database, "session", lambda self, timeout=None: nullcontext(Failing(error)))
    answer = client.get("/orders/1", headers={"X-Request-ID": f"failed-{status}"})
    assert answer.status_code == status
    assert (answer.json()["error"], answer.json()["request_id"]) == (kind, f"failed-{status}")
    assert answer.headers.get("retry-after") == retry
    assert f'shop_errors_total{{kind="{kind}",route="/orders/{{order_id}}"}}' in client.get("/metrics").text


def test_the_apps_own_refusals_carry_a_kind_and_the_request(client):
    wrong = client.get("/orders/0", headers={"X-Request-ID": "refused-1"})
    assert (wrong.status_code, wrong.json()["error"], wrong.json()["request_id"]) == (422, "invalid_request", "refused-1")
    unknown = client.get("/no/such/address", headers={"X-Request-ID": "refused-2"})
    assert (unknown.status_code, unknown.json()["error"], unknown.json()["request_id"]) == (404, "not_found", "refused-2")


ORDER = {"customer_id": 1, "payment_method": "card", "lines": [{"product_id": 1, "quantity": 1}]}


@pytest.mark.parametrize(
    "change",
    [
        {"lines": []},
        {"lines": [{"product_id": 1, "quantity": 0}]},
        {"lines": [{"product_id": 1, "quantity": -5}]},
        {"lines": [{"product_id": 1, "quantity": 1}, {"product_id": 1, "quantity": 1}]},
        {"lines": [{"product_id": 1, "quantity": 1, "unit_price": 0.01}]},
        {"customer_id": 2**63},
        {"payment_method": "cash"},
        {"total": 1},
    ],
)
def test_a_wrong_order_is_refused(client, change):
    assert client.post("/orders", json={**ORDER, **change}).status_code == 422


@pytest.mark.parametrize(
    "address",
    [
        "/orders/0",
        "/orders/99999999999999999999",
        "/orders?status=lost",
        "/customers/1/orders?page=0",
        "/customers/1/orders?page_size=101",
        "/customers?email=a%00b",
        "/products?q=a%00b",
        "/reports/top-products?start=2026-02-01&end=2026-01-01",
        "/reports/top-products?start=2024-01-01&end=2026-01-01",
        "/reports/events?end=0001-01-01",
    ],
)
def test_a_wrong_address_is_refused(client, address):
    assert client.get(address).status_code == 422


def test_unknown_addresses_are_one_time_series(client):
    client.get("/no/such/page/1")
    client.get("/no/such/page/2")
    metrics = client.get("/metrics").text
    assert 'route="unmatched"' in metrics
    assert "/no/such/page" not in metrics
