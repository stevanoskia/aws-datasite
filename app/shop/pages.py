"""Four pages for people, from the same statements as the API. Each page shows what it cost the database.

/shop                      search products
/shop/products/{id}        a product and its newest reviews
/shop/order                place an order
/shop/history              a customer's orders
"""

import time
from pathlib import Path
from typing import Annotated

import psycopg
from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from . import service
from .database import Database
from .errors import Kind
from .models import NO_ZERO_CHARACTER, Id, NewOrder, Page
from .observe import add_step, current_request, error_answer

HERE = Path(__file__).parent
PAGE_SIZE = 20
PAGE_SIZES = (20, 50, 100)
COLORS = ("black", "white", "grey", "blue", "red", "teal")
# A form sends an empty box as an empty value: these accept it as "not given" ("" -> None)
OptionalNumber = Annotated[str, Query(max_length=9, pattern=r"^\d*$")]  # 9 digits: always fits an integer column
OptionalBigNumber = Annotated[str, Query(max_length=18, pattern=r"^\d*$")]  # 18 digits: always fits a bigint column
PageSize = Annotated[int, Query(ge=1, le=max(PAGE_SIZES))]
PAYMENT_METHODS = ["card", "paypal", "bank_transfer", "gift_card"]
FIELD_NAMES = {"customer_id": "customer number", "payment_method": "payment", "lines": "product number and quantity (1 to 100)"}

templates = Jinja2Templates(directory=HERE / "templates")  # escapes every value: names and reviews are not trusted
templates.env.globals["cost"] = current_request.get  # read while the page is drawn, after its statements ran


def from_this_site(request: Request) -> bool:
    """A form sent by another web page in the same browser must not place orders (cross-site request forgery)."""
    if request.headers.get("sec-fetch-site", "same-origin") not in ("same-origin", "none"):
        return False
    origin = request.headers.get("origin")
    return origin is None or origin == f"{request.url.scheme}://{request.headers.get('host')}"


def number(text: str) -> int | None:
    return int(text) if text else None


def pages_of(rows: list[dict], page_size: int) -> tuple[list[dict], bool]:
    """The rows of this page, and whether another page follows (the query read one row more than a page)."""
    return rows[:page_size], len(rows) > page_size


def draw(request: Request, name: str, values: dict, **answer) -> HTMLResponse:
    started = time.perf_counter()
    drawn = templates.TemplateResponse(request, name, values, **answer)
    add_step("make the page", started)
    return drawn


def unavailable(request: Request, kind: Kind, headers: dict | None) -> HTMLResponse:
    """A page that failed in the database: what happened, in words. A page that was only read loads itself again after
    Retry-After; a sent form is never sent again by itself (it could place an order twice)."""
    stats = current_request.get()
    if stats:
        stats.error = kind.name
    values = {"kind": kind, "refresh": kind.retry_after if request.method == "GET" else None, "sent": request.method == "POST"}
    return draw(request, "unavailable.html", values, status_code=kind.status, headers=headers)


