"""Фиксация себестоимости в строках журнала «Движения»."""
import datetime as dt
import unittest

from app.sheet_journal import COST_HEADER, Movement, goods_costs, plan_cost_freeze


class CostFreezeTests(unittest.TestCase):
    def test_goods_costs_skips_empty_and_zero(self):
        rows = [{"ID": "c1", "Себестоимость, ₸": 1143}, {"ID": "c2", "Себестоимость, ₸": ""},
                {"ID": "c3", "Себестоимость, ₸": 0}, {"ID": "", "Себестоимость, ₸": 5}]
        self.assertEqual(goods_costs(rows), {"c1": 1143.0})

    def test_freeze_only_rows_without_cost(self):
        journal = [
            {"_row": 2, "ID": "c1", COST_HEADER: ""},       # зафиксировать
            {"_row": 3, "ID": "c1", COST_HEADER: 1000},     # уже зафиксировано — не трогать
            {"_row": 4, "ID": "c2", COST_HEADER: ""},       # себестоимость неизвестна — ждём
            {"_row": 5, "ID": "", COST_HEADER: ""},          # пустая строка
        ]
        self.assertEqual(plan_cost_freeze(journal, {"c1": 1143.0}), [(2, COST_HEADER, 1143)])

    def test_movement_row_includes_cost(self):
        m = Movement(dt.date(2026, 12, 24), "Приход", "c1", 3, cost=1143.5)
        self.assertEqual(m.as_row()[COST_HEADER], 1143.5)
        self.assertNotIn(COST_HEADER, Movement(dt.date(2026, 12, 24), "Приход", "c1", 3).as_row())
        self.assertNotIn(COST_HEADER, Movement(dt.date(2026, 12, 24), "Приход", "c1", 3, cost=0).as_row())


if __name__ == "__main__":
    unittest.main()
