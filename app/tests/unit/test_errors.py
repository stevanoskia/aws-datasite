"""The error catalogue: which failure gets which name and answer. No database needed."""

import logging

import psycopg
import pytest
from prometheus_client import CollectorRegistry, Counter
from psycopg import errors
from psycopg_pool import PoolTimeout

from shop.errors import KINDS, ConnectRecord, DatabaseDown, PoolLogFilter, ReportBusy, classify, classify_connect


@pytest.mark.parametrize(
    "error, kind",
    [
        (errors.QueryCanceled(), "statement_timeout"),
        (errors.AdminShutdown(), "connection_lost"),  # RDS's start sequence, pg_terminate_backend
        (errors.CrashShutdown(), "connection_lost"),
        (psycopg.OperationalError("server closed the connection unexpectedly"), "connection_lost"),
        (errors.CannotConnectNow(), "database_starting"),
        (errors.DeadlockDetected(), "transaction_conflict"),
        (errors.SerializationFailure(), "transaction_conflict"),
        (errors.ForeignKeyViolation(), "unknown_reference"),
        (errors.UniqueViolation(), "conflict"),
        (errors.CheckViolation(), "conflict"),
        (errors.NumericValueOutOfRange(), "invalid_value"),
        (errors.UndefinedColumn(), "query_failed"),  # the app's statement doesn't fit the schema
        (errors.DiskFull(), "database_resources"),
        (errors.OutOfMemory(), "database_resources"),
        (errors.InFailedSqlTransaction(), "database_error"),
        (ReportBusy(), "report_busy"),
        (ValueError("not from the database"), "internal_error"),
    ],
)
def test_a_failed_statement_is_named_by_its_cause(error, kind):
    assert classify(error).name == kind


ADDRESS = 'connection failed: connection to server at "10.0.0.9", port 5432 failed: '


@pytest.mark.parametrize(
    "message, kind",
    [
        ("connection timeout expired", "database_unreachable"),
        (ADDRESS + "Connection refused", "database_unreachable"),
        (ADDRESS + "server closed the connection unexpectedly", "database_unreachable"),
        (ADDRESS + "FATAL:  the database system is starting up", "database_starting"),
        (ADDRESS + "FATAL:  the database system is shutting down", "database_starting"),
        (ADDRESS + "FATAL:  the database system is in recovery mode", "database_starting"),
        (ADDRESS + 'FATAL:  password authentication failed for user "shop_app"', "login_failed"),
        (ADDRESS + 'FATAL:  role "shop_app" does not exist', "login_failed"),
        (ADDRESS + 'FATAL:  no pg_hba.conf entry for host "10.0.0.1"', "login_failed"),
        (ADDRESS + 'FATAL:  too many connections for role "shop_app"', "connection_limit_role"),
        (ADDRESS + "FATAL:  sorry, too many clients already", "connection_limit_server"),
        (ADDRESS + "FATAL:  remaining connection slots are reserved for roles with privileges", "connection_limit_server"),
    ],
)  # fmt: skip
def test_a_connection_that_could_not_be_opened_is_named_by_its_cause(message, kind):
    assert classify_connect(psycopg.OperationalError(message)).name == kind


def test_a_connection_error_without_a_known_message_is_named_by_its_sqlstate():
    assert classify_connect(errors.CannotConnectNow()).name == "database_starting"
    assert classify_connect(errors.InvalidPassword()).name == "login_failed"
    assert classify_connect(errors.TooManyConnections()).name == "connection_limit_server"
    assert classify_connect(OSError("network is unreachable")).name == "database_unreachable"


def test_every_kind_has_a_fitting_answer():
    for kind in KINDS.values():
        assert kind.detail and 400 <= kind.status < 600
        assert (kind.retry_after is not None) == (kind.status == 503), kind.name


REGISTRY = CollectorRegistry()
FAILURES = Counter("failures", "test", ["kind"], registry=REGISTRY)


@pytest.fixture
def record():
    FAILURES.clear()
    return ConnectRecord(FAILURES)


def test_a_wait_for_a_connection_is_named_by_the_last_attempt_to_open_one(record):
    timeout = PoolTimeout()
    assert record.kind_of(timeout).name == "database_unreachable"  # no attempt has ended yet
    record.failed(psycopg.OperationalError("FATAL:  the database system is starting up"))
    assert record.kind_of(timeout).name == "database_starting"
    record.succeeded()
    assert record.kind_of(timeout).name == "pool_exhausted"  # connecting works: every connection was busy
    record.failed(psycopg.OperationalError('FATAL:  too many connections for role "shop_app"'))
    assert record.kind_of(timeout).name == "connection_limit_role"
    assert record.kind_of(errors.QueryCanceled()).name == "statement_timeout"


@pytest.mark.parametrize(
    "message, down",
    [
        ("connection timeout expired", "database_unreachable"),
        ("FATAL:  the database system is starting up", "database_starting"),
        ('FATAL:  password authentication failed for user "shop_app"', "login_failed"),
        ('FATAL:  too many connections for role "shop_app"', None),  # its open connections still work
        ("FATAL:  sorry, too many clients already", None),
    ],
)
def test_the_database_counts_as_away_only_after_a_failure_that_keeps_every_new_connection_out(record, message, down):
    assert record.down() is None  # no attempt has ended yet
    record.failed(psycopg.OperationalError(message))
    assert (record.down().name if record.down() else None) == down
    record.succeeded()
    assert record.down() is None


def test_an_answer_given_at_once_keeps_its_reason(record):
    record.failed(psycopg.OperationalError("FATAL:  the database system is starting up"))
    refused = DatabaseDown(record.down())
    record.succeeded()  # the pool's next attempt worked meanwhile: it was not a busy pool
    assert record.kind_of(refused).name == "database_starting"


def test_a_failed_attempt_is_counted_and_logged_without_its_message(record, caplog):
    with caplog.at_level(logging.WARNING, logger="shop"):
        record.failed(psycopg.OperationalError(ADDRESS + "Connection refused"))
    assert REGISTRY.get_sample_value("failures_total", {"kind": "database_unreachable"}) == 1
    (line,) = caplog.records
    assert line.getMessage() == "database connection failed"
    assert line.fields["error"] == "database_unreachable"
    assert "10.0.0.9" not in str(line.__dict__)


def test_the_pools_own_lines_lose_the_message_of_an_error():
    def line(message: str, *args) -> logging.LogRecord:
        return logging.LogRecord("psycopg.pool", logging.WARNING, "", 0, message, args, None)

    hide = PoolLogFilter()
    assert not hide.filter(line("error connecting in %r: %s", "shop", OSError(ADDRESS)))
    other = line("task run %s failed: %s", "task", OSError(ADDRESS))
    assert hide.filter(other) and "10.0.0.9" not in other.getMessage()
