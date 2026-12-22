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
    (sql.PRODUCT_REVIEWS, {"product_id": 1, "limit": 10}, "reviews_product_id_created_at_idx"),
    (sql.CUSTOMERS_BY_EMAIL, {"email": "User1@example.com"}, "customers_lower_email_idx"),
]


def plan_of(admin, query, values) -> str:
    # Reading these small tables in full is cheap. Switched off, the plan shows whether the index fits the statement at all
    with admin.transaction():
        admin.execute("set local enable_seqscan = off")
        rows = admin.execute(b"explain " + query.text, values).fetchall()
    return "\n".join(row["QUERY PLAN"] for row in rows)


@pytest.mark.parametrize(("query", "values", "index"), STATEMENTS, ids=[query.name for query, _, _ in STATEMENTS])
def test_the_statement_uses_its_index(admin, query, values, index):
    plan = plan_of(admin, query, values)
    assert index in plan and "Seq Scan" not in plan, plan


def test_the_newest_reviews_are_the_last_ones_in_the_index(admin):
    """Otherwise all reviews of a product are read and sorted to show 10 of them: 21,000 for the most popular one."""
    with admin.transaction():
        # A product here has only a few reviews: sorting them would be just as cheap
        admin.execute("set local enable_sort = off")
        plan = plan_of(admin, sql.PRODUCT_REVIEWS, {"product_id": 1, "limit": 10})
    assert "Presorted Key: created_at" in plan and "reviews_product_id_created_at_idx" in plan, plan


def test_the_top_products_read_only_the_order_lines_of_the_period(admin):
    with admin.transaction(force_rollback=True):
        # It holds the time as well, and on so few orders PostgreSQL may choose either
        admin.execute("drop index shop.orders_customer_id_created_at_idx")
        plan = plan_of(admin, sql.TOP_PRODUCTS, {"start": "2026-10-25", "end": "2026-11-01", "limit": 10})
    ends = plan.partition("CTE bounds")[2].partition("InitPlan")[0]
    assert "orders_created_at_idx" in ends, f"the lowest and highest order are not found through the time index\n{plan}"
    assert "order_id >= " in plan and "order_id <= " in plan, f"the lines are not limited to the period's orders\n{plan}"
    assert "Seq Scan" not in plan, plan


def test_the_top_products_are_planned_for_their_own_period(make_settings):
    """One plan for all periods looks up the lines of every order one by one: a million pages for a month."""
    period = {"start": "2026-10-25", "end": "2026-11-01"}
    with psycopg.connect(**make_settings().connection_kwargs()) as connection, connection.transaction():
        session = Session(connection, Metrics())
        for _ in range(10):  # prepared after 5 executions
            session.all(sql.TOP_PRODUCTS, **period, limit=10)
            session.all(sql.EVENT_COUNTS, **period)
        prepared = str(connection.execute("select statement from pg_prepared_statements").fetchall())
    assert "/* event_counts */" in prepared, "nothing was prepared: this test proves nothing"
    assert "/* top_products */" not in prepared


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