def add_pages(app: FastAPI, database: Database) -> None:
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    def page(request: Request, name: str, status: int = 200, **values) -> HTMLResponse:
        return draw(request, name, values, status_code=status)

    def problem(request: Request, error: HTTPException) -> HTMLResponse:
        return page(request, "problem.html", error.status_code, message=error.detail)

    @app.exception_handler(RequestValidationError)
    async def wrong_address(request: Request, error: RequestValidationError):
        """A page with a wrong address gets a page that says so; the API keeps its JSON answer."""
        if not request.url.path.startswith("/shop"):
            return error_answer(422, jsonable_encoder(error.errors()), "invalid_request")
        fields = sorted({str(problem["loc"][-1]) for problem in error.errors()})
        return page(request, "problem.html", 400, message="this address has a wrong value: " + ", ".join(fields))

    @app.get("/", include_in_schema=False)
    def home():
        return RedirectResponse("/shop", status_code=303)

    @app.get("/shop", response_class=HTMLResponse, include_in_schema=False)
    def search(
        request: Request,
        q: Annotated[str, Query(max_length=100, pattern=NO_ZERO_CHARACTER)] = "",
        category_id: OptionalNumber = "",
        color: Annotated[str, Query(max_length=20, pattern=r"^[a-z]*$")] = "",
        page_number: Annotated[Page, Query(alias="page")] = 1,
        size: PageSize = PAGE_SIZE,
    ):
        category = number(category_id)
        with database.session() as db:
            departments = service.categories(db)
            rows = service.search_products(db, q, category, color or None, page_number, size, look_ahead=1)
        products, more = pages_of(rows, size)
        # The search as it is now, for the links; empty values are left out
        search = {name: value for name, value in {"q": q, "color": color, "category_id": category, "size": size}.items() if value}
        if size == PAGE_SIZE:
            del search["size"]
        names = {category["id"]: category["name"] for department in departments for category in department["categories"]}
        return page(
            request,
            "search.html",
            products=products,
            search=search,
            q=q,
            color=color,
            category_id=category,
            departments=departments,
            category_names=names,
            colors=COLORS,
            sizes=PAGE_SIZES,
            size=size,
            page=page_number,
            more=more,
        )

    @app.get("/shop/products/{product_id}", response_class=HTMLResponse, include_in_schema=False)
    def product(request: Request, product_id: Id):
        try:
            with database.session() as db:
                found = service.product(db, product_id)
        except HTTPException as error:
            return problem(request, error)
        return page(request, "product.html", product=found)

    @app.get("/shop/order", response_class=HTMLResponse, include_in_schema=False)
    def order_form(request: Request, product_id: Annotated[int | None, Query(ge=1)] = None):
        return page(request, "order.html", form={"product_id": product_id or "", "quantity": 1}, methods=PAYMENT_METHODS)

    @app.post("/shop/order", response_class=HTMLResponse, include_in_schema=False)
    def place_order(
        request: Request,
        customer_id: Annotated[str, Form()] = "",
        product_id: Annotated[str, Form()] = "",
        quantity: Annotated[str, Form()] = "",
        payment_method: Annotated[str, Form()] = "",
    ):
        form = {"customer_id": customer_id, "product_id": product_id, "quantity": quantity, "payment_method": payment_method}

        def again(status: int, message: str) -> HTMLResponse:
            return page(request, "order.html", status, form=form, methods=PAYMENT_METHODS, message=message)

        if not from_this_site(request):
            return again(403, "refused: this form was sent by another web site")
        try:
            new = NewOrder(
                customer_id=customer_id, payment_method=payment_method, lines=[{"product_id": product_id, "quantity": quantity}]
            )
        except ValidationError as error:
            fields = sorted({FIELD_NAMES.get(str(problem["loc"][0]), "the form") for problem in error.errors()})
            return again(422, "please check: " + ", ".join(fields))
        try:
            with database.session() as db:
                placed = service.place_order(db, new)
        except HTTPException as error:
            return again(error.status_code, error.detail)
        except psycopg.errors.ForeignKeyViolation:
            return again(404, "unknown customer")
        # A new page, so that reloading it can't place the order twice
        return RedirectResponse(f"/shop/history?customer_id={new.customer_id}&placed={placed['id']}", status_code=303)

    @app.get("/shop/history", response_class=HTMLResponse, include_in_schema=False)
    def history(
        request: Request,
        customer_id: OptionalBigNumber = "",
        page_number: Annotated[Page, Query(alias="page")] = 1,
        placed: Annotated[int | None, Query(ge=1)] = None,
    ):
        customer = number(customer_id)
        if customer is None:
            return page(request, "history.html", orders=None, customer_id="", page=1, placed=None)
        try:
            with database.session() as db:
                rows = service.order_history(db, customer, page_number, PAGE_SIZE, look_ahead=1)
        except HTTPException as error:
            return problem(request, error)
        orders, more = pages_of(rows, PAGE_SIZE)
        return page(
            request,
            "history.html",
            orders=orders,
            customer_id=customer,
            search={"customer_id": customer},
            size=PAGE_SIZE,
            page=page_number,
            more=more,
            placed=placed,
        )
