"""The bar at the top of the pages, with a stand-in for Prometheus: which answer gives which bar, and that nothing the monitoring
does, or fails to do, holds a page up. No database needed: the order form is drawn without one."""

import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from shop import banner
from shop.settings import Settings

ASKED_EVERY, PATIENCE = 0.05, 0.5  # the real ones, 30 s and 2 s, would make the tests wait


def level(value: object) -> str:
    """What Prometheus answers: the level is a text in a pair with its time."""
    series = {"metric": {"__name__": "shop:banner_level"}, "value": [1797336000.123, str(value)]}
    return json.dumps({"status": "success", "data": {"resultType": "vector", "result": [series]}})


NO_SERIES = json.dumps({"status": "success", "data": {"resultType": "vector", "result": []}})


class Prometheus:
    def __init__(self) -> None:
        self.answer, self.status, self.pause, self.questions = level(0), 200, 0.0, []
        stand_in = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                asked = urlsplit(self.path)
                stand_in.questions.append((asked.path, parse_qs(asked.query)))
                body, status = stand_in.answer.encode(), stand_in.status
                time.sleep(stand_in.pause)
                try:
                    self.send_response(status)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except OSError:
                    pass  # the app has stopped waiting

            def log_message(self, *_: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.address = f"127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def prometheus():
    stand_in = Prometheus()
    yield stand_in
    stand_in.stop()


@pytest.fixture
def start(run_app, tmp_path, monkeypatch):
    """Starts an app without a database, with the given address of Prometheus and file of the switch."""
    monkeypatch.setattr(banner, "EVERY", ASKED_EVERY)
    monkeypatch.setattr(banner, "PATIENCE", PATIENCE)
    (tmp_path / "password").write_text("unused")

    def start(address: str, switch=None):
        settings = {"db_port": 1, "pool_timeout": 0.5, "prometheus_address": address, "banner_switch": switch}
        return run_app(Settings("127.0.0.1", tmp_path / "password", **settings))

    return start


def bar(client, address: str = "/shop/order") -> tuple[str, str] | None:
    """The bar of a page: its kind and its text."""
    found = re.findall(r'<p class="banner ([a-z]+)" role="status">([^<]*)</p>', client.get(address).text)
    assert len(found) <= 1
    return found[0] if found else None


def wait_for(check, what: str) -> None:
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, f"after 10 s still not: {what}"
        time.sleep(0.02)


def becomes(client, kind: str | None) -> None:
    """Waits until the pages show this kind of bar (None: no bar)."""
    wait_for(lambda: (bar(client) or (None,))[0] == kind, f"the bar is {kind}")


def test_the_level_decides_the_bar(start, prometheus):
    client = start(prometheus.address)
    assert bar(client) is None
    prometheus.answer = level(1)
    becomes(client, "degraded")
    assert bar(client)[1] == "The shop may be slow, and some requests may fail. The team has been told."
    prometheus.answer = level(2)
    becomes(client, "maintenance")
    assert bar(client)[1] == "The shop is under maintenance. Please try again later."
    prometheus.answer = level(0)
    becomes(client, None)
    assert set(map(str, prometheus.questions)) == {str(("/api/v1/query", {"query": ["shop:banner_level"]}))}


def test_every_page_shows_the_bar_and_the_api_stays_as_it_is(start, prometheus):
    prometheus.answer = level(1)
    client = start(prometheus.address)
    becomes(client, "degraded")
    # The form, the empty history, "not available" (there is no database here) and "wrong address": all from base.html
    for address, status in (("/shop/order", 200), ("/shop/history", 200), ("/shop", 503), ("/shop?page=x", 400)):
        assert client.get(address).status_code == status and bar(client, address)[0] == "degraded", address
    assert client.get("/orders/1").json()["error"] == "database_unreachable"
    metrics = client.get("/metrics").text
    assert "shop_banner_level 1.0" in metrics and "shop_banner_source_up 1.0" in metrics


@pytest.mark.parametrize(
    "answer, status",
    [
        (NO_SERIES, 200),  # Prometheus has just started
        (level(7), 200),
        (level("NaN"), 200),
        ('{"status":"error","errorType":"unavailable"}', 503),
        ("<html>something else listens here</html>", 200),
        ('{"data": null}', 200),
        ("", 200),
    ],
)
def test_an_answer_without_a_level_is_no_bar_and_the_next_good_one_counts(start, prometheus, answer, status):
    prometheus.answer = level(2)
    client = start(prometheus.address)
    becomes(client, "maintenance")
    prometheus.answer, prometheus.status = answer, status
    becomes(client, None)
    assert "shop_banner_source_up 0.0" in client.get("/metrics").text
    prometheus.answer, prometheus.status = level(1), 200
    becomes(client, "degraded")


def test_a_slow_prometheus_takes_the_bar_away_and_holds_no_page_up(start, prometheus):
    prometheus.answer = level(1)
    client = start(prometheus.address)
    becomes(client, "degraded")
    prometheus.pause = 5
    started, shown, times = time.monotonic(), True, []
    while shown:
        before = time.monotonic()
        assert before - started < 3, "the bar of an answer long ago is still there"
        shown = bar(client)
        times.append(time.monotonic() - before)
    assert max(times) < PATIENCE / 2, f"a page took {max(times):.2f} s while Prometheus was slow"


def test_without_prometheus_the_shop_runs_without_a_bar(start, prometheus):
    prometheus.answer = level(1)
    client = start(prometheus.address)
    becomes(client, "degraded")
    prometheus.stop()
    becomes(client, None)
    assert client.get("/shop/order").status_code == 200


@pytest.mark.parametrize("address", ["", "not an address:x"])
def test_without_an_address_there_is_never_a_bar(start, address):
    client = start(address)
    assert bar(client) is None and client.get("/shop/order").status_code == 200
    metrics = client.get("/metrics").text
    assert "shop_banner_level 0.0" in metrics and ("shop_banner_source_up" in metrics) == bool(address)


def test_the_log_says_once_what_changed_and_never_the_address(start, prometheus, capfd):
    client = start(prometheus.address)
    prometheus.answer = level(1)
    becomes(client, "degraded")
    prometheus.answer = "nonsense"
    becomes(client, None)
    asked = len(prometheus.questions)
    wait_for(lambda: len(prometheus.questions) >= asked + 5, "asked again")  # it goes on failing, and that is no news
    prometheus.answer = level(0)
    wait_for(lambda: "shop_banner_source_up 1.0" in client.get("/metrics").text, "readable again")
    output = capfd.readouterr().out
    said = [json.loads(line) for line in output.splitlines() if '"banner' in line]
    assert [(line["message"], line.get("banner_level"), line.get("error_class")) for line in said] == [
        ("banner on", None, None),
        ("banner changed", 1, None),
        ("banner not readable", None, "JSONDecodeError"),
        ("banner changed", 0, None),
        ("banner readable again", None, None),
    ]
    assert prometheus.address not in output


def test_the_switch_stands_above_the_alerts_works_at_once_and_ends_by_itself(start, prometheus, tmp_path):
    prometheus.answer = level(1)
    switch = tmp_path / "maintenance-until"
    client = start(prometheus.address, switch)
    becomes(client, "degraded")
    switch.write_text(f"{int(time.time()) + 3600}\n")
    assert bar(client)[0] == bar(client, "/shop")[0] == "maintenance"  # the very next page, and the one without a database
    assert "shop_banner_level 2.0" in client.get("/metrics").text
    switch.write_text(f"{int(time.time()) - 1}\n")  # its time is over
    assert bar(client)[0] == "degraded"
    for text in ("", "soon", "9" * 5000):
        switch.write_text(text)
        assert bar(client)[0] == "degraded", f"a file with {text[:10]!r}"
    switch.unlink()
    assert bar(client)[0] == "degraded"


def test_the_switch_works_without_the_monitoring(start, tmp_path):
    switch = tmp_path / "maintenance-until"
    client = start("", switch)
    assert bar(client) is None
    switch.write_text(str(int(time.time()) + 3600))
    assert bar(client)[0] == "maintenance"


def test_the_settings_come_from_the_environment():
    env = {"DB_HOST": "db", "DB_PASSWORD_FILE": "x"}
    assert Settings.from_env(env).prometheus_address == ""
    assert Settings.from_env({**env, "PROMETHEUS_ADDRESS": "10.0.0.1:9090"}).prometheus_address == "10.0.0.1:9090"
    assert Settings.from_env(env).banner_switch is None
    assert Settings.from_env({**env, "BANNER_SWITCH": "/run/banner/x"}).banner_switch == Path("/run/banner/x")
    assert (banner.EVERY, banner.PATIENCE) == (30, 2)
