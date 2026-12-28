"""The shop's API."""

from contextlib import asynccontextmanager
from typing import Annotated

import psycopg
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client.exposition import choose_encoder
from psycopg.types.json import Jsonb
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import pages, service, sql
from .banner import Banner
from .database import Database
from .errors import ReportBusy, kind_for_status
from .models import (
    NO_ZERO_CHARACTER,
    CategoryId,
    Id,
    Limit,
    NewEvent,
    NewOrder,
    NewReview,
    OrderStatus,
    Page,
    PageSize,
    Period,
    StatusChange,
)
from .observe import Metrics, ObserveMiddleware, error_answer, log, setup_logging
from .reports import Answer, KeptReports
from .settings import Settings
from .traces import Traces

# status now -> status it may change to -> what happens to its payment
STATUS_CHANGES = {
    "pending": {"paid": "captured", "cancelled": "failed"},
    "paid": {"shipped": "captured", "cancelled": "refunded"},
    "shipped": {"delivered": "captured"},
    "delivered": {"returned": "refunded"},
}


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    setup_logging(settings.version)
    metrics = Metrics()
    database = Database(settings, metrics)
    banner = Banner(settings.prometheus_address, settings.banner_switch, metrics)
    traces = Traces(settings.traces_address, settings.version, metrics.traces)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        database.open()
        banner.start()
        traces.start()
        yield
        banner.stop()
        database.close()
        traces.stop()  # the last requests are over

    app = FastAPI(title="Shop", version=settings.version, lifespan=lifespan)
    app.state.database = database
    app.state.banner = banner  # base.html shows its bar
    app.add_middleware(ObserveMiddleware, metrics=metrics, traces=traces)
    add_error_handlers(app, database)
    add_routes(app, database, metrics, settings)
    pages.add_pages(app, database)
    return app


def add_error_handlers(app: FastAPI, database: Database) -> None:
    def database_failed(request: Request, error: Exception) -> Response:
        """Every database error, by its kind (errors.py). Waits in vain for a connection (PoolTimeout) or for a report
        (ReportBusy) are among them."""
        kind = database.kind_of(error)
        # Only the class and the SQLSTATE: the message can hold values or the server's address
        fields = {"error": kind.name, "sqlstate": getattr(error, "sqlstate", None), "error_class": type(error).__name__}
        log.warning("request failed", extra={"fields": fields})
        headers = {"Retry-After": str(kind.retry_after)} if kind.retry_after else None
        if request.url.path.startswith("/shop"):
            return pages.unavailable(request, kind, headers)  # people get a page, not JSON
        return error_answer(kind.status, kind.detail, kind.name, headers)

    def refused(_: Request, error: StarletteHTTPException) -> JSONResponse:
        """The app's own refusals (unknown order, wrong status change, unknown address)."""
        return error_answer(error.status_code, error.detail, kind_for_status(error.status_code), error.headers)

    app.add_exception_handler(psycopg.Error, database_failed)
    app.add_exception_handler(ReportBusy, database_failed)
    app.add_exception_handler(StarletteHTTPException, refused)


