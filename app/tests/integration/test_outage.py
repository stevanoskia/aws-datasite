"""The database goes away and comes back, through a proxy that the test cuts (conftest.py)."""

import re
import time

from shop.database import RETRY_PAUSE_MAX

# The pool's pauses between attempts grow 1, 2, 4 ... s. Uncapped, its attempts come about 1, 3, 7, 15, 31 s after
# the first failure (each +-10 %): restored after 17 s, the database would be found only 11 s or more later.
# Capped, the next attempt comes within RETRY_PAUSE_MAX.
AWAY_SECONDS = 17
BACK_WITHIN = 8
POOL_MAX = 4


def database_up(client) -> float:
    return float(re.search(r"^shop_database_up (\S+)$", client.get("/metrics").text, re.M).group(1))


def test_a_database_that_goes_away_is_answered_at_once_and_found_again_soon(run_app, make_settings, proxy):
    assert BACK_WITHIN > RETRY_PAUSE_MAX + 1
    client = run_app(make_settings(db_host="127.0.0.1", db_port=proxy.port, pool_min=2, pool_max=POOL_MAX, pool_timeout=5))
    assert client.get("/orders/4000").status_code == 200
    assert database_up(client) == 1

    proxy.cut()
    away = time.monotonic()
    # The first request finds the closed connections and waits for a new one (at most the pool's 5 s); then the cause is known
    first = client.get("/orders/4000")
    assert (first.status_code, first.json()["error"]) == (503, "database_unreachable")
    for _ in range(5):
        started = time.monotonic()
        answer = client.get("/orders/4000")
        assert (answer.status_code, answer.json()["error"]) == (503, "database_unreachable")
        assert time.monotonic() - started < 1, "a request waited for the pool although the database is known to be away"
    assert database_up(client) == 0
    page = client.get("/shop")
    assert page.status_code == 503 and page.headers["content-type"].startswith("text/html")

    time.sleep(max(0.0, away + AWAY_SECONDS - time.monotonic()))
    proxy.restore()
    back = time.monotonic()
    while client.get("/orders/4000").status_code != 200:
        assert time.monotonic() - back < BACK_WITHIN, f"the database was back for {BACK_WITHIN} s and not found"
        time.sleep(0.2)
    assert database_up(client) == 1
    assert proxy.peak <= POOL_MAX, f"{proxy.peak} connections at the same time, the pool may have {POOL_MAX}"
