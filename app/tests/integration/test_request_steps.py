"""The steps of a request against the real database: the ones a transaction really has, and which one waited."""

import json
import threading
import time

import psycopg
import pytest

from shop import traces


@pytest.fixture(scope="module")
def traced(run_app, make_settings):
    """An app that sends its traces to this test, and a function that waits for the one with an ID."""
    bodies = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(traces, "EVERY", 0.05)
        patch.setattr(traces, "send", lambda address, body: bodies.append((address, json.loads(body))))
        client = run_app(make_settings(traces_address="tempo:4318"))

        def steps(trace_id: str) -> dict[str, float]:
            """Name and duration in ms of each step, in their order. A name that comes again gets a number."""
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                spans = [span for _, body in bodies for span in body["resourceSpans"][0]["scopeSpans"][0]["spans"]]
                found = [span for span in spans if span["traceId"] == trace_id and span["parentSpanId"]]
                if found:
                    names = [span["name"] for span in found]
                    numbered = [
                        f"{name} {names[:at].count(name) + 1}" if name in names[:at] else name for at, name in enumerate(names)
                    ]
                    times = [(int(span["startTimeUnixNano"]), int(span["endTimeUnixNano"])) for span in found]
                    edges = [edge for step in times for edge in step]
                    assert edges == sorted(edges), "the steps overlap"
                    return {name: (end - start) / 1e6 for name, (start, end) in zip(numbered, times, strict=True)}
                time.sleep(0.02)
            raise AssertionError(f"no trace {trace_id}")

        yield client, steps


def order(client, trace_id: str, products: list[int], quantity: int = 1):
    lines = [{"product_id": product, "quantity": quantity} for product in products]
    body = {"customer_id": 1, "payment_method": "card", "lines": lines}
    return client.post("/orders", json=body, headers={"X-Request-ID": trace_id})


def test_an_order_shows_every_statement_and_its_commit(traced, new_products):
    client, steps = traced
    assert order(client, "a" * 32, new_products(5, 5)).status_code == 201
    took = steps("a" * 32)
    assert list(took) == [
        "wait for a connection", "begin", "product_prices", "take_stock", "take_stock 2", "add_order", "add_order_lines",
        "add_payment", "commit",
    ]  # fmt: skip
    assert all(duration > 0 for duration in took.values())


def test_a_refused_order_ends_with_a_rollback_and_changes_nothing(traced, new_products, value):
    client, steps = traced
    (enough, too_few) = new_products(5, 0)
    assert order(client, "b" * 32, [enough, too_few]).status_code == 409
    assert list(steps("b" * 32))[-2:] == ["take_stock 2", "rollback"]
    assert value("select quantity from shop.inventory where product_id = %s", enough) == 5


def test_a_request_that_waits_for_another_one_shows_where(traced, new_products):
    """What the traces are for: the total says 0.5 s, the trace says which statement stood in the queue."""
    client, steps = traced
    (product,) = new_products(5)
    with psycopg.connect(dbname="app_test") as blocker:
        blocker.execute("select from shop.inventory where product_id = %s for update", (product,))
        release = threading.Timer(0.5, blocker.rollback)
        release.start()
        assert order(client, "c" * 32, [product]).status_code == 201
        release.join()
    took = steps("c" * 32)
    assert took.pop("take_stock") >= 400
    assert max(took.values()) < 200