def add_routes(app: FastAPI, database: Database, metrics: Metrics, settings: Settings) -> None:
    # Each endpoint borrows a connection inside its function, not as a FastAPI dependency: dependencies run
    # even when the request is invalid, and such a request must not use up the pool.

    # --- Operations ------------------------------------------------------------------------

    @app.get("/health")
    def health(response: Response):
        problem = database.problem()
        if problem is None:
            return {"status": "ok", "version": settings.version}
        response.status_code = 503
        return {"status": "database not available", "error": problem.name, "version": settings.version}

    @app.get("/metrics")
    def get_metrics(request: Request):
        # Only a reader that asks for OpenMetrics, as Alloy does, also gets the trace IDs of the durations
        encode, content_type = choose_encoder(request.headers.get("accept", ""))
        return Response(encode(metrics.registry), media_type=content_type)

    # --- Customers -------------------------------------------------------------------------

    @app.get("/customers")
    def customers_by_email(email: Annotated[str, Query(min_length=3, max_length=320, pattern=NO_ZERO_CHARACTER)]):
        with database.session() as db:
            return db.all(sql.CUSTOMERS_BY_EMAIL, email=email)

    @app.get("/customers/{customer_id}")
    def customer(customer_id: Id):
        with database.session() as db:
            return service.found(db.one(sql.CUSTOMER, customer_id=customer_id), "customer")

    @app.get("/customers/{customer_id}/orders")
    def order_history(customer_id: Id, page: Page = 1, page_size: PageSize = 20):
        with database.session() as db:
            return service.order_history(db, customer_id, page, page_size)

    # --- Orders ----------------------------------------------------------------------------

    @app.get("/orders")
    def orders_by_status(status: OrderStatus, limit: Limit = 50):
        with database.session() as db:
            return db.all(sql.ORDERS_BY_STATUS, status=status, limit=limit)

    @app.get("/orders/{order_id}")
    def order(order_id: Id):
        with database.session() as db:
            result = service.found(db.one(sql.ORDER, order_id=order_id), "order")
            result["lines"] = db.all(sql.ORDER_LINES, order_id=order_id)
            result["payments"] = db.all(sql.ORDER_PAYMENTS, order_id=order_id)
            return result

    @app.post("/orders", status_code=201)
    def place_order(new: NewOrder):
        with database.session() as db:
            return service.place_order(db, new)

    @app.put("/orders/{order_id}/status")
    def change_status(order_id: Id, change: StatusChange):
        with database.session() as db:
            with db.transaction():
                # Locked until the end, so two changes of the same order can't both succeed
                current = service.found(db.one(sql.LOCK_ORDER, order_id=order_id), "order")["status"]
                payment_status = STATUS_CHANGES.get(current, {}).get(change.status)
                if payment_status is None:
                    raise HTTPException(409, f"an order that is {current} can't become {change.status}")
                changed = db.one(sql.SET_ORDER_STATUS, order_id=order_id, status=change.status)
                db.run(sql.SET_PAYMENT_STATUS, order_id=order_id, status=payment_status)
                if change.status in ("cancelled", "returned"):
                    lines = db.all(sql.ORDER_LINES, order_id=order_id)
                    for line in sorted(lines, key=lambda line: line["product_id"]):
                        db.run(sql.RETURN_STOCK, product_id=line["product_id"], quantity=line["quantity"])
            return changed

    # --- Products --------------------------------------------------------------------------

    @app.get("/products")
    def search_products(
        q: Annotated[str, Query(max_length=100, pattern=NO_ZERO_CHARACTER)] = "",
        category_id: CategoryId = None,
        color: Annotated[str | None, Query(max_length=20, pattern=r"^[a-z]+$")] = None,
        page: Page = 1,
        page_size: PageSize = 20,
    ):
        with database.session() as db:
            return service.search_products(db, q, category_id, color, page, page_size)

    @app.get("/products/{product_id}")
    def product(product_id: Id):
        with database.session() as db:
            return service.product(db, product_id)

    @app.post("/products/{product_id}/reviews", status_code=201)
    def add_review(product_id: Id, new: NewReview):
        with database.session() as db:
            return db.one(sql.ADD_REVIEW, product_id=product_id, **new.model_dump())

    # --- Reports ---------------------------------------------------------------------------

    kept = KeptReports([sql.TOP_PRODUCTS, sql.EVENT_COUNTS], metrics, keep=settings.report_keep_seconds)

    def report(response: Response, query: sql.Query, look_up=None, **values) -> list[dict]:
        def calculate() -> list[dict]:
            with database.session() as db:
                return db.all(query, **values)

        rows, age = kept.get(query, values, calculate, look_up)
        response.headers["Age"] = str(int(age))
        return rows

    @app.get("/reports/top-products")
    def top_products(period: Annotated[Period, Depends()], response: Response, limit: Limit = 10):
        def finished_list() -> Answer | None:
            with database.session() as db:
                rows = db.all(sql.TOP_PRODUCTS_LIST, start_day=period.start_day, end_day=period.end_day, limit=limit)
            ages = [row.pop("age") for row in rows]
            return (rows, ages[0]) if rows else None

        return report(response, sql.TOP_PRODUCTS, finished_list, start=period.start, end=period.end, limit=limit)

    @app.get("/reports/daily-sales")
    def daily_sales(period: Annotated[Period, Depends()], category_id: CategoryId = None):
        with database.session() as db:
            return db.all(sql.DAILY_SALES, start=period.start_day, end=period.end_day, category_id=category_id)

    @app.get("/reports/events")
    def event_counts(period: Annotated[Period, Depends()], response: Response):
        return report(response, sql.EVENT_COUNTS, start=period.start, end=period.end)

    # --- Events ----------------------------------------------------------------------------

    @app.post("/events", status_code=201)
    def add_event(new: NewEvent):
        with database.session() as db:
            values = new.model_dump()
            values["payload"] = Jsonb(values["payload"])
            return db.one(sql.ADD_EVENT, **values)
