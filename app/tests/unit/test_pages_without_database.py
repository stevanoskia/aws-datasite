"""The search and history pages with a stand-in database: what a form sends, which rows are asked for, which page links are drawn.
The real pages, service and templates run; only the statements are answered by the stand-in."""

import re
import socket
from contextlib import nullcontext
from datetime import datetime
from html import unescape
from urllib.parse import parse_qs, urlsplit

import pytest

from shop import sql
from shop.database import Database
from shop.settings import Settings

COLORS = ["black", "white", "grey", "blue", "red", "teal"]


class StandIn:
    """Answers the statements of the two pages from a list of products; remembers what it was asked."""

    def __init__(self) -> None:
        self.products = [
            {"id": n, "sku": f"SKU-{n}", "name": f"Lamp {n}", "price": 1.0, "category_id": 11 + n % 2, "average_rating": None,
             "review_count": 0, "attributes": {"color": COLORS[n % 6]}}
            for n in range(1, 46)
        ]  # fmt: skip
        self.asked: list[tuple[str, dict]] = []

    def all(self, query: sql.Query, **values) -> list[dict]:
        self.asked.append((query.name, values))
        if query is sql.CATEGORIES:
            return [{"id": 1, "parent_id": None, "name": "Department 1"}] + [
                {"id": n, "parent_id": 1, "name": f"Category {n}"} for n in (11, 12)
            ]
        if query is sql.PRODUCT_SEARCH:
            color = values["attributes"].obj["color"] if values["attributes"] else None
            found = [
                p for p in self.products
                if values["category_id"] in (None, p["category_id"]) and color in (None, p["attributes"]["color"])
            ]  # fmt: skip
            return found[values["offset"] : values["offset"] + values["limit"]]
        if query is sql.ORDER_HISTORY:
            orders = [{"id": n, "status": "delivered", "total": 1.0, "created_at": datetime(2026, 1, 1)} for n in range(30)]
            return orders[values["offset"] : values["offset"] + values["limit"]]
        raise AssertionError(f"unexpected statement {query.name}")

    def one(self, query: sql.Query, **values) -> dict | None:
        self.asked.append((query.name, values))
        return {"id": values["customer_id"]}

    def search(self) -> dict:
        (values,) = [values for name, values in self.asked if name == "product_search"]
        return values


@pytest.fixture(scope="module")
def client(run_app, tmp_path_factory):
    """An app whose database can't be reached; each test gives it a stand-in."""
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    password_file = tmp_path_factory.mktemp("secret") / "password"
    password_file.write_text("unused")
    return run_app(Settings(db_host="127.0.0.1", db_port=port, db_password_file=password_file, pool_timeout=0.5))


@pytest.fixture
def stand_in(client, monkeypatch):
    fake = StandIn()
    monkeypatch.setattr(Database, "session", lambda self, timeout=None: nullcontext(fake))
    return fake


def links(html: str) -> dict[str, dict[str, list[str]]]:
    """The pager's links by their text: next, previous and the page numbers."""
    pager = re.search(r'<nav class="pager".*?</nav>', html, re.S).group(0)
    return {
        text.strip(): parse_qs(urlsplit(unescape(href)).query)
        for href, text in re.findall(r'<a href="([^"]*)"[^>]*>([^<]+)</a>', pager)
    }


def shown(html: str) -> list[int]:
    return [int(n) for n in re.findall(r'href="/shop/products/(\d+)"', html)]


def test_empty_boxes_of_the_form_are_no_filter(client, stand_in):
    """The browser sends every box, empty ones too: that must search, not answer with an error."""
    answer = client.get("/shop", params={"q": "", "color": "", "category_id": "", "page": "2"})
    assert answer.status_code == 200, answer.text[:300]
    search = stand_in.search()
    assert (search["category_id"], search["attributes"], search["offset"]) == (None, None, 20)


def test_the_chosen_color_and_category_are_searched_for(client, stand_in):
    html = client.get("/shop", params={"color": "red", "category_id": "11"}).text
    search = stand_in.search()
    assert (search["attributes"].obj, search["category_id"]) == ({"color": "red"}, 11)
    assert shown(html) and all(stand_in.products[n - 1]["attributes"]["color"] == "red" for n in shown(html))
    assert re.search(r'<option value="red" selected>', html) and re.search(r'<option value="11" selected>', html)


def test_pages_follow_each_other_and_keep_the_search(client, stand_in):
    for product in stand_in.products:
        product["category_id"], product["attributes"] = 11, {"color": "red"}
    stand_in.products[0]["attributes"] = {"color": "blue"}  # not part of the search
    first = client.get("/shop", params={"q": "lamp", "color": "red", "category_id": "11"}).text
    assert shown(first) == list(range(2, 22))
    following = links(first)["next →"]
    assert following == {"q": ["lamp"], "color": ["red"], "category_id": ["11"], "page": ["2"]}
    second = client.get("/shop", params={k: v[0] for k, v in following.items()}).text
    assert shown(second) == list(range(22, 42))
    assert links(second)["← previous"] == {"q": ["lamp"], "color": ["red"], "category_id": ["11"], "page": ["1"]}
    assert links(client.get("/shop", params={"q": "lamp", "color": ""}).text)["next →"] == {"q": ["lamp"], "page": ["2"]}


def test_the_last_page_has_no_next_link(client, stand_in):
    last = client.get("/shop", params={"page": 3}).text
    assert shown(last) == list(range(41, 46))
    assert "next →" not in links(last) and "rows 41–45" in last


def test_a_page_with_exactly_the_last_rows_has_no_next_link(client, stand_in):
    stand_in.products = stand_in.products[:40]
    html = client.get("/shop", params={"page": 2}).text
    assert len(shown(html)) == 20 and "next →" not in links(html)


def test_rows_per_page_is_kept_in_the_links(client, stand_in):
    stand_in.products = [{**stand_in.products[0], "id": n} for n in range(1, 121)]
    html = client.get("/shop", params={"size": 50, "color": ""}).text
    assert (stand_in.search()["limit"], len(shown(html))) == (51, 50)  # one row more, to know whether a page follows
    assert links(html)["next →"] == {"size": ["50"], "page": ["2"]}
    html = client.get("/shop", params={"size": 20}).text  # the usual size is left out of the links
    assert links(html)["next →"] == {"page": ["2"]}


@pytest.mark.parametrize(
    "address", ["/shop?page=0", "/shop?page=abc", "/shop?category_id=abc", "/shop?size=1000", "/shop/history?customer_id=x"]
)
def test_a_wrong_page_address_gets_a_page_not_json(client, stand_in, address):
    answer = client.get(address)
    assert answer.status_code == 400 and answer.headers["content-type"].startswith("text/html")
    assert "wrong value" in answer.text and "<footer>" in answer.text


def test_the_api_still_answers_a_wrong_address_with_json(client, stand_in):
    answer = client.get("/products", params={"category_id": "abc"})
    assert answer.status_code == 422 and answer.json()["detail"][0]["loc"] == ["query", "category_id"]


def test_history_with_an_empty_box_shows_the_form(client, stand_in):
    answer = client.get("/shop/history", params={"customer_id": ""})
    assert answer.status_code == 200 and stand_in.asked == []


def test_history_pages_follow_each_other(client, stand_in):
    first = client.get("/shop/history", params={"customer_id": 7}).text
    assert links(first)["next →"] == {"customer_id": ["7"], "page": ["2"]}
    second = client.get("/shop/history", params={"customer_id": 7, "page": 2}).text
    assert "next →" not in links(second) and "rows 21–30" in second
