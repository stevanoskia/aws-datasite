"""While the database is away: when a request is answered at once, and how the pool looks for the database again
(its attempts run by hand, with a clock that only the test moves: ten minutes take no time). No database needed."""

from contextlib import nullcontext

import psycopg
import psycopg_pool.pool
import pytest

from shop.database import RETRY_PAUSE_MAX, Database
from shop.errors import DatabaseDown
from shop.observe import Metrics
from shop.settings import Settings


@pytest.fixture
def database(tmp_path):
    password_file = tmp_path / "password"
    password_file.write_text("unused")
    return Database(Settings(db_host="127.0.0.1", db_password_file=password_file), Metrics())


def test_a_free_connection_is_still_used_while_new_ones_are_refused(database, monkeypatch):
    database.record.failed(psycopg.OperationalError('FATAL:  password authentication failed for user "shop_app"'))
    open_connection = object()  # opened before the password changed: it still works
    monkeypatch.setattr(database.pool, "connection", lambda timeout=None: nullcontext(open_connection))
    monkeypatch.setattr(database.pool, "get_stats", lambda: {"pool_available": 1})
    with database.session() as session:
        assert session.connection is open_connection
    monkeypatch.setattr(database.pool, "get_stats", lambda: {"pool_available": 0})
    with pytest.raises(DatabaseDown) as refused, database.session():
        pass
    assert refused.value.kind.name == "login_failed"


@pytest.fixture
def pool(database, monkeypatch):
    pool = database.pool

    def refused(timeout=None):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(pool, "_connect", refused)
    return pool


def test_the_pool_tries_again_at_least_every_few_seconds_and_never_gives_up(pool, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(psycopg_pool.pool, "monotonic", lambda: now[0])
    scheduled, gave_up = [], []
    monkeypatch.setattr(pool, "schedule_task", lambda task, delay: scheduled.append((task, delay)))
    monkeypatch.setattr(pool, "reconnect_failed", lambda: gave_up.append(now[0]))

    pool._add_connection(None)  # what the pool runs when a connection is to be opened
    pauses = []
    while now[0] < 1000 + 600:  # ten minutes; the library's default gives up after five
        assert scheduled and not gave_up, f"no further attempt after {now[0] - 1000:.0f} s"
        (task, pause), *_ = scheduled
        scheduled.clear()
        pauses.append(pause)
        now[0] += pause
        task._run(pool)
    assert 0.8 < pauses[0] < 1.2 and pauses[1] == pauses[0] * 2  # still doubling at first: no attempt storm
    assert max(pauses) <= RETRY_PAUSE_MAX, f"paused {max(pauses):.0f} s: a database that is back would be found late"
    assert pauses[-1] == RETRY_PAUSE_MAX
