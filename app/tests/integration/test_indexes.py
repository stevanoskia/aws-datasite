"""A statement and the index that was made for it belong together: a change to one of them must not part them unnoticed."""

import pytest

from shop import sql

STATEMENTS = [
    (sql.ORDER_HISTORY, {"customer_id": 1, "limit": 20, "offset": 0}, "orders_customer_id_created_at_idx"),
    (sql.ORDER_PAYMENTS, {"order_id": 1}, "payments_order_id_idx"),
    (sql.SET_PAYMENT_STATUS, {"order_id": 1, "status": "captured"}, "payments_order_id_idx"),
]


@pytest.mark.parametrize(("query", "values", "index"), STATEMENTS, ids=[query.name for query, _, _ in STATEMENTS])
def test_the_statement_uses_its_index(admin, query, values, index):
    # Reading these small tables in full is cheap. Switched off, the plan shows whether the index fits the statement at all
    with admin.transaction():
        admin.execute("set local enable_seqscan = off")
        rows = admin.execute(b"explain " + query.text, values).fetchall()
    plan = "\n".join(row["QUERY PLAN"] for row in rows)
    assert index in plan and "Seq Scan" not in plan, plan
