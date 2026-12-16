"""A statement and the index that was made for it belong together: a change to one of them must not part them unnoticed."""

from shop import sql


def test_the_order_history_uses_its_index(admin):
    # Reading this small table in full is cheap. Switched off, the plan shows whether the index fits the statement at all
    with admin.transaction():
        admin.execute("set local enable_seqscan = off")
        rows = admin.execute(b"explain " + sql.ORDER_HISTORY.text, {"customer_id": 1, "limit": 20, "offset": 0}).fetchall()
    plan = "\n".join(row["QUERY PLAN"] for row in rows)
    assert "orders_customer_id_created_at_idx" in plan and "Seq Scan" not in plan, plan
