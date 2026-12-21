"""The database's connections and memory, shared out: what the app may use must fit what the db.t4g.micro has.

The numbers come from the instance (read with SQL) and from the migrations that create the logins. A change to the pool, a
login's limit or a new login without a limit has to fit, or these tests fail.
"""

import re
from pathlib import Path

from shop.settings import Settings

ROOT = Path(__file__).resolve().parents[3]
MIGRATIONS = ROOT / "db/migrations"
DEPLOY_SCRIPT = ROOT / "terraform/modules/app-deploy/scripts/deploy.sh"

MAX_CONNECTIONS = 78  # RDS: LEAST(DBInstanceClassMemory/9531392, 5000) on the db.t4g.micro
RESERVED = 3 + 2  # superuser_reserved_connections (AWS's own administration) + reserved_connections (administrators)
# The instance has about 717 MB for everything. With about 10 statements reading whole tables at once (each with its parallel
# workers) the database ran out of memory, or took no new connection for 94 s (ADR-0007, connection budget)
HEAVY_AT_ONCE = 4
SPARE = 2  # connections the app's login keeps beyond the pool: old ones the server has not yet seen closed
# The database exporter (postgres_exporter 0.21) keeps one connection and opens another one for every scrape
EXPORTER_CONNECTIONS = 2
DATA_SOURCES = ROOT / "terraform/modules/observability/files/obs/grafana/datasources.yaml"

LOGIN = re.compile(r"create role (\w+)\s+(?:with\s+)?login(?:\s+connection limit (-?\d+))?", re.IGNORECASE)
CHANGED = re.compile(r"alter role (\w+)\s+(?:with\s+)?connection limit (-?\d+)", re.IGNORECASE)


def login_limits() -> dict[str, int | None]:
    """The connection limit of every login the migrations create, after all of them have run (None = no limit)."""
    limits: dict[str, int | None] = {}
    for migration in sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        text = re.sub(r"--[^\n]*", "", migration.read_text(encoding="utf-8"))
        for name, limit in LOGIN.findall(text):
            limits[name] = int(limit) if limit else None
        for name, limit in CHANGED.findall(text):
            limits[name] = int(limit)
    return {name: None if limit is not None and limit < 0 else limit for name, limit in limits.items()}


def app_pool() -> int:
    """The pool size the app runs with on the server: the default, since the deploy sets no other."""
    return Settings.from_env({"DB_HOST": "db", "DB_PASSWORD_FILE": "/dev/null"}).pool_max


def test_the_migrations_create_the_logins_this_budget_knows():
    assert set(login_limits()) == {"shop_app", "shop_migrate", "shop_monitor"}


def test_every_login_has_a_connection_limit():
    assert [name for name, limit in login_limits().items() if limit is None] == []


def test_all_logins_together_leave_room_for_the_administrators():
    # A login without a limit could take every connection
    assert sum(MAX_CONNECTIONS if limit is None else limit for limit in login_limits().values()) + RESERVED <= MAX_CONNECTIONS


def test_the_pool_stays_below_the_apps_login_limit():
    # Otherwise a full pool would be refused by the database (connection_limit_role) instead of waiting (pool_exhausted)
    assert app_pool() + SPARE <= login_limits()["shop_app"]


def test_the_monitoring_login_leaves_room_for_the_exporter():
    # Grafana logs in as shop_monitor too. One connection less, and an open dashboard gets a scrape refused: the alert "database
    # not reachable" would fire although the database is fine
    [grafana] = re.findall(r"^      maxOpenConns: (\d+)", DATA_SOURCES.read_text(encoding="utf-8"), re.MULTILINE)
    assert login_limits()["shop_monitor"] >= EXPORTER_CONNECTIONS + int(grafana)


def test_the_pool_runs_no_more_heavy_statements_than_the_memory_allows():
    assert app_pool() <= HEAVY_AT_ONCE


def test_the_deploy_does_not_set_another_pool_size():
    assert "POOL_MAX" not in DEPLOY_SCRIPT.read_text(encoding="utf-8")
