"""What went wrong, by name: one catalogue for the answers, the log and the metrics.

The message of a database error is never shown or logged: it can hold values, or the server's address. Only its class,
its SQLSTATE and, for a connection that could not be opened, the kind of failure read from the message are used."""

import logging
import threading
from dataclasses import dataclass

import psycopg
from psycopg_pool import PoolTimeout

log = logging.getLogger("shop")


@dataclass(frozen=True)
class Kind:
    name: str
    status: int
    detail: str
    retry_after: int | None = None  # seconds, for answers worth trying again


KINDS = {
    kind.name: kind
    for kind in (
        # The database can't be used: worth trying again
        Kind("database_unreachable", 503, "the database can't be reached", 5),
        Kind("database_starting", 503, "the database is starting or stopping", 5),
        Kind("login_failed", 503, "the app can't log in to the database", 5),
        Kind("connection_lost", 503, "the connection to the database was lost", 1),
        Kind("connection_limit_role", 503, "the app has opened all the connections it may", 1),
        Kind("connection_limit_server", 503, "the database has no free connection", 1),
        Kind("pool_exhausted", 503, "no free database connection", 1),
        Kind("transaction_conflict", 503, "the change collided with another one", 1),
        Kind("database_resources", 503, "the database is out of resources", 5),
        Kind("statement_timeout", 504, "the database took too long"),
        # The request doesn't fit the data
        Kind("unknown_reference", 404, "unknown customer or product"),
        Kind("conflict", 409, "the change conflicts with existing data"),
        Kind("invalid_value", 422, "the database refused a value"),
        # Other requests are calculating the same report (reports.py)
        Kind("report_busy", 503, "this report is being calculated for other requests", 5),
        # The app's statement doesn't fit the database
        Kind("query_failed", 500, "the database refused the statement"),
        Kind("database_error", 500, "the database answered with an error"),
        Kind("internal_error", 500, "internal error"),
    )
}

# Names for answers that the app's own checks give
STATUS_KINDS = {
    400: "bad_request",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    422: "invalid_request",
    500: "internal_error",
}


def kind_for_status(status: int) -> str:
    return STATUS_KINDS.get(status, f"http_{status}")


# Failures that keep every new connection out: while the last attempt ended in one of them, a request that finds no
# free connection is answered at once (database.py). The others (a connection limit) still let open connections work.
DOWN = frozenset({"database_unreachable", "database_starting", "login_failed"})


class DatabaseDown(PoolTimeout):
    """No free connection, and the pool's last attempt to open one failed: the request is answered at once instead of
    after the full wait. It keeps the kind it was refused with."""

    def __init__(self, kind: Kind) -> None:
        super().__init__(kind.detail)
        self.kind = kind


class ReportBusy(Exception):
    """Other requests kept a report busy for longer than this one waits (reports.py)."""


# SQLSTATE -> kind, the most specific first: a full code, then its class (the first two characters)
SQLSTATES = {
    "57014": "statement_timeout",
    "57P01": "connection_lost",  # terminated by an administrator or a shutdown
    "57P02": "connection_lost",  # crash of another server process
    "57P03": "database_starting",  # cannot connect now
    "40P01": "transaction_conflict",  # deadlock
    "40001": "transaction_conflict",  # serialization failure
    "23503": "unknown_reference",
    "08": "connection_lost",
    "28": "login_failed",
    "53": "database_resources",
    "23": "conflict",
    "22": "invalid_value",
    "42": "query_failed",
}

# Parts of the messages of a connection that could not be opened (libpq's or the server's, in English)
CONNECT_MESSAGES = (
    ("too many connections for role", "connection_limit_role"),
    ("too many clients", "connection_limit_server"),
    ("remaining connection slots are reserved", "connection_limit_server"),
    ("starting up", "database_starting"),
    ("shutting down", "database_starting"),
    ("in recovery mode", "database_starting"),
    ("not accepting connections", "database_starting"),
    ("password authentication failed", "login_failed"),
    ("no pg_hba.conf entry", "login_failed"),
    ("does not exist", "login_failed"),  # the role or the database
)


