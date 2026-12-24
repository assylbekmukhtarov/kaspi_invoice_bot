"""Общий доступ к листам Google Таблицы учёта: чтение по заголовкам и безопасное
дописывание строк.

Главное правило таблицы: во многих столбцах вторая строка содержит ARRAYFORMULA,
которая заполняет весь столбец. Любое значение в таком столбце (даже пустая
строка) ломает формулу (#REF!). Поэтому `append_rows` сначала читает формулы
второй строки и отказывается писать в эти столбцы.

Все функции синхронные внутри и вызываются из бота через `asyncio.to_thread`
(обёртки `a*` ниже делают это сами).
"""
from __future__ import annotations

import asyncio
import datetime as dt
from dataclasses import dataclass, field

JOURNAL = "Движения"
GOODS = "Товары"
STOCK = "Остатки"
SETTINGS = "Настройки"
PURCHASES = "Заказы поставщикам"

# Себестоимость за штуку, зафиксированная в строке журнала в момент записи.
# Формула «Себестоимость, ₸» берёт её, а если ячейка пуста — текущую цену из «Товаров».
# Так новая закупочная цена не меняет себестоимость прошлых продаж.
COST_HEADER = "Себестоимость за шт (зафикс.), ₸"
GOODS_COST_HEADER = "Себестоимость, ₸"

# Дата в Google Sheets (UNFORMATTED_VALUE) — число дней от 30.12.1899.
_EPOCH = dt.date(1899, 12, 30)


