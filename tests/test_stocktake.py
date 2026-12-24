"""Тесты инвентаризации: разбор ввода, сессия, итог и корректировки (без сети).

Запуск: .venv\\Scripts\\python -m unittest discover -s tests
"""
import asyncio
import datetime as dt
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import stocktake  # noqa: E402
from app.stocktake import (  # noqa: E402
    Session, corrections, format_count, format_summary, parse_costs, parse_line,
    parse_lines, parse_qty, summarize,
)


class ParseTest(unittest.TestCase):
    def test_qty(self):
        self.assertEqual(parse_qty("5"), 5)
        self.assertEqual(parse_qty("5,0"), 5)
        self.assertEqual(parse_qty(" 2.5 "), 2.5)
        self.assertEqual(parse_qty("3 шт"), 3)
        self.assertIsNone(parse_qty("-1"))
        self.assertIsNone(parse_qty("c28"))
        self.assertIsNone(parse_qty(""))

    def test_digits_only_is_product(self):
        self.assertEqual(parse_line("4870204391510"), ("4870204391510", None))
        self.assertEqual(parse_line("5"), ("5", None))

    def test_token_and_qty(self):
        self.assertEqual(parse_line("c28 5"), ("c28", 5))
        self.assertEqual(parse_line("4870204391510 3"), ("4870204391510", 3))
        self.assertEqual(parse_line("c28 5,0"), ("c28", 5))
        self.assertEqual(parse_line("c28: 2,5"), ("c28", 2.5))
        self.assertEqual(parse_line("c28 7 шт"), ("c28", 7))
        self.assertEqual(parse_line("esse  blue   2"), ("esse blue", 2))

    def test_product_without_qty(self):
        self.assertEqual(parse_line("c28"), ("c28", None))
        self.assertEqual(parse_line("esse blue"), ("esse blue", None))
        self.assertIsNone(parse_line("   "))

    def test_many_lines(self):
        self.assertEqual(parse_lines("c28 5\n\n4870204391510\nesse 2"),
                         [("c28", 5), ("4870204391510", None), ("esse", 2)])


