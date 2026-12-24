"""Тесты ревизии за период (без сети и без Google Таблицы).

Запуск: .venv\\Scripts\\python -m unittest discover -s tests
"""
import datetime as dt
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.revision import (  # noqa: E402
    KASPI, SHOP, TOTAL, Period, build_report, format_pct, format_report,
    parse_period, parse_summary_time, period_last_7_days, period_prev_month,
    period_this_month, period_today, period_yesterday, should_send, summary_enabled,
)

EPOCH = dt.date(1899, 12, 30)


def serial(d: dt.date) -> int:
    return (d - EPOCH).days


def sale(d, channel="Магазин", qty=1, cost=1000, revenue=1200, tax=48, comm=0, deliv=0,
         cat="сигареты", typ="Продажа"):
    net = revenue - cost - tax - comm - deliv
    return {"Дата": serial(d), "Тип": typ, "Канал": channel, "Категория": cat,
            "Кол-во, шт": qty, "Себестоимость, ₸": cost, "Итого продажа, ₸": revenue,
            "Налог, ₸": tax, "Комиссия Kaspi, ₸": comm or "", "Доставка Kaspi, ₸": deliv or "",
            "Чистыми, ₸": net}


def move(d, typ, qty, cost):
    return {"Дата": serial(d), "Тип": typ, "Кол-во, шт": qty, "Себестоимость, ₸": cost}


D1, D2, D3 = dt.date(2026, 12, 1), dt.date(2026, 12, 15), dt.date(2026, 12, 31)