def sheet_date(value) -> dt.date | None:
    """Значение ячейки с датой -> date. Понимает число (серийная дата) и 'дд.мм.гггг'."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return _EPOCH + dt.timedelta(days=int(value))
    text = str(value).strip()
    for fmt in ("%d.%m.%Y", "%Y-%m-%d", "%d.%m.%y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None


def to_number(value) -> float:
    """Число из ячейки: 1260, '1 260 ₸', '0,5' -> float; пусто/текст -> 0."""
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = "".join(ch for ch in str(value) if ch.isdigit() or ch in ",.-")
    if not cleaned or cleaned in "-.,":
        return 0.0
    try:
        return float(cleaned.replace(",", "."))
    except ValueError:
        return 0.0


def col_letter(n: int) -> str:
    """1 -> A, 27 -> AA."""
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def _open(sheet_id: str, key_file: str):
    import gspread
    return gspread.service_account(filename=key_file).open_by_key(sheet_id)


# ---------- чтение ----------

def read_rows(sheet_id: str, key_file: str, sheet: str) -> list[dict]:
    """Строки листа как словари {заголовок: значение} (UNFORMATTED_VALUE).

    В каждый словарь добавлен ключ "_row" — номер строки на листе (1-based).
    Полностью пустые строки пропускаются.
    """
    ws = _open(sheet_id, key_file).worksheet(sheet)
    values = ws.get_all_values(value_render_option="UNFORMATTED_VALUE")
    if not values:
        return []
    head = [str(h).strip() for h in values[0]]
    out = []
    for n, r in enumerate(values[1:], start=2):
        if not any(v not in ("", None) for v in r):
            continue
        r = list(r) + [""] * (len(head) - len(r))
        d = {h: r[i] for i, h in enumerate(head) if h}
        d["_row"] = n
        out.append(d)
    return out


async def aread_rows(sheet_id: str, key_file: str, sheet: str) -> list[dict]:
    return await asyncio.to_thread(read_rows, sheet_id, key_file, sheet)


def read_cells(sheet_id: str, key_file: str, sheet: str, a1: str) -> list[list]:
    ws = _open(sheet_id, key_file).worksheet(sheet)
    return ws.get(a1, value_render_option="UNFORMATTED_VALUE")


# ---------- запись ----------

class FormulaColumnError(RuntimeError):
    pass


def _layout(ws) -> tuple[dict[str, int], set[int], int]:
    """(заголовок -> номер столбца, столбцы с формулой во 2-й строке, последняя занятая строка)."""
    head = ws.row_values(1)
    cols = {str(h).strip(): i for i, h in enumerate(head, start=1) if str(h).strip()}
    row2 = ws.get("2:2", value_render_option="FORMULA")
    row2 = row2[0] if row2 else []
    formula_cols = {i for i, v in enumerate(row2, start=1) if isinstance(v, str) and v.startswith("=")}
    # Последняя строка с данными — по первому столбцу ввода (обычно A).
    first_input = min((c for c in cols.values() if c not in formula_cols), default=1)
    col_vals = ws.col_values(first_input)
    last = len(col_vals)
    return cols, formula_cols, max(last, 1)


def append_rows(sheet_id: str, key_file: str, sheet: str, rows: list[dict],
                value_input_option: str = "USER_ENTERED") -> list[int]:
    """Дописать строки в конец листа. Каждая строка — {заголовок: значение}.

    Пишет только в перечисленные столбцы, по одной ячейке, поэтому соседние
    столбцы с формулами не затрагиваются. Неизвестный заголовок или столбец с
    формулой -> исключение, ничего не записано. Возвращает номера строк.
    """
    if not rows:
        return []
    ws = _open(sheet_id, key_file).worksheet(sheet)
    cols, formula_cols, last = _layout(ws)
    data = []
    numbers = []
    for i, row in enumerate(rows):
        n = last + 1 + i
        numbers.append(n)
        for header, value in row.items():
            if value is None:
                continue
            if header not in cols:
                raise KeyError(f"На листе «{sheet}» нет столбца «{header}»")
            c = cols[header]
            if c in formula_cols:
                raise FormulaColumnError(f"Столбец «{header}» на листе «{sheet}» считается формулой")
            data.append({"range": f"{col_letter(c)}{n}", "values": [[value]]})
    if numbers[-1] > ws.row_count:
        ws.add_rows(max(500, numbers[-1] - ws.row_count))
    ws.batch_update(data, value_input_option=value_input_option)
    return numbers


async def aappend_rows(sheet_id: str, key_file: str, sheet: str, rows: list[dict],
                       value_input_option: str = "USER_ENTERED") -> list[int]:
    return await asyncio.to_thread(append_rows, sheet_id, key_file, sheet, rows, value_input_option)


def update_cells(sheet_id: str, key_file: str, sheet: str, updates: list[tuple[int, str, object]],
                 value_input_option: str = "USER_ENTERED") -> None:
    """Точечно записать значения: [(номер строки, заголовок, значение), ...].
    Те же проверки, что в append_rows (нельзя писать в столбцы с формулами)."""
    if not updates:
        return
    ws = _open(sheet_id, key_file).worksheet(sheet)
    cols, formula_cols, _ = _layout(ws)
    data = []
    for n, header, value in updates:
        if header not in cols:
            raise KeyError(f"На листе «{sheet}» нет столбца «{header}»")
        c = cols[header]
        if c in formula_cols:
            raise FormulaColumnError(f"Столбец «{header}» на листе «{sheet}» считается формулой")
        data.append({"range": f"{col_letter(c)}{n}", "values": [[value]]})
    ws.batch_update(data, value_input_option=value_input_option)


async def aupdate_cells(sheet_id: str, key_file: str, sheet: str, updates: list[tuple[int, str, object]],
                        value_input_option: str = "USER_ENTERED") -> None:
    await asyncio.to_thread(update_cells, sheet_id, key_file, sheet, updates, value_input_option)


# ---------- журнал «Движения» ----------

@dataclass
class Movement:
    """Одна строка журнала. Пустые поля не записываются."""
    date: dt.date
    type: str                       # Приход, Продажа, Возврат, Списание, Корректировка, Отмена
    product_id: str                 # наш ID (c28)
    qty: float                      # для Корректировки со знаком
    channel: str = ""               # Магазин / Kaspi (для продаж)
    discount: float | None = None   # скидка за шт
    price: float | None = None      # своя цена за шт
    delivery: float | None = None   # доставка Kaspi
    comment: str = ""
    kaspi_order: str = ""
    supplier_order: str = ""
    cost: float | None = None       # себестоимость за шт на момент записи (None — подставит append_movements)

    def as_row(self) -> dict:
        row = {
            "Дата": self.date.strftime("%d.%m.%Y"),
            "Тип": self.type,
            "ID": self.product_id,
            "Кол-во, шт": _plain(self.qty),
        }
        if self.channel:
            row["Канал"] = self.channel
        if self.discount is not None:
            row["Скидка за шт, ₸"] = _plain(self.discount)
        if self.price is not None:
            row["Своя цена за шт, ₸"] = _plain(self.price)
        if self.delivery is not None:
            row["Доставка Kaspi, ₸"] = _plain(self.delivery)
        if self.comment:
            row["Комментарий"] = self.comment
        if self.kaspi_order:
            row["Номер заказа Kaspi"] = self.kaspi_order
        if self.supplier_order:
            row["Заказ поставщику"] = self.supplier_order
        if self.cost is not None and self.cost > 0:
            row[COST_HEADER] = _plain(self.cost)
        return row


def _plain(x: float):
    x = float(x)
    return int(x) if x.is_integer() else round(x, 2)


def goods_costs(goods_rows: list[dict]) -> dict[str, float]:
    """{ID: себестоимость за шт} из строк «Товаров» (только заполненные, > 0)."""
    out = {}
    for g in goods_rows:
        pid = str(g.get("ID", "")).strip()
        cost = to_number(g.get(GOODS_COST_HEADER, ""))
        if pid and cost > 0:
            out[pid] = cost
    return out


def plan_cost_freeze(journal_rows: list[dict], costs: dict[str, float]) -> list[tuple[int, str, object]]:
    """Строки журнала с товаром, но без зафиксированной себестоимости -> записать текущую.

    Если себестоимость товара ещё неизвестна, строку не трогаем: зафиксируем, когда её заполнят.
    """
    updates = []
    for r in journal_rows:
        pid = str(r.get("ID", "")).strip()
        if not pid or str(r.get(COST_HEADER, "")).strip():
            continue
        cost = costs.get(pid)
        if cost:
            updates.append((r["_row"], COST_HEADER, _plain(cost)))
    return updates


def freeze_missing_costs(sheet_id: str, key_file: str) -> int:
    """Зафиксировать себестоимость во всех строках журнала, где её ещё нет. Возвращает число строк."""
    costs = goods_costs(read_rows(sheet_id, key_file, GOODS))
    updates = plan_cost_freeze(read_rows(sheet_id, key_file, JOURNAL), costs)
    if updates:
        update_cells(sheet_id, key_file, JOURNAL, updates, value_input_option="RAW")
    return len(updates)


async def cost_freeze_loop(sheet_id: str, key_file: str, interval: int = 120) -> None:
    """Фоном фиксирует себестоимость в строках, добавленных вручную прямо в таблице."""
    import logging
    log = logging.getLogger(__name__)
    while True:
        try:
            n = await asyncio.to_thread(freeze_missing_costs, sheet_id, key_file)
            if n:
                log.info("Зафиксирована себестоимость в %d строках журнала", n)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Не удалось зафиксировать себестоимость")
        await asyncio.sleep(interval)


async def append_movements(sheet_id: str, key_file: str, items: list[Movement]) -> list[int]:
    """Дописать строки в «Движения». Возвращает номера записанных строк.

    Себестоимость за шт, если не задана в Movement, берётся текущая из «Товаров»
    и фиксируется в строке.
    """
    if any(m.cost is None for m in items):
        costs = goods_costs(await aread_rows(sheet_id, key_file, GOODS))
        for m in items:
            if m.cost is None:
                m.cost = costs.get(m.product_id)
    return await aappend_rows(sheet_id, key_file, JOURNAL, [m.as_row() for m in items])