def _by_sqlstate(sqlstate: str | None) -> str | None:
    if not sqlstate:
        return None
    return SQLSTATES.get(sqlstate) or SQLSTATES.get(sqlstate[:2])


def classify(error: Exception) -> Kind:
    """The kind of an error raised while a statement ran (not while a connection was opened)."""
    if isinstance(error, ReportBusy):
        return KINDS["report_busy"]
    if isinstance(error, psycopg.Error):
        found = _by_sqlstate(error.sqlstate)
        if found:
            return KINDS[found]
        if isinstance(error, psycopg.OperationalError):
            return KINDS["connection_lost"]  # no answer from the server: the connection broke
        return KINDS["database_error"]
    return KINDS["internal_error"]


def classify_connect(error: Exception) -> Kind:
    """The kind of an error raised while a connection was opened."""
    text = str(error).lower() if isinstance(error, psycopg.Error) else ""
    for part, name in CONNECT_MESSAGES:
        if part in text:
            return KINDS[name]
    sqlstate = getattr(error, "sqlstate", None)
    if sqlstate == "53300":
        return KINDS["connection_limit_server"]
    found = _by_sqlstate(sqlstate)
    if found in ("login_failed", "database_starting", "database_resources"):
        return KINDS[found]
    return KINDS["database_unreachable"]  # timeout, refused, no route, closed while connecting


class ConnectRecord:
    """The outcome of the pool's last attempt to open a connection.

    A request that waited in vain for a connection (PoolTimeout) can't see why: the pool connects in the background.
    If that last attempt failed, its kind is the reason; if none has ended yet, no connection could be opened in time;
    if it worked, all connections were busy."""

    OPENED = "opened"

    def __init__(self, failures) -> None:
        self._lock = threading.Lock()
        self._failures = failures  # counter, by kind
        self.last_attempt: str | None = None  # None: no attempt has ended yet; OPENED; or the kind of its failure

    def failed(self, error: Exception) -> None:
        kind = classify_connect(error)
        with self._lock:
            self.last_attempt = kind.name
        self._failures.labels(kind.name).inc()
        fields = {"error": kind.name, "sqlstate": getattr(error, "sqlstate", None), "error_class": type(error).__name__}
        log.warning("database connection failed", extra={"fields": fields})

    def succeeded(self) -> None:
        with self._lock:
            self.last_attempt = self.OPENED

    def down(self) -> Kind | None:
        """Why no new connection can be opened now, or None if the last attempt worked or hasn't failed in that way."""
        last = self.last_attempt
        return KINDS[last] if last in DOWN else None

    def kind_of(self, error: Exception) -> Kind:
        if isinstance(error, DatabaseDown):
            return error.kind  # the next attempt may have ended since: the answer keeps the reason it was given for
        if not isinstance(error, PoolTimeout):
            return classify(error)
        last = self.last_attempt
        if last is None:
            return KINDS["database_unreachable"]
        return KINDS["pool_exhausted" if last == self.OPENED else last]


def connection_class(record: ConnectRecord) -> type[psycopg.Connection]:
    """A connection class for the pool that tells the record whether opening it worked."""

    class RecordedConnection(psycopg.Connection):
        @classmethod
        def connect(cls, *args, **kwargs):
            try:
                connection = super().connect(*args, **kwargs)
            except (psycopg.Error, OSError) as error:
                record.failed(error)
                raise
            record.succeeded()
            return connection

    return RecordedConnection


class PoolLogFilter(logging.Filter):
    """The pool logs each failed connection with its message, which holds the server's address: that line is
    replaced by the record's own one, and other lines of the pool keep only an error's class."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg == "error connecting in %r: %s":
            return False
        if isinstance(record.args, tuple):
            record.args = tuple(type(arg).__name__ if isinstance(arg, BaseException) else arg for arg in record.args)
        return True


def hide_pool_messages() -> None:
    pool_log = logging.getLogger("psycopg.pool")
    if not any(isinstance(existing, PoolLogFilter) for existing in pool_log.filters):
        pool_log.addFilter(PoolLogFilter())
