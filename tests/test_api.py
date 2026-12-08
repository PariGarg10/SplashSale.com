"""The HTTP layer: every error answer has the same shape, {"error": ..., "message": ...}."""
import pytest
from fastapi.testclient import TestClient

from app.main import app

from .conftest import seed

pytestmark = pytest.mark.usefixtures("clean")
client = TestClient(app)   # no `with`: the background workers stay off


def _stock():
    seed(nodes=[("W1", "warehouse", 10, 0)], skus=[("A", 1000)], stock=[("A", "W1", 2, 0, 1)])


def test_body_without_lines_is_invalid_request_not_fastapi_detail():
    r = client.post("/reservations", json={"ship_to": {"x_km": 0, "y_km": 0}},
                    headers={"Idempotency-Key": "k1"})
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "INVALID_REQUEST"
    assert "lines" in body["message"]
    assert body["fields"][0]["field"] == "lines"
    assert "detail" not in body


def test_bad_quantity_names_the_field():
    r = client.post("/checkout", json={"lines": [{"sku": "A", "qty": 0}]},
                    headers={"Idempotency-Key": "k2"})
    assert r.status_code == 422
    assert r.json()["fields"][0]["field"] == "lines.0.qty"


def test_preview_with_no_stock_has_a_message():
    _stock()
    r = client.post("/allocation/preview", json={"lines": [{"sku": "A", "qty": 5}]})
    assert r.status_code == 409
    assert r.json() == {"error": "OUT_OF_STOCK", "message": "not enough stock for A", "sku": "A"}


def test_unknown_order_is_not_found_with_a_message():
    r = client.get("/orders/00000000-0000-0000-0000-000000000000")
    assert r.status_code == 404
    assert r.json()["error"] == "NOT_FOUND" and r.json()["message"]
