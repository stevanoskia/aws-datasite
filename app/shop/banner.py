"""The bar at the top of the pages while the shop has a problem, or while somebody works on it.

Grafana's alerts decide it: Prometheus makes one number of them, shop:banner_level (banner.yaml of the monitoring server).
A thread asks for that number every 30 seconds, so no page ever waits for the monitoring. Without a usable answer there is
no bar: a monitoring server that is away says nothing about the shop.

Above the alerts stands a switch for planned maintenance: a file with the time until which it is on. It is looked up for every
page, so that it works at once, and it ends by itself.
"""

import json
import threading
import time
from http.client import HTTPConnection
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlencode

from prometheus_client import Gauge

from .observe import Metrics, log

EVERY = 30.0  # seconds between two questions
PATIENCE = 2.0  # seconds to wait for the answer
QUESTION = "/api/v1/query?" + urlencode({"query": "shop:banner_level"})


class Bar(NamedTuple):
    name: str
    text: str


# Only text: at every level the pages keep working as they can
MAINTENANCE = 2
BARS = {
    0: None,
    1: Bar("degraded", "The shop may be slow, and some requests may fail. The team has been told."),
    MAINTENANCE: Bar("maintenance", "The shop is under maintenance. Please try again later."),
}


class Banner:
    def __init__(self, address: str, switch: Path | None, metrics: Metrics) -> None:
        self.address = address  # of Prometheus, host:port; empty = no bar from the alerts
        self.switch = switch
        self.level = 0  # what the alerts say
        self.problem = ""  # why the last question got no usable answer
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._watch, name="banner", daemon=True)
        shown = Gauge("shop_banner_level", "The pages' bar: 0 none, 1 degraded, 2 maintenance", registry=metrics.registry)
        shown.set_function(lambda: self.shown)
        if address:
            up = Gauge("shop_banner_source_up", "1 if the last question for the level was answered", registry=metrics.registry)
            up.set_function(lambda: 0 if self.problem else 1)

    @property
    def shown(self) -> int:
        return MAINTENANCE if self._switched_on() else self.level

    @property
    def bar(self) -> Bar | None:
        return BARS[self.shown]

    def _switched_on(self) -> bool:
        try:
            return self.switch is not None and time.time() < int(self.switch.read_text())
        except OSError, ValueError:
            return False  # no file, the usual case; or nothing that is a time

    def start(self) -> None:
        log.info("banner on" if self.address else "banner off: no address of Prometheus")
        if self.address:
            self.thread.start()

    def stop(self) -> None:
        self.stopped.set()
        if self.thread.is_alive():
            self.thread.join(PATIENCE + 1)

    def _watch(self) -> None:
        while not self.stopped.is_set():
            self._update()
            self.stopped.wait(EVERY)

    def _update(self) -> None:
        try:
            level, problem = self._ask(), ""
        except Exception as error:  # whatever it was: the thread must go on asking, and the pages go without a bar
            level, problem = 0, type(error).__name__
        if problem and not self.problem:  # once, not every 30 seconds
            log.warning("banner not readable", extra={"fields": {"error_class": problem}})
        if self.problem and not problem:
            log.info("banner readable again")
        if level != self.level:
            log.info("banner changed", extra={"fields": {"banner_level": level}})
        self.level, self.problem = level, problem

    def _ask(self) -> int:
        connection = HTTPConnection(self.address, timeout=PATIENCE)
        try:
            connection.request("GET", QUESTION)
            answer = json.loads(connection.getresponse().read())
        finally:
            connection.close()
        (series,) = answer["data"]["result"]  # one series: none (no level worked out yet) is no answer either
        level = int(series["value"][1])
        if level not in BARS:
            raise ValueError("a level the app doesn't know")
        return level
