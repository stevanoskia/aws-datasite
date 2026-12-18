"""A statement and the index that was made for it belong together: a change to one of them must not part them unnoticed."""

import psycopg
import pytest

from shop import sql
from shop.database import Session
from shop.observe import Metrics

STATEMENTS = [
    (sql.ORDER_HISTORY, {"customer_id": 1, "limit": 20, "offset": 0}, "orders_customer_id_created_at_idx"),
    (sql.ORDER_PAYMENTS, {"order_id": 1}, "payments_order_id_idx"),
    (sql.SET_PAYMENT_STATUS, {"order_id": 1, "status": "captured"}, "payments_order_id_idx"),
    (sql.ORDERS_BY_STATUS, {"status": "pending", "limit": 20}, "orders_status_created_at_id_idx"),
    (sql.EVENT_COUNTS, {"start": "2026-10-25", "end": "2026-11-01"}, "events_created_at_idx"),
]


@pytest.mark.parametrize(("query", "values", "index"), STATEMENTS, ids=[query.name for query, _, _ in STATEMENTS])
def test_the_statement_uses_its_index(admin, query, values, index):
    # Reading these small tables in full is cheap. Switched off, the plan shows whether the index fits the statement at all
    with admin.transaction():
        admin.execute("set local enable_seqscan = off")
        rows = admin.execute(b"explain " + query.text, values).fetchall()
    plan = "\n".join(row["QUERY PLAN"] for row in rows)
    assert index in plan and "Seq Scan" not in plan, plan


def test_many_lists_of_delivered_orders_do_not_slow_down_the_others(make_settings):
    """PostgreSQL may keep one plan for all values of a prepared statement. Chosen because of the delivered orders, it
    can't use the index, which leaves them out: from then on this connection would read the whole table for any status."""
    full_reads = "select seq_scan from pg_stat_xact_user_tables where relid = 'shop.orders'::regclass"
    with psycopg.connect(**make_settings().connection_kwargs()) as connection, connection.transaction():
        session = Session(connection, Metrics())
        for _ in range(15):  # prepared after 5 executions, the plan for all values is possible after 5 more
            session.all(sql.ORDERS_BY_STATUS, status="delivered", limit=20)
        before = connection.execute(full_reads).fetchone()[0]
        assert before >= 15, "the delivered orders are not read in full: this test proves nothing"
        session.all(sql.ORDERS_BY_STATUS, status="pending", limit=20)
        assert connection.execute(full_reads).fetchone()[0] == before
