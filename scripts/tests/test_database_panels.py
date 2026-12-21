"""The check that asks Grafana for the panels reading the database (scripts/ci_check_database_panels.py), with made-up answers.
It runs for real in the loadgen workflow. What would hurt: a check that is always satisfied."""

import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import ci_check_database_panels as check  # noqa: E402

GOOD = {
    "Size and use of each index": [
        {"Index": check.USED, "Scans": 20, "Since the last reset": 13, "Days counted": 2, "Purpose": "used"},
        {"Index": check.UNUSED, "Scans": 0, "Since the last reset": 0, "Days counted": 1, "Purpose": "never used"},
        {"Index": "orders_pkey", "Scans": 0, "Since the last reset": 0, "Days counted": 1, "Purpose": "primary key"},
    ],
    "Growth of each table and index": [{"Name": "orders", "Kind": "table", "Size": 401000, "Growth": 400000, "Growth per day": 200000.1}],
    "Heaviest statements": [
        {"Statement": "order_history", "Pages per call": 14.5},
        {"Statement": "product_search", "Pages per call": 90},
        {"Statement": "SELECT 1", "Pages per call": 0},
    ],
    "Who uses the database": [{"Login": "shop_app", "Share of the time": 0.9}, {"Login": "shop_monitor", "Share of the time": 0.1}],
    "Upkeep of each table": [
        {"Table": "orders", "Rows": 5000, "VACUUM starts at": 2000},
        {"Table": "products", "Rows": 200, "VACUUM starts at": 90},
    ],
}


def answers(tables: dict[str, list[dict]]) -> dict[str, dict[str, list]]:
    """As Grafana sends them: the values of each column."""
    return {title: {name: [row[name] for row in table] for name in table[0]} for title, table in tables.items()}


def test_right_figures_pass():
    assert check.wrong_figures(answers(GOOD)) == []


@pytest.mark.parametrize(
    "title, number, column, value",
    [
        ("Size and use of each index", 0, "Scans", 25),  # both snapshots of the earlier day added up
        ("Size and use of each index", 0, "Scans", 13),  # the earlier day left out
        ("Size and use of each index", 0, "Days counted", 3),
        ("Size and use of each index", 0, "Purpose", "never used"),
        ("Size and use of each index", 1, "Purpose", "used"),
        ("Size and use of each index", 2, "Purpose", "never used"),  # somebody would drop a primary key
        ("Growth of each table and index", 0, "Growth", 0),
        ("Growth of each table and index", 0, "Growth per day", 400000),
        ("Heaviest statements", 0, "Statement", "select id, status, total from shop.orders"),  # the name got lost
        ("Heaviest statements", 0, "Pages per call", 0),
        ("Who uses the database", 1, "Login", "postgres"),
        ("Who uses the database", 0, "Share of the time", 1),
        ("Upkeep of each table", 0, "Rows", 0),
        ("Upkeep of each table", 0, "VACUUM starts at", 1050),  # the server's setting, although the table has its own
        ("Upkeep of each table", 1, "VACUUM starts at", 2000),  # the limit of the orders for every table
    ],
)
def test_a_wrong_figure_is_named(title, number, column, value):
    tables = copy.deepcopy(GOOD)
    tables[title][number][column] = value
    if (title, column) == ("Growth of each table and index", "Growth"):
        tables[title][number]["Size"] = 1000  # nothing grew: must not divide by zero either
    assert len(check.wrong_figures(answers(tables))) >= 1


def test_a_panel_without_an_answer_is_named():
    panel = {"title": "Sizes", "fieldConfig": {"overrides": [{"matcher": {"id": "byName", "options": "Size"}}]}}
    assert check.problems_of(panel, {"Size": [1]}) == []
    assert "permission denied" in check.problems_of(panel, "permission denied for table orders")[0]
    assert "no rows" in check.problems_of(panel, {})[0] and "no rows" in check.problems_of(panel, {"Size": []})[0]
    assert "'Size'" in check.problems_of(panel, {"size": [1]})[0]


def test_every_table_with_figures_to_check_exists():
    assert set(GOOD) <= {panel["title"] for panel in check.panels()}
