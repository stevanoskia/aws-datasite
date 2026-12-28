"""Connections and statements, with their time measured."""

import math
import time
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from prometheus_client.core import GaugeMetricFamily
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolTimeout
from psycopg_pool.base import AttemptWithBackoff  # inner workings of psycopg-pool, which is pinned (requirements.txt)

from .errors import ConnectRecord, DatabaseDown, Kind, connection_class, hide_pool_messages
from .observe import Metrics, add_step, current_request
from .settings import Settings
from .sql import PING, Query


class Session:
    """One connection, borrowed from the pool for one request."""

    def __init__(self, connection: psycopg.Connection, metrics: Metrics) -> None:
        self.connection = connection
        self.metrics = metrics

    def all(self, query: Query, **values) -> list[dict]:
        return self._execute(query, values, rows=True)[0]

    def one(self, query: Query, **values) -> dict | None:
        rows = self.all(query, **values)
        return rows[0] if rows else None

    def run(self, query: Query, **values) -> int:
        """Returns the number of changed rows."""
        return self._execute(query, values, rows=False)[1]

    @contextmanager
    def transaction(self) -> Iterator[None]:
        started, name = time.perf_counter(), "begin"
        try:
            with self.connection.transaction():
                add_step(name, started)
                name = "rollback"
                try:
                    yield
                    name = "commit"
                finally:
                    started = time.perf_counter()
        finally:
            add_step(name, started)

    def _execute(self, query: Query, values: dict, rows: bool) -> tuple[list[dict], int]:
        started, failed = time.perf_counter(), ""
        try:
            with self.connection.cursor(row_factory=dict_row) as cursor:
                cursor.execute(query.text, values, prepare=query.prepare)
                return (cursor.fetchall() if rows else []), cursor.rowcount
        except psycopg.Error as error:
            self.metrics.query_errors.labels(query.name, error.sqlstate or "none").inc()
            failed = error.sqlstate or type(error).__name__
            raise
        finally:
            seconds = time.perf_counter() - started
            self.metrics.query_seconds.labels(query.name).observe(seconds)
            stats = current_request.get()
            if stats:
                stats.db_queries += 1
                stats.db_seconds += seconds
            add_step(query.name, started, failed)


RETRY_PAUSE_MAX = 5.0  # seconds between two attempts to open a connection, at most


class CappedAttempt(AttemptWithBackoff):
    """The pool waits 1, 2, 4, 8 ... seconds between failed attempts to open a connection. Capped, so that a database
    that is back is found within RETRY_PAUSE_MAX seconds, however long it was away (uncapped: up to as long again)."""

    def update_delay(self, now: float) -> None:
        super().update_delay(now)
        self.delay = min(self.delay, RETRY_PAUSE_MAX)


class ShopPool(ConnectionPool):
    def _add_connection(self, attempt: AttemptWithBackoff | None, growing: bool = False) -> None:
        # Every attempt to open a connection runs here; given None, the pool starts a new series of attempts
        super()._add_connection(attempt or CappedAttempt(timeout=self.reconnect_timeout), growing=growing)


def check(connection: psycopg.Connection) -> None:
    """Run before a connection is lent: one that was closed while it waited in the pool (a restart of the database,
    an idle timeout) is replaced instead of failing the request. Never prepared: it would be listed among the
    prepared statements."""
    connection.execute("", prepare=False)


class Database:
    def __init__(self, settings: Settings, metrics: Metrics) -> None:
        self.metrics = metrics
        self.record = ConnectRecord(metrics.connect_failures)
        hide_pool_messages()
        self.pool = ShopPool(
            kwargs=settings.connection_kwargs,
            connection_class=connection_class(self.record),
            min_size=settings.pool_min,
            max_size=settings.pool_max,
            timeout=settings.pool_timeout,
            check=check,
            # Never give up (the library's default stops after 5 minutes): requests don't ask the pool while the
            # database is away (session), so only these attempts can find it again.
            reconnect_timeout=math.inf,
            open=False,
            name="shop",
        )
        metrics.registry.register(PoolCollector(self.pool, self.record))

    def open(self) -> None:
        self.pool.open(wait=False)  # the app starts without the database and reports it in /health

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def session(self, timeout: float | None = None) -> Iterator[Session]:
        down = self.record.down()
        if down and not self.pool.get_stats().get("pool_available"):
            # Waiting would end after the pool's timeout with the same answer; the pool keeps trying in the background
            raise DatabaseDown(down)
        started = time.perf_counter()
        try:
            with self.pool.connection(timeout=timeout) as connection:
                waited = time.perf_counter() - started
                self.metrics.pool_wait_seconds.observe(waited)
                stats = current_request.get()
                if stats:
                    stats.pool_wait_seconds += waited
                add_step("wait for a connection", started)
                yield Session(connection, self.metrics)
        except PoolTimeout:  # waited in vain; nothing inside the request asks for a second connection
            add_step("wait for a connection", started, "pool_timeout")
            raise

    def kind_of(self, error: Exception) -> Kind:
        """Why a statement or a wait for a connection failed (errors.py)."""
        return self.record.kind_of(error)

    def problem(self) -> Kind | None:
        """None if a statement runs, else why not."""
        try:
            with self.session(timeout=2) as session:
                session.one(PING)
        except psycopg.Error as error:
            return self.kind_of(error)
        return None


class PoolCollector:
    def __init__(self, pool: ConnectionPool, record: ConnectRecord) -> None:
        self.pool = pool
        self.record = record

    def collect(self):
        yield GaugeMetricFamily(
            "shop_database_up",
            "1 if the app's last attempt to open a database connection worked",
            value=1 if self.record.last_attempt == ConnectRecord.OPENED else 0,
        )
        stats = self.pool.get_stats()
        gauge = GaugeMetricFamily("shop_db_pool_connections", "Connections of the pool", labels=["state"])
        size, available = stats.get("pool_size", 0), stats.get("pool_available", 0)
        gauge.add_metric(["in_use"], size - available)
        gauge.add_metric(["free"], available)
        yield gauge
        yield GaugeMetricFamily(
            "shop_db_pool_requests_waiting", "Requests waiting for a connection", value=stats.get("requests_waiting", 0)
        )
