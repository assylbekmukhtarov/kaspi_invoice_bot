"""Чтение остатков из Google Таблицы «Учёт товаров и остатков».

Таблица — источник правды: остатки считают её формулы, бот их только читает.
Сопоставление идёт по заголовкам столбцов, а не по их позициям, чтобы
перестановка столбцов в таблице не ломала бота.
"""
from __future__ import annotations
import asyncio
import logging
import re
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

# Кириллические буквы, которые выглядят как латинские: «ЕSSE» и «ESSE»
# должны находиться одним запросом.
_LOOKALIKES = str.maketrans("асеорхукмт", "aceopxykmt")


def normalize(text: str) -> str:
    return " ".join(text.lower().translate(_LOOKALIKES).split())


def _num(value: str) -> float:
    """'2 286 ₸' -> 2286.0, '' -> 0.0 (ru_RU: пробелы-разделители, запятая)."""
    cleaned = "".join(ch for ch in value if ch.isdigit() or ch in ",.-")
    if not cleaned or cleaned in "-.,":
        return 0.0
    try:
        return float(cleaned.replace(",", "."))
    except ValueError:
        return 0.0


@dataclass
class Item:
    sku: str          # артикул / ID (c1, c2 ...)
    name: str
    category: str
    attrs: str        # цвет, размер, другие характеристики через запятую
    stock: float
    price: float
    barcode: str
    kaspi_sku: str
    status: str

    @property
    def is_placeholder(self) -> bool:
        """Пустая заготовка: ни остатка, ни цены."""
        return self.stock == 0 and self.price == 0


@dataclass
class Totals:
    units: str
    cost: str
    out_of_stock: str


class Inventory:
    def __init__(self, sheet_id: str, key_file: str, cache_seconds: int = 60):
        self.sheet_id = sheet_id
        self.key_file = key_file
        self.cache_seconds = cache_seconds
        self._items: list[Item] = []
        self._totals: Totals | None = None
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()

    def _load_sync(self) -> tuple[list[Item], Totals]:
        import gspread  # импорт здесь: без таблицы бот работает и без библиотеки

        gc = gspread.service_account(filename=self.key_file)
        sh = gc.open_by_key(self.sheet_id)
        stock_rows = sh.worksheet("Остатки").get_all_values()
        goods_rows = sh.worksheet("Товары").get_all_values()

        g_head = goods_rows[0]
        def gcol(name: str) -> int:
            return g_head.index(name)
        gi_sku, gi_price = gcol("ID"), gcol("Цена продажи, ₸")
        gi_bar = g_head.index("Штрих-код") if "Штрих-код" in g_head else None
        gi_kaspi = g_head.index("Артикул") if "Артикул" in g_head else None
        extra: dict[str, tuple[float, str, str]] = {}
        for r in goods_rows[1:]:
            r = r + [""] * (len(g_head) - len(r))
            if r[gi_sku].strip():
                extra[r[gi_sku].strip()] = (
                    _num(r[gi_price]),
                    r[gi_bar].strip() if gi_bar is not None else "",
                    r[gi_kaspi].strip() if gi_kaspi is not None else "",
                )

        head = stock_rows[0]
        idx = {name: i for i, name in enumerate(head) if name}
        attr_cols = [idx[c] for c in ("Цвет", "Размер", "Другие характеристики") if c in idx]
        items: list[Item] = []
        for r in stock_rows[1:]:
            r = r + [""] * (len(head) - len(r))
            sku = r[idx["ID"]].strip()
            if not sku:
                continue
            price, barcode, kaspi_sku = extra.get(sku, (0.0, "", ""))
            items.append(Item(
                sku=sku,
                name=r[idx["Название"]].strip(),
                category=r[idx["Категория"]].strip(),
                attrs=", ".join(r[i].strip() for i in attr_cols if r[i].strip()),
                stock=_num(r[idx["Остаток всего, шт"]]),
                price=price,
                barcode=barcode,
                kaspi_sku=kaspi_sku,
                status=r[idx["Статус"]].strip(),
            ))

        # Итоги лежат справа от таблицы: подпись в одном столбце, значение в следующем.
        labels = {}
        for r in stock_rows[:5]:
            for i, cell in enumerate(r[:-1]):
                if cell in ("Всего на остатке, шт", "Себестоимость остатка, ₸", "Позиций нет в наличии"):
                    labels[cell] = r[i + 1]
        totals = Totals(
            units=labels.get("Всего на остатке, шт", "?"),
            cost=labels.get("Себестоимость остатка, ₸", "?"),
            out_of_stock=labels.get("Позиций нет в наличии", "?"),
        )
        return items, totals

    async def _ensure_loaded(self, force: bool = False) -> None:
        async with self._lock:
            fresh = time.monotonic() - self._loaded_at < self.cache_seconds
            if self._items and fresh and not force:
                return
            items, totals = await asyncio.to_thread(self._load_sync)
            self._items, self._totals = items, totals
            self._loaded_at = time.monotonic()
            log.info("Остатки загружены: %d позиций", len(items))

    async def search(self, query: str, limit: int = 15) -> tuple[list[Item], int]:
        """Точное совпадение ID/артикула/штрих-кода, иначе — по словам в названии.

        Возвращает (найденные, сколько всего совпало).
        """
        await self._ensure_loaded()
        q = query.strip()
        if not q:
            return [], 0
        exact = [it for it in self._items
                 if q.lower() in (it.sku.lower(), it.barcode.lower(), it.kaspi_sku.lower())
                 and q]
        if exact:
            return exact[:limit], len(exact)
        words = [w for w in re.split(r"[^\w]+", normalize(q)) if w]
        by_prefix, by_substring = [], []
        for it in self._items:
            hay = normalize(f"{it.name} {it.category} {it.attrs}")
            tokens = [t for t in re.split(r"[^\w]+", hay) if t]
            # «ld» должно находить LD, а не GOLD/COLD: сперва совпадение с начала слова.
            if all(any(t.startswith(w) for t in tokens) for w in words):
                by_prefix.append(it)
            elif all(w in hay for w in words):
                by_substring.append(it)
        found = by_prefix or by_substring
        # Сначала то, что есть в наличии; пустые заготовки в конец.
        found.sort(key=lambda it: (it.is_placeholder, it.stock <= 0))
        return found[:limit], len(found)

    async def low_stock(self) -> list[Item]:
        await self._ensure_loaded()
        return [it for it in self._items if it.status == "Мало"]

    async def totals(self) -> Totals:
        await self._ensure_loaded(force=True)
        assert self._totals is not None
        return self._totals


def format_money(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ") + " ₸"


def format_qty(value: float) -> str:
    return f"{value:g}"
