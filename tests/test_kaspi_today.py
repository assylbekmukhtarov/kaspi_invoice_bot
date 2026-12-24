"""/kaspi: сводка заказов Kaspi за сегодня по статусам."""
import datetime as dt
import unittest

from app.kaspi_api import Order, OrderLine
from app.kaspi_handlers import format_today, order_bucket
from app.kaspi_sync import SyncReport


def order(code, state, status, total=1000.0, hour=10):
    o = Order(code, code, dt.datetime(2026, 12, 24, hour), state, status, total, 0.0)
    o.lines = [OrderLine("SKU" + code, "Товар " + code, 1, total)]
    return o


class TodayTests(unittest.TestCase):
    def test_buckets(self):
        self.assertEqual(order_bucket(order("1", "NEW", "APPROVED_BY_BANK")), "new")
        self.assertEqual(order_bucket(order("2", "KASPI_DELIVERY", "ACCEPTED_BY_MERCHANT")), "work")
        self.assertEqual(order_bucket(order("3", "ARCHIVE", "COMPLETED")), "done")
        self.assertEqual(order_bucket(order("4", "ARCHIVE", "CANCELLED")), "cancel")

    def test_summary_counts_and_missing(self):
        orders = [order("1", "NEW", "APPROVED_BY_BANK"), order("2", "KASPI_DELIVERY", "ACCEPTED_BY_MERCHANT"),
                  order("3", "ARCHIVE", "COMPLETED"), order("4", "ARCHIVE", "CANCELLED", total=5000)]
        text = format_today(orders, {"1", "3"}, SyncReport([], [], [], True))
        self.assertIn("Заказы Kaspi за сегодня: 4", text)
        self.assertIn("3 000 ₸", text)                    # отменённый не входит в сумму
        self.assertIn("Новые (ждут принятия): 1", text)
        self.assertIn("№2", text)
        self.assertIn("нет в таблице", text)               # заказ 2 не записан
        self.assertIn("Не в таблице: 1", text)


if __name__ == "__main__":
    unittest.main()
