"""Тесты логики переноса заказов Kaspi в журнал (без сети и без Google Таблицы).

Запуск: .venv\\Scripts\\python -m unittest discover -s tests
"""
import asyncio
import datetime as dt
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.kaspi_api import Order, OrderLine  # noqa: E402
from app.kaspi_sync import (  # noqa: E402
    KaspiSync, parse_snapshot, plan_sync, select_new_orders,
)

SINCE = dt.datetime(2026, 12, 20, 0, 0)
FORMULA_LETTERS = set("EFHILMNQS")

JOURNAL_HEAD = ["Дата", "Тип", "Канал", "ID", "E", "F", "Кол-во, шт", "H", "I",
                "Скидка за шт, ₸", "Своя цена за шт, ₸", "L", "M", "N",
                "Комиссия Kaspi, ₸", "Доставка Kaspi, ₸", "Q", "Комментарий", "S",
                "Номер заказа Kaspi"]


def jrow(date="", typ="", art="", comment="", code=""):
    r = [""] * 20
    r[0], r[1], r[3], r[17], r[19] = date, typ, art, comment, code
    r[4] = "формула"  # значения из ARRAYFORMULA не должны влиять на свободную строку
    return r


GOODS = [
    ["ID", "Артикул", "Название"],
    ["c28", "K-28", "Кроссовки"],
    ["c30", "K-30a, K-30b", "Кеды"],
    ["c31", "", "Сапоги"],
]
STOCK = [
    ["ID", "Название", "Остаток всего, шт"],
    ["c28", "Кроссовки", 3],
    ["c30", "Кеды", 1],
    ["c31", "Сапоги", 0],
]


def snapshot(journal=None, settings=None, row_count=1000):
    rows = [JOURNAL_HEAD] + (journal or [])
    # Хвост из строк, где есть только значения формул.
    rows += [jrow() for _ in range(3)]
    return parse_snapshot(rows, GOODS, STOCK, settings if settings is not None else [[1500], [""], ["Да"]],
                          row_count)


def order(code, lines=(), created=None, status="APPROVED_BY_BANK", delivery=0.0):
    return Order(id="id" + code, code=code, created=created or dt.datetime(2026, 12, 22, 10, 0),
                 state="NEW", status=status, total=0.0, delivery_cost=delivery,
                 lines=[OrderLine(*l) for l in lines])


def cells(plan):
    out = {}
    for w in plan.writes:
        assert len(w["values"]) == 1 and len(w["values"][0]) == 1
        out[w["range"]] = w["values"][0][0]
    return out


