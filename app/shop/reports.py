"""Answers of the expensive reports, kept for some minutes in the app's memory.

A report reads up to 0.4 GB and holds one of the few database connections for seconds. The same periods are asked for again
and again, so an answer is kept, and each report is calculated only once at a time: who comes meanwhile waits without a
connection. The app is one process, so its own memory is enough.

For some periods the database holds a finished answer, made by the daily upkeep. It costs a few pages, so it is looked up
before the wait for a turn: a calculation of another period never holds it up."""

import threading
import time
from collections.abc import Callable, Iterable

from .errors import ReportBusy
from .observe import Metrics, add_step
from .sql import Query

Rows = list[dict]
Answer = tuple[Rows, float]  # the rows and their age in seconds
PATIENCE = 10.0  # seconds a request waits for its turn; it holds one of the web server's 40 threads meanwhile
clock = time.monotonic


class KeptReports:
    def __init__(
        self, reports: Iterable[Query], metrics: Metrics, keep: float, patience: float | None = None, at_most: int = 100
    ) -> None:
        self.keep = keep  # seconds; 0: nothing is kept, but still one calculation at a time
        self.patience = PATIENCE if patience is None else patience
        self.at_most = at_most
        self._turns = {report.name: threading.Lock() for report in reports}
        self._lock = threading.Lock()
        # question -> since when it is kept, the time its data is from, answer; the oldest first
        self._kept: dict[tuple, tuple[float, float, Rows]] = {}
        self._answers = metrics.report_answers
        for name in self._turns:
            for source in ("kept", "stored", "calculated", "busy"):
                self._answers.labels(name, source)  # starts at 0, so that Prometheus sees the first one as a step

    def get(
        self, report: Query, values: dict, calculate: Callable[[], Rows], look_up: Callable[[], Answer | None] | None = None
    ) -> Answer:
        """look_up finds the finished answer in the database, if there is one."""
        question = (report.name, *sorted(values.items()))
        found = self._find(question)
        if not found and look_up and (stored := look_up()):
            rows, age = stored
            self._keep(question, clock(), clock() - age, rows)
            self._answers.labels(report.name, "stored").inc()
            return stored
        if not found:
            turn = self._turns[report.name]
            started = time.perf_counter()
            my_turn = turn.acquire(timeout=self.patience)
            add_step("wait for the report's turn", started, "" if my_turn else "report_busy")
            if not my_turn:
                self._answers.labels(report.name, "busy").inc()
                raise ReportBusy
            try:
                found = self._find(question)  # the one before may have asked the same
                if not found:
                    read_at = clock()  # before the calculation: the database answers with the data of its start
                    rows = calculate()
                    self._keep(question, read_at, read_at, rows)
                    self._answers.labels(report.name, "calculated").inc()
                    return rows, clock() - read_at
            finally:
                turn.release()
        self._answers.labels(report.name, "kept").inc()
        return found

    def _find(self, question: tuple) -> Answer | None:
        with self._lock:
            kept_at, data_from, rows = self._kept.get(question, (None, None, None))
        if kept_at is None or clock() - kept_at >= self.keep:
            return None
        return rows, clock() - data_from

    def _keep(self, question: tuple, kept_at: float, data_from: float, rows: Rows) -> None:
        with self._lock:
            self._kept.pop(question, None)  # added again at the end: it is the newest now
            self._kept[question] = (kept_at, data_from, rows)
            while len(self._kept) > self.at_most:
                del self._kept[next(iter(self._kept))]
