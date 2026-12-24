from __future__ import annotations
"""Перенос заказов Kaspi в журнал «Движения» Google Таблицы.

Каждый новый заказ становится строками «Продажа» (по строке на товар), отменённый
в Kaspi заказ переключает свои строки на «Отмена». Остатки по-прежнему считают
формулы таблицы — бот только дописывает строки журнала.

Логика разделена на две части:
* чтение/запись таблицы (gspread, в отдельном потоке);
* чистые функции `select_new_orders` и `plan_sync`, которые по снимку таблицы и
  списку заказов решают, какие ячейки записать. Их проверяют юнит-тесты без сети.

Важно: в «Движениях» часть столбцов заполняется ARRAYFORMULA из второй строки.
Любое значение (даже пустая строка) в таком столбце ломает формулу (#REF!),
поэтому бот пишет только в отдельные ячейки столбцов ввода.
"""
import asyncio
import datetime as dt
import logging
from dataclasses import dataclass, field

from .inventory import _num
from .kaspi_api import KaspiApi, Order, OrderLine

log = logging.getLogger(__name__)

JOURNAL = "Движения"
GOODS = "Товары"
STOCK = "Остатки"
SETTINGS = "Настройки"

SALE = "Продажа"
CANCEL = "Отмена"
CHANNEL = "Kaspi"

COMMISSION_CELL = "B4"
NOTIFY_CELL = "B6"
DEFAULT_COMMISSION = 1000.0
LOOKBACK = dt.timedelta(days=14)

# Столбцы ввода журнала: ключ -> (заголовок, столбец по умолчанию, 1-based).
JOURNAL_COLUMNS = {
    "date": ("Дата", 1),                       # A
    "type": ("Тип", 2),                        # B
    "channel": ("Канал", 3),                   # C
    "article": ("ID", 4),                 # D
    "qty": ("Кол-во, шт", 7),                  # G
    "price": ("Своя цена за шт, ₸", 11),       # K
    "delivery": ("Доставка Kaspi, ₸", 16),     # P
    "comment": ("Комментарий", 18),            # R
    "code": ("Номер заказа Kaspi", 20),        # T
    "cost": ("Себестоимость за шт (зафикс.), ₸", 22),  # V — себестоимость на момент продажи
}
# Столбцы с ARRAYFORMULA в текущей раскладке: E F H I L M N O Q S.
FORMULA_COLUMNS = frozenset({5, 6, 8, 9, 12, 13, 14, 15, 17, 19})


# ---------- Публичные результаты ----------

@dataclass
class OrderLineResult:
    line: OrderLine
    article: str            # наш артикул (c28)
    name: str               # название из «Товаров», если известно, иначе line.name
    stock_before: float     # остаток до этого заказа (с учётом более ранних заказов этой же синхронизации)


@dataclass
class NewOrderNote:
    order: Order
    lines: list[OrderLineResult]
    shortages: list[OrderLineResult]   # строки, где заказано больше, чем было на остатке


@dataclass
class CancelNote:
    order_code: str
    rows: int                # сколько строк переключено на «Отмена»


@dataclass
class UnmappedNote:
    order: Order
    line: OrderLine          # Kaspi SKU не найден в «Товарах»


@dataclass
class SyncReport:
    new_orders: list[NewOrderNote]
    cancelled: list[CancelNote]
    unmapped: list[UnmappedNote]
    notify_new: bool          # из Настройки!B6


# ---------- Снимок таблицы ----------

@dataclass
class JournalRow:
    row: int        # номер строки на листе (1-based)
    type: str
    code: str
    comment: str


@dataclass
class Snapshot:
    columns: dict[str, int]              # ключ JOURNAL_COLUMNS -> номер столбца (1-based)
    journal: list[JournalRow]            # только строки с номером заказа Kaspi
    next_row: int                        # первая свободная строка журнала
    row_count: int                       # сколько строк сейчас на листе
    sku_map: dict[str, str]              # Kaspi SKU -> наш артикул
    names: dict[str, str]                # артикул -> название
    stock: dict[str, float]              # артикул -> остаток всего
    commission: float
    notify: bool
    costs: dict[str, float] = field(default_factory=dict)  # артикул -> себестоимость за шт


@dataclass
class Plan:
    writes: list[dict] = field(default_factory=list)   # для Worksheet.batch_update
    last_row: int = 0                                   # последняя занятая строка после записи
    new_orders: list[NewOrderNote] = field(default_factory=list)
    cancelled: list[CancelNote] = field(default_factory=list)
    unmapped: list[UnmappedNote] = field(default_factory=list)


