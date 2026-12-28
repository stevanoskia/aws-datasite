"""The steps of every request, for Tempo (docs/adr/0015-traces.md): when each one began and how long it took.

A finished request only joins a list. A thread sends the list every two seconds, so no request ever waits for the monitoring;
what Tempo doesn't take is thrown away. A trace holds names and times, never a value or an address: no email, no search text,
no number of a customer or an order.

Only Python's own library is needed, so that the live test of Tempo (scripts/ci_test_traces.py) sends with this code."""

import json
import logging
import os
import queue
import threading
from collections.abc import Iterable
from http.client import HTTPConnection
from typing import NamedTuple

EVERY = 2.0  # seconds between two messages
PATIENCE = 2.0  # seconds to wait for Tempo's answer
AT_MOST = 1000  # finished requests that wait to be sent; the heaviest load test makes 100 in two seconds

log = logging.getLogger("shop")


class Step(NamedTuple):
    name: str
    started: float  # time.perf_counter()
    ended: float
    error: str = ""  # why it failed: an SQLSTATE, or the kind of a failed request (errors.py)


class Trace(NamedTuple):
    trace_id: str  # 32 hexadecimal digits, the request's ID
    request: Step  # the whole request; the others lie inside it
    began: int  # when that was: nanoseconds since 1970
    attributes: dict[str, str | int]
    steps: list[Step]


class Refused(Exception):
    """Tempo answered, but did not take the traces."""


def message(traces: Iterable[Trace], version: str) -> bytes:
    """The traces in OpenTelemetry's format (OTLP as JSON): one entry per step, each below the entry of its request."""
    spans = []
    for trace in traces:
        root = _new_id()
        spans.append(_span(trace, trace.request, root, "", trace.attributes))
        spans += [_span(trace, step, _new_id(), root, {}) for step in trace.steps]
    resource = {"attributes": _attributes({"service.name": "shop", "service.version": version})}
    parts = [{"resource": resource, "scopeSpans": [{"scope": {"name": "shop"}, "spans": spans}]}]
    return json.dumps({"resourceSpans": parts}, separators=(",", ":")).encode()


def _new_id() -> str:
    return os.urandom(8).hex()


def _span(trace: Trace, step: Step, span_id: str, parent: str, attributes: dict[str, str | int]) -> dict:
    def moment(seconds: float) -> str:
        return str(trace.began + round((seconds - trace.request.started) * 1e9))

    span = {
        "traceId": trace.trace_id,
        "spanId": span_id,
        "parentSpanId": parent,
        "name": step.name,
        "kind": 1 if parent else 2,  # 2: the answer of a server
        "startTimeUnixNano": moment(step.started),
        "endTimeUnixNano": moment(step.ended),
    }
    if step.error:
        attributes = {**attributes, "error.type": step.error}
        span["status"] = {"code": 2}  # Grafana shows it in red
    span["attributes"] = _attributes(attributes)
    return span


def _attributes(values: dict[str, str | int]) -> list[dict]:
    return [
        {"key": key, "value": {"intValue": str(value)} if isinstance(value, int) else {"stringValue": value}}
        for key, value in values.items()
    ]


def send(address: str, body: bytes) -> None:
    """Hands a message to Tempo. Anything but a full acceptance is an error."""
    connection = HTTPConnection(address, timeout=PATIENCE)
    try:
        connection.request("POST", "/v1/traces", body, {"Content-Type": "application/json"})
        answer = connection.getresponse()
        text = answer.read()
    finally:
        connection.close()
    if answer.status != 200:
        raise Refused(f"status {answer.status}")
    partly = json.loads(text or b"{}").get("partialSuccess") or {}
    if int(partly.get("rejectedSpans") or 0):
        raise Refused("taken in part only")


class Traces:
    def __init__(self, address: str, version: str, counter) -> None:
        self.address = address  # of Tempo, host:port; empty = there are no traces
        self.version = version
        self.every = EVERY
        self.waiting: queue.Queue[Trace] = queue.Queue(AT_MOST)
        self.sent, self.dropped = counter.labels("sent"), counter.labels("dropped")
        self.problem = ""  # why the last message was not taken
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._work, name="traces", daemon=True)

    def add(self, trace: Trace) -> None:
        """Called at the end of a request, if there is an address: must neither wait nor fail."""
        try:
            self.waiting.put_nowait(trace)
        except queue.Full:
            self.dropped.inc()

    def start(self) -> None:
        log.info("traces on" if self.address else "traces off: no address of Tempo")
        if self.address:
            self.thread.start()

    def stop(self) -> None:
        """Sends what still waits."""
        self.stopped.set()
        if self.thread.is_alive():
            self.thread.join(2 * PATIENCE + 1)

    def _work(self) -> None:
        while not self.stopped.wait(self.every):
            self._send_waiting()
        self._send_waiting()

    def _send_waiting(self) -> None:
        traces = [self.waiting.get_nowait() for _ in range(self.waiting.qsize())]  # nobody else takes from it
        if not traces:
            return
        problem = ""
        try:
            send(self.address, message(traces, self.version))
        except Refused as error:
            problem = str(error)
        except Exception as error:  # whatever it was: the thread must go on
            problem = type(error).__name__
        (self.dropped if problem else self.sent).inc(len(traces))
        if problem and not self.problem:  # once, not every two seconds
            log.warning("traces not sent", extra={"fields": {"reason": problem}})
        if self.problem and not problem:
            log.info("traces sent again")
        self.problem = problem