class BuildReportTest(unittest.TestCase):
    def test_channels_and_totals(self):
        rows = [
            sale(D1, "Магазин", qty=2, cost=2000, revenue=2400, tax=96),
            sale(D2, "Kaspi", qty=1, cost=1000, revenue=1500, tax=60, comm=187.5, deliv=300),
        ]
        rep = build_report(rows, [], D1, D3)
        shop, kaspi, total = rep.channels[SHOP], rep.channels[KASPI], rep.channels[TOTAL]
        self.assertEqual((shop.units, shop.revenue, shop.cost), (2, 2400, 2000))
        self.assertEqual(kaspi.commission, 187.5)
        self.assertEqual(kaspi.delivery, 300)
        self.assertEqual(total.units, 3)
        self.assertEqual(total.revenue, 3900)
        self.assertEqual(total.margin, 900)
        self.assertAlmostEqual(total.net, 304 + (1500 - 1000 - 60 - 187.5 - 300))
        self.assertAlmostEqual(total.margin_pct, 900 / 3900 * 100)

    def test_cancel_ignored_and_period_inclusive(self):
        rows = [
            sale(D1), sale(D3),
            sale(D2, typ="Отмена"),
            sale(D1 - dt.timedelta(days=1)), sale(D3 + dt.timedelta(days=1)),
            {"Дата": "", "Тип": "Продажа"},
        ]
        rep = build_report(rows, [], D1, D3)
        self.assertEqual(rep.channels[TOTAL].rows, 2)
        self.assertEqual(rep.channels[TOTAL].revenue, 2400)

    def test_text_dates_and_empty_channel(self):
        rows = [{"Дата": "15.12.2026", "Тип": "Продажа", "Канал": "", "Кол-во, шт": "1",
                 "Себестоимость, ₸": "", "Итого продажа, ₸": "1 260", "Чистыми, ₸": "1 209,6"}]
        rep = build_report(rows, [], D1, D3)
        self.assertEqual(rep.channels[SHOP].revenue, 1260)
        self.assertAlmostEqual(rep.channels[SHOP].net, 1209.6)
        self.assertEqual(rep.zero_cost_sales, 1)

    def test_zero_cost_warning(self):
        rows = [sale(D1, cost=0), sale(D1, cost=0), sale(D1)]
        rep = build_report(rows, [], D1, D3)
        self.assertEqual(rep.zero_cost_sales, 2)
        self.assertIn("2 продаж без себестоимости", format_report(rep))

    def test_zero_revenue_pct(self):
        rep = build_report([sale(D1, revenue=0, cost=100, tax=0)], [], D1, D3)
        self.assertIsNone(rep.channels[TOTAL].margin_pct)
        self.assertIsNone(rep.channels[TOTAL].net_pct)
        self.assertIn("(—)", format_report(rep))
        empty = build_report([], [], D1, D3)
        self.assertIsNone(empty.channels[TOTAL].margin_pct)
        self.assertIn("Продаж за период нет", format_report(empty))

    def test_top_categories(self):
        rows = []
        for i, cat in enumerate(["a", "b", "c", "d", "e", "f"]):
            rows.append(sale(D1, cat=cat, revenue=1000 + i * 100, cost=1000, tax=0))
        rows.append(sale(D1, cat="a", revenue=2000, cost=1000, tax=0))
        rows.append(sale(D1, cat="", revenue=1000, cost=1000, tax=0))
        rep = build_report(rows, [], D1, D3)
        self.assertEqual(len(rep.top_categories), 5)
        self.assertEqual(rep.top_categories[0], ("a", 1000))
        self.assertEqual([c for c, _ in rep.top_categories], ["a", "f", "e", "d", "c"])

    def test_movements(self):
        rows = [
            move(D1, "Приход", 10, 11430), move(D2, "Приход", 2, 2286),
            move(D2, "Возврат", 1, 1143), move(D2, "Списание", 1, 1120),
            move(D2, "Корректировка", -2, -2286), move(D2, "Корректировка", 1, 1143),
            move(D3 + dt.timedelta(days=1), "Приход", 100, 1),
        ]
        rep = build_report(rows, [], D1, D3)
        self.assertEqual((rep.movements["Приход"].units, rep.movements["Приход"].cost), (12, 13716))
        self.assertEqual(rep.movements["Возврат"].units, 1)
        self.assertEqual(rep.movements["Списание"].cost, 1120)
        self.assertEqual((rep.movements["Корректировка"].units, rep.movements["Корректировка"].cost), (-1, -1143))
        text = format_report(rep)
        self.assertIn("приход 12 шт", text)
        self.assertIn("корректировки −1 шт", text)

    def test_short_deliveries(self):
        purchases = [
            {"Номер заказа": "П-1", "Статус": "Ожидается", "Не пришло, шт": 5, "Цена закупа за шт, ₸": 1000},
            {"Номер заказа": "П-1", "Статус": "Ожидается", "Не пришло, шт": 1, "Цена закупа за шт, ₸": 500},
            {"Номер заказа": "П-2", "Статус": "Частично", "Не пришло, шт": 2, "Цена закупа за шт, ₸": 100},
            {"Номер заказа": "П-3", "Статус": "Получено", "Не пришло, шт": 0, "Цена закупа за шт, ₸": 100},
            {"Номер заказа": "П-4", "Статус": "Закрыт, недопоставка", "Не пришло, шт": 3,
             "Цена закупа за шт, ₸": 200},
        ]
        rep = build_report([], purchases, D1, D3)
        self.assertEqual((rep.short_open.orders, rep.short_open.units, rep.short_open.amount), (2, 8, 5700))
        self.assertEqual((rep.short_closed.orders, rep.short_closed.units, rep.short_closed.amount), (1, 3, 600))
        text = format_report(rep)
        self.assertIn("ждём 8 шт", text)
        self.assertIn("закрыто с недопоставкой 3 шт", text)

    def test_format_escapes_category(self):
        rep = build_report([sale(D1, cat="<b>x</b>")], [], D1, D3)
        self.assertIn("&lt;b&gt;x&lt;/b&gt;", format_report(rep))

    def test_pct_format(self):
        self.assertEqual(format_pct(9.14), "9,1%")
        self.assertEqual(format_pct(None), "—")