class PlanTests(unittest.TestCase):
    def test_new_order_columns(self):
        snap = snapshot([jrow("01.12.2026", "Приход", "c28")])
        self.assertEqual(snap.next_row, 3)
        o = order("555", [("K-28", "Кроссы Kaspi", 2, 25000.0), ("K-30a", "Кеды Kaspi", 1, 9990.5)],
                  delivery=1200)
        plan = plan_sync(snap, [o], SINCE)
        c = cells(plan)
        self.assertEqual(c["A3"], "22.12.2026")
        self.assertEqual(c["B3"], "Продажа")
        self.assertEqual(c["C3"], "Kaspi")
        self.assertEqual(c["D3"], "c28")
        self.assertEqual(c["G3"], 2)
        self.assertEqual(c["K3"], 25000)
        # Комиссию считает формула таблицы: бот в столбец O не пишет.
        self.assertNotIn("O3", c)
        self.assertEqual(c["P3"], 1200)
        self.assertEqual(c["R3"], "Kaspi: Кроссы Kaspi")
        self.assertEqual(c["T3"], "555")
        self.assertIsInstance(c["T3"], str)
        # Вторая строка: доставка только на первой строке заказа.
        self.assertEqual(c["D4"], "c30")
        self.assertEqual(c["K4"], 9990.5)
        self.assertNotIn("O4", c)
        self.assertNotIn("P4", c)
        self.assertEqual(plan.last_row, 4)
        self.assertEqual(len(plan.new_orders), 1)
        self.assertEqual(plan.new_orders[0].lines[1].name, "Кеды")

    def test_never_writes_formula_columns(self):
        snap = snapshot([jrow("01.12.2026", "Продажа", "c28", "x", "100")])
        orders = [order("100", status="CANCELLED"),
                  order("101", [("K-28", "a", 1, 10.0), ("K-30b", "b", 1, 20.0)], delivery=500)]
        plan = plan_sync(snap, orders, SINCE)
        self.assertTrue(plan.writes)
        for w in plan.writes:
            letter = re.match(r"[A-Z]+", w["range"]).group()
            self.assertNotIn(letter, FORMULA_LETTERS, w)
            self.assertNotIn("J", letter)

    def test_dedupe_by_code(self):
        snap = snapshot([jrow("21.12.2026", "Продажа", "c28", "", "777")])
        o = order("777", [("K-28", "a", 1, 10.0)])
        self.assertEqual(select_new_orders(snap, [o], SINCE), [])
        plan = plan_sync(snap, [o], SINCE)
        self.assertEqual(plan.writes, [])
        self.assertEqual(plan.new_orders, [])

    def test_cancellation_flips_sale(self):
        snap = snapshot([
            jrow("21.12.2026", "Продажа", "c28", "Kaspi: a", "888"),
            jrow("21.12.2026", "Продажа", "c30", "", "888"),
            jrow("21.12.2026", "Отмена", "c31", "", "999"),
        ])
        plan = plan_sync(snap, [order("888", status="CANCELLED"), order("999", status="RETURNED")], SINCE)
        c = cells(plan)
        self.assertEqual(c["B2"], "Отмена")
        self.assertEqual(c["B3"], "Отмена")
        self.assertEqual(c["R2"], "Kaspi: a · отменён в Kaspi (CANCELLED)")
        self.assertEqual(c["R3"], "отменён в Kaspi (CANCELLED)")
        self.assertNotIn("B4", c)
        self.assertEqual([(n.order_code, n.rows) for n in plan.cancelled], [("888", 2)])

    def test_cancelled_new_order_not_recorded(self):
        snap = snapshot()
        o = order("1", [("K-28", "a", 1, 10.0)], status="CANCELLED")
        self.assertEqual(select_new_orders(snap, [o], SINCE), [])
        self.assertEqual(plan_sync(snap, [o], SINCE).writes, [])

    def test_unmapped_holds_whole_order(self):
        snap = snapshot()
        o = order("42", [("K-28", "a", 1, 10.0), ("UNKNOWN", "b", 1, 20.0)])
        plan = plan_sync(snap, [o], SINCE)
        self.assertEqual(plan.writes, [])
        self.assertEqual(plan.new_orders, [])
        self.assertEqual(len(plan.unmapped), 1)
        self.assertEqual(plan.unmapped[0].line.sku, "UNKNOWN")
        self.assertEqual(plan.last_row, snap.next_row - 1)

    def test_shortage_across_two_orders(self):
        snap = snapshot()
        o1 = order("1", [("K-28", "a", 2, 10.0)], created=dt.datetime(2026, 12, 22, 9))
        o2 = order("2", [("K-28", "a", 2, 10.0)], created=dt.datetime(2026, 12, 22, 11))
        # Передаём в обратном порядке — обработка всё равно от старых к новым.
        plan = plan_sync(snap, [o2, o1], SINCE)
        n1, n2 = plan.new_orders
        self.assertEqual(n1.order.code, "1")
        self.assertEqual(n1.lines[0].stock_before, 3)
        self.assertEqual(n1.shortages, [])
        self.assertEqual(n2.lines[0].stock_before, 1)
        self.assertEqual(len(n2.shortages), 1)
        c = cells(plan)
        self.assertEqual(c["T2"], "1")
        self.assertEqual(c["T3"], "2")

    def test_orders_before_since_skipped(self):
        snap = snapshot()
        old = order("5", [("K-28", "a", 1, 10.0)], created=SINCE - dt.timedelta(minutes=1))
        self.assertEqual(select_new_orders(snap, [old], SINCE), [])
        self.assertEqual(plan_sync(snap, [old], SINCE).writes, [])

    def test_old_order_cancelled_still_flips(self):
        snap = snapshot([jrow("19.12.2026", "Продажа", "c28", "", "6")])
        o = order("6", status="CANCELLED", created=SINCE - dt.timedelta(days=1))
        self.assertEqual(len(plan_sync(snap, [o], SINCE).cancelled), 1)

    def test_multi_sku_cell(self):
        snap = snapshot()
        self.assertEqual(snap.sku_map["K-30a"], "c30")
        self.assertEqual(snap.sku_map["K-30b"], "c30")
        self.assertEqual(snap.sku_map["K-28"], "c28")
        plan = plan_sync(snap, [order("9", [(" K-30b ", "b", 1, 5.0)])], SINCE)
        self.assertEqual(cells(plan)["D2"], "c30")

    def test_settings(self):
        self.assertEqual(snapshot(settings=[[""], [""], ["Нет"]]).commission, 1000)
        self.assertFalse(snapshot(settings=[[""], [""], ["Нет"]]).notify)
        self.assertEqual(snapshot(settings=[["2 000"]]).commission, 2000)
        self.assertTrue(snapshot(settings=[]).notify)

    def test_zero_delivery_not_written(self):
        plan = plan_sync(snapshot(), [order("3", [("K-28", "a", 1, 10.0)], delivery=0)], SINCE)
        self.assertNotIn("P2", cells(plan))
        self.assertNotIn("O2", cells(plan))


class FakeApi:
    def __init__(self, orders, lines):
        self.orders, self.lines, self.filled = orders, lines, []

    async def recent_orders(self, since, until=None):
        return list(self.orders)

    async def fill_lines(self, orders):
        self.filled += [o.code for o in orders]
        for o in orders:
            o.lines = [OrderLine(*l) for l in self.lines[o.code]]


class SyncOnceTests(unittest.TestCase):
    def test_sync_once_fetches_only_new_and_writes_once(self):
        snap = snapshot([jrow("21.12.2026", "Продажа", "c28", "", "1")])
        api = FakeApi([order("1"), order("2")], {"2": [("K-28", "a", 1, 10.0)]})
        sync = KaspiSync(api, "sheet", "key.json", SINCE)
        written = []
        sync._snapshot_sync = lambda: snap
        sync._write_sync = lambda plan: written.append(plan)
        report = asyncio.run(sync.sync_once())
        self.assertEqual(api.filled, ["2"])
        self.assertEqual(len(written), 1)
        self.assertEqual([n.order.code for n in report.new_orders], ["2"])
        self.assertTrue(report.notify_new)


if __name__ == "__main__":
    unittest.main()
