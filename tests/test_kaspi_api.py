"""Тесты клиента Kaspi Shop API (app/kaspi_api.py) без обращения к сети."""
import datetime as dt
import unittest
from unittest import mock

from app import kaspi_api
from app.kaspi_api import KaspiApi, KaspiApiError, Order, parse_entry, parse_order


def _ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


CREATED = dt.datetime(2026, 12, 20, 14, 30, 15)

ORDER_ITEM = {
    "type": "orders",
    "id": "MTIzNDU2Nzg5",
    "attributes": {
        "code": "512345678",
        "totalPrice": 15990.0,
        "creationDate": _ms(CREATED),
        "state": "KASPI_DELIVERY",
        "status": "ACCEPTED_BY_MERCHANT",
        "deliveryCostForSeller": 1200,
        "customer": {"firstName": "Иван"},
    },
    "relationships": {"entries": {"links": {"related": "/orders/MTIzNDU2Nzg5/entries"}}},
}


class ParseOrderTest(unittest.TestCase):
    def test_full_order(self):
        o = parse_order(ORDER_ITEM)
        self.assertEqual(o.id, "MTIzNDU2Nzg5")
        self.assertEqual(o.code, "512345678")
        self.assertEqual(o.created, CREATED)
        self.assertEqual(o.state, "KASPI_DELIVERY")
        self.assertEqual(o.status, "ACCEPTED_BY_MERCHANT")
        self.assertEqual(o.total, 15990.0)
        self.assertEqual(o.delivery_cost, 1200.0)
        self.assertIsInstance(o.delivery_cost, float)
        self.assertEqual(o.lines, [])
        self.assertFalse(o.cancelled)

    def test_missing_optional_fields(self):
        item = {"id": 42, "attributes": {"code": 777, "creationDate": _ms(CREATED)}}
        o = parse_order(item)
        self.assertEqual(o.id, "42")
        self.assertEqual(o.code, "777")
        self.assertEqual(o.state, "")
        self.assertEqual(o.status, "")
        self.assertEqual(o.total, 0.0)
        self.assertEqual(o.delivery_cost, 0.0)

    def test_null_values(self):
        item = {"id": "x", "attributes": {"totalPrice": None, "deliveryCostForSeller": None,
                                          "creationDate": _ms(CREATED)}}
        o = parse_order(item)
        self.assertEqual(o.total, 0.0)
        self.assertEqual(o.delivery_cost, 0.0)

    def test_no_attributes(self):
        o = parse_order({"id": "x"})
        self.assertEqual(o.code, "")
        self.assertEqual(o.created, dt.datetime.fromtimestamp(0))


class ParseEntryTest(unittest.TestCase):
    def test_offer_code_present(self):
        item = {
            "type": "orderentries",
            "id": "e1",
            "attributes": {
                "quantity": 2,
                "basePrice": 5000,
                "totalPrice": 10000,
                "offer": {"code": "ART-001", "name": "Чехол для телефона"},
            },
            "relationships": {"product": {"data": {"type": "masterproducts", "id": "999"}}},
        }
        line = parse_entry(item, {("masterproducts", "999"): {"attributes": {"code": "OTHER"}}})
        self.assertEqual(line.sku, "ART-001")
        self.assertEqual(line.name, "Чехол для телефона")
        self.assertEqual(line.quantity, 2)
        self.assertEqual(line.price, 5000.0)

    def test_sku_from_included_product(self):
        item = {
            "id": "e2",
            "attributes": {"quantity": 1, "basePrice": 3500},
            "relationships": {"product": {"data": {"type": "masterproducts", "id": "123456"}}},
        }
        included = {("masterproducts", "123456"): {
            "type": "masterproducts", "id": "123456",
            "attributes": {"code": "SKU-777", "name": "Зарядка USB-C"},
        }}
        line = parse_entry(item, included)
        self.assertEqual(line.sku, "SKU-777")
        self.assertEqual(line.name, "Зарядка USB-C")
        self.assertEqual(line.price, 3500.0)

    def test_sku_falls_back_to_product_id(self):
        item = {
            "id": "e3",
            "attributes": {"quantity": 1, "basePrice": 100},
            "relationships": {"product": {"data": {"type": "masterproducts", "id": "555"}}},
        }
        line = parse_entry(item, {})
        self.assertEqual(line.sku, "555")
        self.assertEqual(line.name, "")

    def test_offer_name_kept_when_sku_from_product(self):
        item = {
            "id": "e4",
            "attributes": {"quantity": 1, "basePrice": 100, "offer": {"name": "Имя из offer"}},
            "relationships": {"product": {"data": {"type": "masterproducts", "id": "1"}}},
        }
        included = {("masterproducts", "1"): {"attributes": {"code": "C1", "name": "Имя из product"}}}
        line = parse_entry(item, included)
        self.assertEqual(line.sku, "C1")
        self.assertEqual(line.name, "Имя из offer")

    def test_price_from_total_when_base_missing(self):
        item = {"id": "e5", "attributes": {"quantity": 3, "totalPrice": 9000,
                                           "offer": {"code": "A"}}}
        line = parse_entry(item, {})
        self.assertEqual(line.quantity, 3)
        self.assertEqual(line.price, 3000.0)

    def test_zero_quantity_no_division(self):
        item = {"id": "e6", "attributes": {"totalPrice": 9000, "offer": {"code": "A"}}}
        line = parse_entry(item, {})
        self.assertEqual(line.quantity, 0)
        self.assertEqual(line.price, 0.0)

    def test_no_sku_at_all(self):
        line = parse_entry({"id": "e7", "attributes": {"quantity": 1}}, {})
        self.assertEqual(line.sku, "")