class PeriodTest(unittest.TestCase):
    T = dt.date(2026, 12, 24)

    def test_presets(self):
        self.assertEqual(period_today(self.T), Period(self.T, self.T))
        self.assertEqual(period_yesterday(self.T), Period(dt.date(2026, 12, 23), dt.date(2026, 12, 23)))
        self.assertEqual(period_last_7_days(self.T), Period(dt.date(2026, 12, 18), self.T))
        self.assertEqual(period_this_month(self.T), Period(dt.date(2026, 12, 1), self.T))
        self.assertEqual(period_prev_month(self.T), Period(dt.date(2026, 11, 1), dt.date(2026, 11, 30)))

    def test_month_boundaries(self):
        jan = dt.date(2027, 1, 1)
        self.assertEqual(period_prev_month(jan), Period(dt.date(2026, 12, 1), dt.date(2026, 12, 31)))
        self.assertEqual(period_yesterday(jan), Period(dt.date(2026, 12, 31), dt.date(2026, 12, 31)))
        self.assertEqual(period_prev_month(dt.date(2028, 3, 31)), Period(dt.date(2028, 2, 1), dt.date(2028, 2, 29)))
        self.assertEqual(period_last_7_days(dt.date(2027, 1, 3)).date_from, dt.date(2026, 12, 28))

    def test_custom(self):
        p = Period(dt.date(2026, 12, 1), dt.date(2026, 12, 24))
        self.assertEqual(parse_period("01.12.2026-24.12.2026", self.T), p)
        self.assertEqual(parse_period(" 1.12.2026 — 24.12.2026 ", self.T), p)
        self.assertEqual(parse_period("01.12-24.12", self.T), p)
        self.assertEqual(parse_period("01.12.26 по 24.12.26", self.T), p)
        self.assertEqual(parse_period("24.12.2026", self.T), Period(self.T, self.T))
        self.assertEqual(parse_period("24.12", self.T), Period(self.T, self.T))

    def test_bad_input(self):
        for bad in ("", "вчера", "32.12.2026", "01.13-02.13", "24.12.2026-01.12.2026",
                    "1.12-2.12-3.12", "2026-12-01"):
            with self.assertRaises(ValueError, msg=bad):
                parse_period(bad, self.T)

    def test_label(self):
        self.assertEqual(Period(self.T, self.T).label, "24.12.2026")
        self.assertEqual(period_this_month(self.T).label, "01.12.2026 — 24.12.2026")


class SummarySettingsTest(unittest.TestCase):
    def test_time(self):
        self.assertEqual(parse_summary_time("21:00"), (21, 0))
        self.assertEqual(parse_summary_time(" 9:30 "), (9, 30))
        self.assertEqual(parse_summary_time(0.875), (21, 0))
        self.assertEqual(parse_summary_time(0.5), (12, 0))
        self.assertEqual(parse_summary_time(""), (21, 0))
        self.assertEqual(parse_summary_time("abc"), (21, 0))
        self.assertEqual(parse_summary_time("25:00"), (21, 0))

    def test_enabled(self):
        self.assertTrue(summary_enabled("Да"))
        self.assertTrue(summary_enabled(""))
        self.assertFalse(summary_enabled(" нет "))

    def test_should_send(self):
        tz = dt.timezone(dt.timedelta(hours=5))
        at = lambda h, m: dt.datetime(2026, 12, 24, h, m, tzinfo=tz)  # noqa: E731
        self.assertFalse(should_send(at(20, 59), (21, 0), None))
        self.assertTrue(should_send(at(21, 0), (21, 0), None))
        self.assertTrue(should_send(at(21, 30), (21, 0), dt.date(2026, 12, 23)))
        self.assertFalse(should_send(at(21, 1), (21, 0), dt.date(2026, 12, 24)))
        self.assertFalse(should_send(at(22, 30), (21, 0), None))


if __name__ == "__main__":
    unittest.main()