class SessionTest(unittest.TestCase):
    def test_diff_uses_book_at_count_time(self):
        s = Session(1)
        r = s.set_count("c28", "ESSE BLUE", book=1, qty=5)
        self.assertEqual(r.count.diff, 4)
        self.assertIsNone(r.previous)
        self.assertEqual(format_count(r.count), "<b>c28</b> · ESSE BLUE: по учёту 1, факт 5 → +4")

    def test_replace(self):
        s = Session(1)
        s.set_count("c28", "ESSE", book=10, qty=3)
        r = s.set_count("c28", "ESSE", book=9, qty=8)   # одну продали во время пересчёта
        self.assertEqual(r.previous.fact, 3)
        self.assertFalse(r.added)
        self.assertEqual((s.counts["c28"].book, s.counts["c28"].fact), (9, 8))
        self.assertEqual(s.counts["c28"].diff, -1)

    def test_increment(self):
        s = Session(1)
        s.set_count("c28", "ESSE", book=10, qty=3)
        r = s.set_count("c28", "ESSE", book=9, qty=4, add=True)
        self.assertTrue(r.added)
        self.assertEqual((s.counts["c28"].book, s.counts["c28"].fact), (10, 7))

    def test_convert_to_add(self):
        s = Session(1)
        s.set_count("c28", "ESSE", book=10, qty=3)
        s.set_count("c28", "ESSE", book=10, qty=4)
        v = s.version
        r = s.convert_to_add("c28")
        self.assertEqual(r.count.fact, 7)
        self.assertEqual(r.count.book, 10)
        self.assertGreater(s.version, v)
        self.assertIsNone(s.convert_to_add("c28"))   # второй раз не прибавляет
        self.assertIsNone(s.convert_to_add("c99"))

    def test_convert_without_replace(self):
        s = Session(1)
        s.set_count("c28", "ESSE", book=10, qty=3)
        self.assertIsNone(s.convert_to_add("c28"))


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.s = Session(1)
        self.s.set_count("c1", "A", book=5, qty=5)     # сходится
        self.s.set_count("c2", "B", book=5, qty=4)     # −1
        self.s.set_count("c3", "C", book=5, qty=1)     # −4
        self.s.set_count("c4", "D", book=0, qty=2)     # +2
        self.s.set_count("c5", "E", book=1, qty=4)     # +3, без себестоимости

    def test_totals_and_order(self):
        sm = summarize(self.s, {"c1": 100, "c2": 100, "c3": 50, "c4": 10, "c5": None})
        self.assertEqual(sm.counted, 5)
        self.assertEqual(sm.matched, 1)
        self.assertEqual([c.product_id for c in sm.shortages], ["c3", "c2"])
        self.assertEqual([c.product_id for c in sm.surpluses], ["c5", "c4"])
        self.assertEqual(sm.shortage_units, 5)
        self.assertEqual(sm.surplus_units, 5)
        self.assertEqual(sm.shortage_value, 4 * 50 + 1 * 100)
        self.assertEqual(sm.surplus_value, 2 * 10)
        self.assertEqual(sm.unknown_cost, ["c5"])

    def test_text(self):
        sm = summarize(self.s, {"c2": 100, "c3": 50, "c4": 10})
        text = format_summary(sm)
        self.assertLess(text.index("Недостача:"), text.index("Излишек:"))
        self.assertLess(text.index("c3 · C"), text.index("c2 · B"))
        self.assertIn("на 300 ₸", text)
        self.assertIn("на 20 ₸ (без 1 тов. без себестоимости)", text)
        self.assertIn("Без себестоимости", text)
        self.assertIn("c5", text)
        self.assertIn("Непосчитанные товары не меняются", text)
        seller = format_summary(sm, show_money=False)
        self.assertNotIn("₸", seller)
        self.assertNotIn("Без себестоимости", seller)

    def test_all_costs_unknown(self):
        s = Session(1)
        s.set_count("c9", "X", book=2, qty=0)
        text = format_summary(summarize(s, {}))
        self.assertIn("сумма неизвестна", text)
        self.assertNotIn("на 0 ₸", text)

    def test_html_escaped(self):
        s = Session(1)
        s.set_count("c9", "<b>&", book=0, qty=1)
        self.assertIn("&lt;b&gt;&amp;", format_summary(summarize(s, {})))

    def test_corrections(self):
        rows = corrections(self.s, dt.date(2026, 12, 24))
        self.assertEqual([(m.product_id, m.qty) for m in rows],
                         [("c2", -1), ("c3", -4), ("c4", 2), ("c5", 3)])
        m = rows[0]
        self.assertEqual(m.type, "Корректировка")
        self.assertEqual(m.comment, "Инвентаризация 24.12.2026")
        self.assertEqual(m.as_row()["Дата"], "24.12.2026")
        self.assertEqual(m.as_row()["Кол-во, шт"], -1)

    def test_no_correction_for_zero(self):
        s = Session(1)
        s.set_count("c1", "A", book=3, qty=3)
        self.assertEqual(corrections(s, dt.date(2026, 1, 1)), [])

    def test_parse_costs(self):
        costs = parse_costs([
            {"ID": "c1", "Себестоимость, ₸": 1200},
            {"ID": "c2", "Себестоимость, ₸": ""},
            {"ID": "c3", "Себестоимость, ₸": "1 260,5"},
            {"ID": "", "Себестоимость, ₸": 5},
            {"ID": "c4"},
        ])
        self.assertEqual(costs, {"c1": 1200, "c2": None, "c3": 1260.5, "c4": None})


class ApplyTest(unittest.TestCase):
    def test_apply_writes_only_differences(self):
        s = Session(1)
        s.set_count("c1", "A", book=3, qty=3)
        s.set_count("c2", "B", book=3, qty=1)
        calls = []

        async def fake_append(sheet_id, key_file, items):
            calls.append(items)
            return list(range(10, 10 + len(items)))

        with mock.patch.object(stocktake, "append_movements", fake_append):
            n = asyncio.run(stocktake.apply_session("sid", "key", s, dt.date(2026, 12, 24)))
        self.assertEqual(n, 1)
        self.assertEqual([(m.product_id, m.qty) for m in calls[0]], [("c2", -2)])

    def test_apply_nothing(self):
        s = Session(1)
        s.set_count("c1", "A", book=3, qty=3)
        with mock.patch.object(stocktake, "append_movements", side_effect=AssertionError):
            self.assertEqual(asyncio.run(stocktake.apply_session("sid", "key", s)), 0)


if __name__ == "__main__":
    unittest.main()