class OrderCancelledTest(unittest.TestCase):
    def _order(self, status):
        return Order(id="1", code="1", created=CREATED, state="ARCHIVE", status=status,
                     total=0, delivery_cost=0)

    def test_cancelled_statuses(self):
        for s in ("CANCELLED", "RETURNED", "CANCELLING",
                  "KASPI_DELIVERY_RETURN_REQUESTED", "RETURN_ACCEPTED_BY_MERCHANT"):
            with self.subTest(status=s):
                self.assertTrue(self._order(s).cancelled)

    def test_not_cancelled(self):
        for s in ("COMPLETED", "ACCEPTED_BY_MERCHANT", "APPROVED_BY_BANK", ""):
            with self.subTest(status=s):
                self.assertFalse(self._order(s).cancelled)


def _order_item(oid, created, state, status="COMPLETED"):
    return {"type": "orders", "id": oid,
            "attributes": {"code": "c" + oid, "creationDate": _ms(created),
                           "state": state, "status": status, "totalPrice": 1000}}


class RecentOrdersTest(unittest.IsolatedAsyncioTestCase):
    async def test_pagination_dedupe_sort_and_params(self):
        until = dt.datetime(2026, 12, 24, 12, 0, 0)
        since = until - dt.timedelta(days=30)  # должно обрезаться до 14 дней
        t = lambda h: until - dt.timedelta(hours=h)  # noqa: E731

        pages = {
            ("NEW", "0"): {"data": [_order_item("A", t(5), "NEW")], "meta": {"pageCount": 2}},
            ("NEW", "1"): {"data": [_order_item("B", t(50), "NEW")], "meta": {"pageCount": 2}},
            # Заказ A повторяется в другом состоянии — должен остаться один, из последнего ответа.
            ("ARCHIVE", "0"): {"data": [_order_item("A", t(5), "ARCHIVE", "CANCELLED"),
                                        _order_item("C", t(1), "ARCHIVE")],
                               "meta": {"pageCount": 1}},
        }
        calls = []

        async def fake_get(self_, session, path, params=None):
            calls.append((path, dict(params)))
            return pages.get((params["filter[orders][state]"], params["page[number]"]),
                             {"data": [], "meta": {"pageCount": 0}})

        with mock.patch.object(KaspiApi, "_get", fake_get):
            orders = await KaspiApi("token").recent_orders(since, until)

        self.assertEqual([o.id for o in orders], ["B", "A", "C"])  # по возрастанию created
        a = next(o for o in orders if o.id == "A")
        self.assertEqual(a.state, "ARCHIVE")
        self.assertTrue(a.cancelled)

        # Все запросы — к /orders, по одному на страницу, все состояния опрошены.
        self.assertTrue(all(p == "/orders" for p, _ in calls))
        states = [prm["filter[orders][state]"] for _, prm in calls]
        self.assertEqual(states.count("NEW"), 2)
        for s in kaspi_api.STATES:
            self.assertIn(s, states)
        self.assertEqual(len(calls), len(kaspi_api.STATES) + 1)

        new_calls = [prm for _, prm in calls if prm["filter[orders][state]"] == "NEW"]
        self.assertEqual([c["page[number]"] for c in new_calls], ["0", "1"])

        clamped = until - dt.timedelta(days=14)
        for _, prm in calls:
            self.assertEqual(prm["page[size]"], "100")
            self.assertEqual(prm["filter[orders][creationDate][$ge]"], str(_ms(clamped)))
            self.assertEqual(prm["filter[orders][creationDate][$le]"], str(_ms(until)))

    async def test_since_within_window_not_clamped(self):
        until = dt.datetime(2026, 12, 24, 12, 0, 0)
        since = until - dt.timedelta(days=3)
        seen = []

        async def fake_get(self_, session, path, params=None):
            seen.append(params["filter[orders][creationDate][$ge]"])
            return {"data": []}

        with mock.patch.object(KaspiApi, "_get", fake_get):
            self.assertEqual(await KaspiApi("token").recent_orders(since, until), [])
        self.assertEqual(set(seen), {str(_ms(since))})


class _FakeResp:
    def __init__(self, status, text="", payload=None):
        self.status = status
        self._text = text
        self._payload = payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def text(self):
        return self._text

    async def json(self, content_type=None):
        return self._payload


class _FakeSession:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, params, headers))
        return self.resp


class GetErrorsTest(unittest.IsolatedAsyncioTestCase):
    async def test_401_raises_russian_message(self):
        session = _FakeSession(_FakeResp(401))
        with self.assertRaises(KaspiApiError) as cm:
            await KaspiApi("bad-token")._get(session, "/orders", {"x": "1"})
        msg = str(cm.exception)
        self.assertIn("401", msg)
        self.assertIn("токен", msg)
        self.assertIn("KASPI_API_TOKEN", msg)

    async def test_other_error_includes_status_and_body(self):
        session = _FakeSession(_FakeResp(500, text="Internal error " * 50))
        with self.assertRaises(KaspiApiError) as cm:
            await KaspiApi("t")._get(session, "/orders")
        msg = str(cm.exception)
        self.assertIn("500", msg)
        self.assertIn("/orders", msg)
        self.assertLess(len(msg), 400)  # тело ответа обрезается

    async def test_success_sends_headers(self):
        session = _FakeSession(_FakeResp(200, payload={"data": []}))
        data = await KaspiApi("secret")._get(session, "/orders", {"a": "b"})
        self.assertEqual(data, {"data": []})
        url, params, headers = session.calls[0]
        self.assertEqual(url, kaspi_api.BASE_URL + "/orders")
        self.assertEqual(params, {"a": "b"})
        self.assertEqual(headers["X-Auth-Token"], "secret")
        self.assertEqual(headers["Accept"], kaspi_api.JSONAPI)


if __name__ == "__main__":
    unittest.main()
