"""Тесты логики прихода и заказов поставщикам (без сети и без Google Таблицы).

Запуск: .venv\\Scripts\\python -m unittest discover -s tests
"""
import datetime as dt
import os
import sys
import unittest
from dataclasses import dataclass

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import purchases as P  # noqa: E402

TODAY = dt.date(2026, 12, 24)


def prow(row, number, pid, ordered, price, received=0, closed="", supplier="Алматы-опт", date=46380, name=""):
    """Строка листа «Заказы поставщикам», как её возвращает read_rows."""
    return {
        "Номер заказа": number, "Дата заказа": date, "Поставщик": supplier, "ID": pid,
        "Название": name or f"Товар {pid}", "Заказано, шт": ordered, "Цена закупа за шт, ₸": price,
        "Сумма заказа, ₸": ordered * price, "Пришло, шт": received,
        "Не пришло, шт": max(0, ordered - received), "Статус": "", "Закрыт": closed,
        "Комментарий": "", "_row": row,
    }


@dataclass
class FakeItem:
    sku: str
    name: str = ""
    kaspi_sku: str = ""
    barcode: str = ""


class ParseNumberTest(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(P.parse_number("1 260"), 1260)
        self.assertEqual(P.parse_number("1 260"), 1260)
        self.assertEqual(P.parse_number("1260,5"), 1260.5)
        self.assertEqual(P.parse_number("1260₸"), 1260)
        self.assertEqual(P.parse_number("1 260 тг"), 1260)
        self.assertEqual(P.parse_number("5шт"), 5)

    def test_bad(self):
        for s in ("", "abc", "12a", "1,2,3", "-5"):
            self.assertIsNone(P.parse_number(s), s)


class ParseLinesTest(unittest.TestCase):
    def test_order_lines(self):
        lines, errors = P.parse_lines("c28 10 1143\n\nc5 4 1 260\n4870204391510 2 1260,5₸", price="required")
        self.assertEqual(errors, [])
        self.assertEqual([(l.token, l.qty, l.price) for l in lines],
                         [("c28", 10, 1143), ("c5", 4, 1260), ("4870204391510", 2, 1260.5)])
        self.assertEqual(lines[1].lineno, 3)

    def test_bad_lines(self):
        text = "c28\nc5 ноль 100\nc6 0 100\nc7 3\nc8 2 дорого\nc9 1 500"
        lines, errors = P.parse_lines(text, price="required")
        self.assertEqual([l.token for l in lines], ["c9"])
        self.assertEqual([e.lineno for e in errors], [1, 2, 3, 4, 5])
        self.assertIn("цена", errors[3].reason)

    def test_optional_and_none(self):
        lines, errors = P.parse_lines("c1 3\nc2 2 900", price="optional")
        self.assertEqual(errors, [])
        self.assertEqual([l.price for l in lines], [None, 900])
        lines, errors = P.parse_lines("c1 3\nc2 2 900", price="none")
        self.assertEqual([l.token for l in lines], ["c1"])
        self.assertEqual(len(errors), 1)


class MatchMergeTest(unittest.TestCase):
    def test_match_exact(self):
        items = [FakeItem("c28", kaspi_sku="100500"), FakeItem("c280"), FakeItem("c3", barcode="487")]
        self.assertEqual([i.sku for i in P.match_exact("C28", items)], ["c28"])
        self.assertEqual([i.sku for i in P.match_exact("100500", items)], ["c28"])
        self.assertEqual([i.sku for i in P.match_exact("487", items)], ["c3"])
        self.assertEqual(P.match_exact("c2", items), [])
        dup = [FakeItem("c1", barcode="111"), FakeItem("c2", barcode="111")]
        self.assertEqual(len(P.match_exact("111", dup)), 2)

    def test_merge(self):
        merged, conflicts = P.merge_lines([("c1", 2, 100), ("c2", 1, 50), ("c1", 3, 100), ("c2", 1, 60)])
        self.assertEqual(merged, [("c1", 5, 100), ("c2", 1, 50)])
        self.assertEqual(conflicts, ["c2"])
        merged, _ = P.merge_lines([("c1", 2, None), ("c1", 1, 300)])
        self.assertEqual(merged, [("c1", 3, 300)])


class NumberingTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(P.next_order_number([]), "П-1")

    def test_max_plus_one(self):
        rows = [prow(2, "П-1", "c1", 1, 1), prow(3, "П-12", "c1", 1, 1), prow(4, "П-3", "c2", 1, 1),
                {"Номер заказа": "", "_row": 5}, {"Номер заказа": "черновик", "_row": 6}]
        self.assertEqual(P.next_order_number(rows), "П-13")

    def test_index(self):
        self.assertEqual(P.order_index("П-12"), 12)
        self.assertEqual(P.order_index(" п-7 "), 7)
        self.assertEqual(P.order_index("P-3"), 3)
        self.assertIsNone(P.order_index("Заказ"))

    def test_build_rows(self):
        rows = P.build_order_rows("П-2", TODAY, "Поставщик", [("c1", 10, 1143.0), ("c2", 2.5, 0)])
        self.assertEqual(rows[0], {"Номер заказа": "П-2", "Дата заказа": "24.12.2026", "Поставщик": "Поставщик",
                                   "ID": "c1", "Заказано, шт": 10, "Цена закупа за шт, ₸": 1143})
        self.assertEqual(rows[1]["Заказано, шт"], 2.5)
        # Только столбцы ввода: формулы не трогаем.
        for r in rows:
            self.assertFalse(set(r) & {"Название", "Сумма заказа, ₸", "Пришло, шт", "Не пришло, шт", "Статус"})


class OrdersTest(unittest.TestCase):
    def rows(self):
        return [
            prow(2, "П-1", "c1", 10, 100, received=10),                 # полностью получен
            prow(3, "П-2", "c1", 5, 100, received=2),                   # частично
            prow(4, "П-2", "c2", 3, 50),
            prow(5, "П-3", "c3", 4, 200, received=1, closed="Да"),      # закрыт с недопоставкой
            prow(6, "П-4", "c4", 2, 0),                                 # ожидается, без цены
        ]

    def test_group(self):
        orders = P.group_orders(self.rows())
        self.assertEqual([o.number for o in orders], ["П-1", "П-2", "П-3", "П-4"])
        o2 = orders[1]
        self.assertEqual(o2.date, dt.date(2026, 12, 24))
        self.assertEqual(o2.missing, 6)
        self.assertEqual(o2.missing_sum, 3 * 100 + 3 * 50)

    def test_open_ignores_closed_and_received(self):
        self.assertEqual([o.number for o in P.open_orders(self.rows())], ["П-4", "П-2"])

    def test_find(self):
        self.assertEqual(P.find_order(self.rows(), "П-2").supplier, "Алматы-опт")
        self.assertEqual(P.find_order(self.rows(), "п-2").number, "П-2")
        self.assertIsNone(P.find_order(self.rows(), "П-9"))

    def test_close_updates(self):
        o = P.find_order(self.rows(), "П-2")
        self.assertEqual(P.close_updates(o), [(3, "Закрыт", "Да"), (4, "Закрыт", "Да")])

    def test_shortages(self):
        s = P.shortages(self.rows())
        self.assertEqual([o.number for o in s.orders], ["П-2", "П-4"])
        self.assertEqual(s.units, 3 + 3 + 2)
        self.assertEqual(s.total, 3 * 100 + 3 * 50 + 0)
        self.assertEqual(P.shortages([]).units, 0)


class ReceiptTest(unittest.TestCase):
    def order(self):
        rows = [prow(3, "П-2", "c1", 5, 100, received=2), prow(4, "П-2", "c2", 3, 50),
                prow(5, "П-2", "c3", 1, 0, received=1)]
        return P.find_order(rows, "П-2")

    def test_full(self):
        o = self.order()
        plan = P.plan_full_receipt(o)
        self.assertEqual(plan, {"c1": 3, "c2": 3})
        receipt = P.plan_receipt(o, plan)
        self.assertEqual(P.still_missing(o, receipt), [])
        moves = P.receipt_movements(o, receipt, TODAY)
        self.assertEqual([(m.product_id, m.qty) for m in moves], [("c1", 3), ("c2", 3)])
        row = moves[0].as_row()
        self.assertEqual(row["Тип"], "Приход")
        self.assertEqual(row["Заказ поставщику"], "П-2")
        self.assertEqual(row["Комментарий"], "Поставка П-2, Алматы-опт")
        self.assertEqual(row["Дата"], "24.12.2026")

    def test_partial_and_over(self):
        o = self.order()
        receipt = P.plan_receipt(o, {"c1": 1, "c2": 5, "c99": 4, "c3": 0})
        self.assertEqual([(r.product_id, r.qty) for r in receipt], [("c1", 1), ("c2", 5)])
        self.assertEqual(receipt[1].over, 2)
        self.assertEqual(receipt[0].over, 0)
        left = P.still_missing(o, receipt)
        self.assertEqual([(l.product_id, n) for l, n in left], [("c1", 2)])

    def test_quick(self):
        moves = P.quick_movements([("c1", 2, None), ("c2", 1, 900)], TODAY)
        self.assertEqual([m.as_row()["Комментарий"] for m in moves], ["Быстрый приход"] * 2)
        self.assertNotIn("Заказ поставщику", moves[0].as_row())


class CostUpdateTest(unittest.TestCase):
    goods = [
        {"ID": "c1", "Себестоимость, ₸": 1000, "_row": 2},
        {"ID": "c2", "Себестоимость, ₸": 900, "_row": 3},
        {"ID": "C3", "Себестоимость, ₸": "", "_row": 4},
    ]

    def test_only_positive_and_changed(self):
        updates, missing = P.plan_cost_updates(self.goods, {"c1": 1143, "c2": 900, "c3": 50.5,
                                                            "c4": 10, "c5": 0, "c6": None})
        self.assertEqual(updates, [(2, "Себестоимость, ₸", 1143), (4, "Себестоимость, ₸", 50.5)])
        self.assertEqual(missing, ["c4"])

    def test_zero_price_no_update(self):
        self.assertEqual(P.plan_cost_updates(self.goods, {"c1": 0}), ([], []))


if __name__ == "__main__":
    unittest.main()
