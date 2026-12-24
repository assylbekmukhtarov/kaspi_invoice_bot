"""Прайс-лист Kaspi (XML) из листов «Товары» и «Остатки»."""
import datetime as dt
import unittest
import xml.etree.ElementTree as ET

from app.kaspi_pricelist import collect_offers, content_hash, render_xml

NS = {"k": "kaspiShopping"}


def goods(**kw):
    row = {"ID": "c1", "Артикул": "103219046_365826265", "Название": "Салфетки", "Цена продажи, ₸": 690,
           "Другие характеристики": "flovell-care"}
    row.update(kw)
    return row


class PricelistTests(unittest.TestCase):
    def test_only_products_with_article(self):
        offers, skipped = collect_offers(
            [goods(), goods(ID="c2", Артикул="")],  # c2 — сигареты без артикула Kaspi
            [{"ID": "c1", "Остаток всего, шт": 3}])
        self.assertEqual([o.sku for o in offers], ["103219046_365826265"])
        self.assertEqual(offers[0].stock, 3)
        self.assertEqual(skipped, [])

    def test_out_of_stock_kept_with_zero(self):
        offers, _ = collect_offers([goods()], [{"ID": "c1", "Остаток всего, шт": -2}])
        self.assertEqual(offers[0].stock, 0)   # минус не уходит в Kaspi
        xml = render_xml(offers, "ИП", "123")
        self.assertIn('available="no"', xml)

    def test_bad_rows_skipped_with_reason(self):
        offers, skipped = collect_offers(
            [goods(ID="a", Артикул="кириллица"), goods(ID="b", **{"Цена продажи, ₸": ""}),
             goods(ID="c", Название=""), goods(ID="d"), goods(ID="e")],   # d и e — один артикул
            [])
        self.assertEqual([o.sku for o in offers], ["103219046_365826265"])
        self.assertEqual([pid for pid, _ in skipped], ["a", "b", "c", "e"])

    def test_first_of_several_skus(self):
        offers, _ = collect_offers([goods(Артикул="111_222, 333_444")], [])
        self.assertEqual(offers[0].sku, "111_222")

    def test_xml_is_valid_and_escaped(self):
        offers, _ = collect_offers([goods(Название='Кружка "A&B" <1>', **{"Цена продажи, ₸": 1500.4})],
                                   [{"ID": "c1", "Остаток всего, шт": 2}])
        xml = render_xml(offers, "ИП NIGHT CITY", "18362124", "PP1", dt.datetime(2026, 12, 24, 21, 0))
        root = ET.fromstring(xml.encode("utf-8"))
        self.assertEqual(root.find("k:merchantid", NS).text, "18362124")
        offer = root.find("k:offers/k:offer", NS)
        self.assertEqual(offer.get("sku"), "103219046_365826265")
        self.assertEqual(offer.find("k:model", NS).text, 'Кружка "A&B" <1>')
        self.assertEqual(offer.find("k:price", NS).text, "1500")   # без десятичных
        av = offer.find("k:availabilities/k:availability", NS)
        self.assertEqual((av.get("available"), av.get("storeId"), av.get("stockCount")), ("yes", "PP1", "2"))

    def test_hash_ignores_date_but_tracks_stock(self):
        a, _ = collect_offers([goods()], [{"ID": "c1", "Остаток всего, шт": 1}])
        b, _ = collect_offers([goods()], [{"ID": "c1", "Остаток всего, шт": 2}])
        self.assertEqual(content_hash(a), content_hash(a))
        self.assertNotEqual(content_hash(a), content_hash(b))


if __name__ == "__main__":
    unittest.main()