def col_letter(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _clean_code(value) -> str:
    return str(value).strip().lstrip("'").strip()


def _split_skus(cell: str) -> list[str]:
    return [p.strip() for p in str(cell).replace(";", ",").split(",") if p.strip()]


def _number(value) -> float:
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    return _num(str(value or ""))


def _plain(value: float):
    """Целые числа пишем без «.0», чтобы таблица не показывала дробь."""
    return int(value) if float(value).is_integer() else round(value, 2)


def parse_snapshot(journal_rows: list[list], goods_rows: list[list], stock_rows: list[list],
                   settings: list[list], row_count: int) -> Snapshot:
    """Собрать снимок из сырых значений листов (без обращения к сети)."""
    # Движения
    head = [str(h).strip() for h in (journal_rows[0] if journal_rows else [])]
    columns: dict[str, int] = {}
    for key, (title, default) in JOURNAL_COLUMNS.items():
        if title in head:
            columns[key] = head.index(title) + 1
        else:
            log.warning("В «%s» нет заголовка «%s», беру столбец %s",
                        JOURNAL, title, col_letter(default))
            columns[key] = default
    bad = [k for k, c in columns.items() if c in FORMULA_COLUMNS]
    if bad:
        raise RuntimeError(f"Столбцы ввода {bad} совпали со столбцами формул — "
                           f"проверьте заголовки листа «{JOURNAL}»")

    def cell(r: list, key: str) -> str:
        i = columns[key] - 1
        return str(r[i]).strip() if i < len(r) else ""

    journal: list[JournalRow] = []
    last = 1
    for n, r in enumerate(journal_rows[1:], start=2):
        if cell(r, "date") or cell(r, "article"):
            last = n
        code = _clean_code(cell(r, "code"))
        if code:
            journal.append(JournalRow(n, cell(r, "type"), code, cell(r, "comment")))

    # Товары: Kaspi SKU -> артикул (в ячейке может быть несколько SKU через запятую)
    sku_map: dict[str, str] = {}
    names: dict[str, str] = {}
    costs: dict[str, float] = {}
    if goods_rows:
        g_head = [str(h).strip() for h in goods_rows[0]]
        gi_art = g_head.index("ID")
        gi_kaspi = g_head.index("Артикул") if "Артикул" in g_head else None
        gi_name = g_head.index("Название") if "Название" in g_head else None
        gi_cost = g_head.index("Себестоимость, ₸") if "Себестоимость, ₸" in g_head else None
        for r in goods_rows[1:]:
            r = list(r) + [""] * (len(g_head) - len(r))
            art = str(r[gi_art]).strip()
            if not art:
                continue
            if gi_name is not None and str(r[gi_name]).strip():
                names[art] = str(r[gi_name]).strip()
            if gi_cost is not None and _number(r[gi_cost]) > 0:
                costs[art] = _number(r[gi_cost])
            if gi_kaspi is not None:
                for sku in _split_skus(r[gi_kaspi]):
                    sku_map.setdefault(sku, art)

    # Остатки
    stock: dict[str, float] = {}
    if stock_rows:
        s_head = [str(h).strip() for h in stock_rows[0]]
        si_art = s_head.index("ID")
        si_qty = s_head.index("Остаток всего, шт")
        si_name = s_head.index("Название") if "Название" in s_head else None
        for r in stock_rows[1:]:
            r = list(r) + [""] * (len(s_head) - len(r))
            art = str(r[si_art]).strip()
            if art:
                stock[art] = _number(r[si_qty])
                if si_name is not None and art not in names and str(r[si_name]).strip():
                    names[art] = str(r[si_name]).strip()

    # Настройки: B4 — комиссия, B6 — уведомления (settings = значения B4:B6)
    def setting(i: int):
        return settings[i][0] if len(settings) > i and settings[i] else ""

    raw_comm = setting(0)
    if isinstance(raw_comm, (int, float)) and not isinstance(raw_comm, bool):
        commission = float(raw_comm)
    elif str(raw_comm).strip() and any(ch.isdigit() for ch in str(raw_comm)):
        commission = _num(str(raw_comm))
    else:
        commission = DEFAULT_COMMISSION
    notify = str(setting(2)).strip().lower() not in ("нет", "no", "false", "0")

    return Snapshot(columns, journal, last + 1, row_count, sku_map, names, stock,
                    commission, notify, costs)


# ---------- Чистая логика ----------

def _codes(snap: Snapshot) -> dict[str, list[JournalRow]]:
    by_code: dict[str, list[JournalRow]] = {}
    for jr in snap.journal:
        by_code.setdefault(jr.code, []).append(jr)
    return by_code


def select_new_orders(snap: Snapshot, orders: list[Order], since: dt.datetime) -> list[Order]:
    """Заказы, которые надо записать (для них нужны строки из API)."""
    known = _codes(snap)
    return [o for o in orders
            if _clean_code(o.code) not in known and not o.cancelled and o.created >= since]


def plan_sync(snap: Snapshot, orders: list[Order], since: dt.datetime) -> Plan:
    """Решить, что записать в журнал. У новых заказов строки уже должны быть заполнены."""
    plan = Plan(last_row=snap.next_row - 1)
    known = _codes(snap)
    stock = dict(snap.stock)
    cols = snap.columns
    seen: set[str] = set()

    def put(row: int, key: str, value) -> None:
        col = cols[key]
        assert col not in FORMULA_COLUMNS
        plan.writes.append({"range": f"{col_letter(col)}{row}", "values": [[value]]})

    for order in sorted(orders, key=lambda o: o.created):
        code = _clean_code(order.code)
        if not code or code in seen:
            continue
        seen.add(code)

        if code in known:
            if order.cancelled:
                sales = [jr for jr in known[code] if jr.type == SALE]
                for jr in sales:
                    put(jr.row, "type", CANCEL)
                    suffix = f"отменён в Kaspi ({order.status})"
                    put(jr.row, "comment", f"{jr.comment} · {suffix}" if jr.comment else suffix)
                if sales:
                    plan.cancelled.append(CancelNote(code, len(sales)))
            continue
        if order.cancelled or order.created < since:
            continue

        lines = [l for l in order.lines if l.quantity > 0]
        if not lines:
            log.warning("Заказ %s: нет строк с товаром, пропускаю до следующей синхронизации", code)
            continue
        unmapped = [l for l in lines if l.sku.strip() not in snap.sku_map]
        if unmapped:
            plan.unmapped += [UnmappedNote(order, l) for l in unmapped]
            continue

        results: list[OrderLineResult] = []
        for i, line in enumerate(lines):
            article = snap.sku_map[line.sku.strip()]
            before = stock.get(article, 0.0)
            stock[article] = before - line.quantity
            results.append(OrderLineResult(line, article, snap.names.get(article) or line.name, before))

            row = plan.last_row + 1
            plan.last_row = row
            put(row, "date", order.created.strftime("%d.%m.%Y"))
            put(row, "type", SALE)
            put(row, "channel", CHANNEL)
            put(row, "article", article)
            put(row, "qty", line.quantity)
            put(row, "price", _plain(line.price))
            # Комиссию Kaspi считает формула таблицы (% из «Настроек»), бот её не пишет.
            if snap.costs.get(article):
                put(row, "cost", _plain(snap.costs[article]))
            if i == 0 and order.delivery_cost > 0:
                put(row, "delivery", _plain(order.delivery_cost))
            put(row, "comment", f"Kaspi: {line.name}")
            put(row, "code", code)
        shortages = [r for r in results if r.line.quantity > r.stock_before]
        plan.new_orders.append(NewOrderNote(order, results, shortages))
    return plan


# ---------- Работа с таблицей ----------

SETTINGS_CATEGORY_FIRST_ROW = 11   # таблица «Категория | Комиссия Kaspi, %» в «Настройках»
DEFAULT_RATE = 0.125                # 10,9% + НДС — ставка большинства категорий Kaspi
PLACEHOLDER_CATEGORIES = ("", "kaspi")


def apply_kaspi_categories(book, categories: dict[str, str]) -> tuple[int, list[str]]:
    """Проставить товарам категорию Kaspi и завести новые категории в «Настройках».

    categories: {наш ID: категория Kaspi}. Категорию меняем, только если у товара
    пусто или стоит общая заглушка «Kaspi» — свою категорию владельца не трогаем.
    Новые категории добавляются в таблицу ставок со ставкой по умолчанию, чтобы
    владелец сверил её с тарифом. Возвращает (сколько товаров обновлено, новые категории).
    """
    goods = book.worksheet(GOODS)
    values = goods.get_all_values()
    head = values[0]
    i_id, i_cat = head.index("ID"), head.index("Категория")
    updates, used = [], set()
    for n, r in enumerate(values[1:], start=2):
        pid = r[i_id].strip() if len(r) > i_id else ""
        cur = r[i_cat].strip() if len(r) > i_cat else ""
        new = categories.get(pid)
        if new and cur.lower() in PLACEHOLDER_CATEGORIES:
            updates.append({"range": f"{col_letter(i_cat + 1)}{n}", "values": [[new]]})
            used.add(new)
        elif cur:
            used.add(cur)
    if updates:
        goods.batch_update(updates, value_input_option="RAW")

    settings = book.worksheet(SETTINGS)
    first = SETTINGS_CATEGORY_FIRST_ROW
    existing = [c.strip().lower() for c in settings.col_values(1)[first - 1:]]
    new_cats = sorted({c for c in categories.values() if c and c.lower() not in existing})
    if new_cats:
        start = first + len([c for c in existing if c])
        settings.update(range_name=f"A{start}:B{start + len(new_cats) - 1}",
                        values=[[c, DEFAULT_RATE] for c in new_cats], value_input_option="RAW")
    return len(updates), new_cats


class KaspiSync:
    def __init__(self, api: KaspiApi, sheet_id: str, key_file: str, since: dt.datetime):
        self.api = api
        self.sheet_id = sheet_id
        self.key_file = key_file
        self.since = since
        self._lock = asyncio.Lock()

    def _book(self):
        import gspread  # импорт здесь: без таблицы бот работает и без библиотеки
        gc = gspread.service_account(filename=self.key_file)
        return gc.open_by_key(self.sheet_id)

    def _snapshot_sync(self) -> Snapshot:
        sh = self._book()
        ws = sh.worksheet(JOURNAL)
        journal_rows = ws.get_all_values()
        goods_rows = sh.worksheet(GOODS).get_all_values()
        stock_rows = sh.worksheet(STOCK).get_all_values(value_render_option="UNFORMATTED_VALUE")
        settings = sh.worksheet(SETTINGS).get(f"{COMMISSION_CELL}:{NOTIFY_CELL}",
                                              value_render_option="UNFORMATTED_VALUE")
        return parse_snapshot(journal_rows, goods_rows, stock_rows, list(settings), ws.row_count)

    def _write_sync(self, plan: Plan) -> None:
        ws = self._book().worksheet(JOURNAL)
        if plan.last_row > ws.row_count:
            ws.add_rows(max(500, plan.last_row - ws.row_count))
        ws.batch_update(plan.writes, value_input_option="USER_ENTERED")

    async def sync_once(self) -> SyncReport:
        async with self._lock:
            now = dt.datetime.now()
            orders = await self.api.recent_orders(since=max(self.since, now - LOOKBACK))
            snap = await asyncio.to_thread(self._snapshot_sync)
            fresh = select_new_orders(snap, orders, self.since)
            if fresh:
                await self.api.fill_lines(fresh)
            plan = plan_sync(snap, orders, self.since)
            if plan.writes:
                await asyncio.to_thread(self._write_sync, plan)
            categories = {r.article: r.line.category
                          for n in plan.new_orders for r in n.lines if r.line.category}
            if categories:
                try:
                    await asyncio.to_thread(apply_kaspi_categories, self._book(), categories)
                except Exception:
                    log.exception("Не удалось обновить категории Kaspi")
            log.info("Kaspi: заказов в окне %d, записано новых %d, отмен %d, без сопоставления SKU %d",
                     len(orders), len(plan.new_orders), len(plan.cancelled), len(plan.unmapped))
            return SyncReport(plan.new_orders, plan.cancelled, plan.unmapped, snap.notify)

    async def map_kaspi_sku(self, kaspi_sku: str, article: str) -> bool:
        """Дописать kaspi_sku в «Товары»!Kaspi SKU строки с этим артикулом
        (через запятую, если там уже что-то есть). False, если артикул не найден."""
        kaspi_sku, article = kaspi_sku.strip(), article.strip()

        def _write() -> bool:
            ws = self._book().worksheet(GOODS)
            rows = ws.get_all_values()
            head = [h.strip() for h in rows[0]]
            gi_art, gi_kaspi = head.index("ID"), head.index("Артикул")
            for n, r in enumerate(rows[1:], start=2):
                r = r + [""] * (len(head) - len(r))
                if r[gi_art].strip().lower() != article.lower():
                    continue
                current = _split_skus(r[gi_kaspi])
                if kaspi_sku in current:
                    return True
                value = ", ".join(current + [kaspi_sku])
                # RAW: столбец текстовый, SKU не должен превратиться в число
                ws.update(range_name=f"{col_letter(gi_kaspi + 1)}{n}", values=[[value]],
                          value_input_option="RAW")
                return True
            return False
        return await asyncio.to_thread(_write)

    async def notifications_enabled(self) -> bool:
        def _read() -> bool:
            vals = self._book().worksheet(SETTINGS).get(NOTIFY_CELL)
            value = vals[0][0] if vals and vals[0] else ""
            return str(value).strip().lower() not in ("нет", "no", "false", "0")
        return await asyncio.to_thread(_read)

    async def set_notifications(self, enabled: bool) -> None:
        def _write() -> None:
            self._book().worksheet(SETTINGS).update(
                range_name=NOTIFY_CELL, values=[["Да" if enabled else "Нет"]],
                value_input_option="USER_ENTERED")
        await asyncio.to_thread(_write)
