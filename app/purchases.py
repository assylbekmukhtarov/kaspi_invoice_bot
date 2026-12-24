"""Приход товара и заказы поставщикам: чистая логика и тонкие обёртки над таблицей.

Лист «Заказы поставщикам»: одна строка = один товар заказа, номер заказа
(П-1, П-2 ...) повторяется. Бот пишет только столбцы ввода (номер, дата,
поставщик, ID, заказано, цена, «Закрыт», комментарий). «Пришло», «Не пришло» и
«Статус» считают формулы таблицы по строкам «Приход» в «Движения» со столбцом
«Заказ поставщику».

Всё, что не обращается к сети, вынесено в чистые функции — их проверяют тесты.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass, field

from .sheet_journal import (
    GOODS, PURCHASES, Movement, aappend_rows, aread_rows, append_movements, aupdate_cells,
    sheet_date, to_number,
)

# Заголовки листа «Заказы поставщикам».
H_NUMBER = "Номер заказа"
H_DATE = "Дата заказа"
H_SUPPLIER = "Поставщик"
H_ID = "ID"
H_NAME = "Название"
H_ORDERED = "Заказано, шт"
H_PRICE = "Цена закупа за шт, ₸"
H_RECEIVED = "Пришло, шт"
H_MISSING = "Не пришло, шт"
H_STATUS = "Статус"
H_CLOSED = "Закрыт"
H_COMMENT = "Комментарий"

# Лист «Товары».
H_COST = "Себестоимость, ₸"

CLOSED_MARK = "Да"
QUICK_COMMENT = "Быстрый приход"

_ORDER_RE = re.compile(r"^\s*[ПпPp]\s*-?\s*(\d+)\s*$")
# Что можно приписать к числу: валюта и единицы.
_NUM_JUNK = re.compile(r"(₸|тг\.?|тенге|шт\.?|руб\.?)", re.IGNORECASE)


# ---------- разбор ввода ----------

def parse_number(text: str) -> float | None:
    """'1 260', '1260,5', '1260₸', '5шт' -> число; мусор -> None.

    Пробелы (в том числе неразрывные) считаются разделителями тысяч,
    запятая — десятичным разделителем (локаль ru_RU).
    """
    if text is None:
        return None
    s = _NUM_JUNK.sub("", str(text))
    s = re.sub(r"[\s  ]+", "", s).replace(",", ".")
    if not re.fullmatch(r"\d+(\.\d+)?", s):
        return None
    return float(s)


@dataclass
class ParsedLine:
    lineno: int        # номер строки в сообщении (с 1)
    raw: str           # строка как есть
    token: str         # товар: ID, артикул или штрих-код
    qty: float
    price: float | None = None


@dataclass
class LineError:
    lineno: int
    raw: str
    reason: str


def parse_lines(text: str, price: str = "none") -> tuple[list[ParsedLine], list[LineError]]:
    """Разобрать строки вида `<товар> <кол-во> [цена]`.

    price: "required" — цена обязательна (заказ поставщику),
           "optional" — можно указать (быстрый приход),
           "none"     — цены быть не должно (приём по заказу).
    Цена — всё после количества, поэтому «c28 5 1 260» даёт цену 1260.
    """
    lines: list[ParsedLine] = []
    errors: list[LineError] = []
    for n, raw in enumerate((text or "").splitlines(), start=1):
        raw = raw.strip()
        if not raw:
            continue
        parts = raw.split()
        if len(parts) < 2:
            errors.append(LineError(n, raw, "нужно указать товар и количество"))
            continue
        token, qty_text, rest = parts[0], parts[1], parts[2:]
        qty = parse_number(qty_text)
        if qty is None or qty <= 0:
            errors.append(LineError(n, raw, "количество должно быть числом больше нуля"))
            continue
        value: float | None = None
        if rest:
            if price == "none":
                errors.append(LineError(n, raw, "лишнее в конце строки: нужно только товар и количество"))
                continue
            value = parse_number(" ".join(rest))
            if value is None:
                errors.append(LineError(n, raw, "цена закупа должна быть числом"))
                continue
        elif price == "required":
            errors.append(LineError(n, raw, "не указана цена закупа"))
            continue
        lines.append(ParsedLine(n, raw, token, qty, value))
    return lines, errors


def match_exact(token: str, items: list) -> list:
    """Из результатов поиска оставить только точные совпадения по ID, артикулу или штрих-коду."""
    q = (token or "").strip().lower()
    if not q:
        return []
    out, seen = [], set()
    for it in items:
        keys = {(getattr(it, a, "") or "").strip().lower() for a in ("sku", "kaspi_sku", "barcode")}
        if q in keys and it.sku not in seen:
            seen.add(it.sku)
            out.append(it)
    return out


def merge_lines(lines: list[tuple[str, float, float | None]]) -> tuple[list[tuple[str, float, float | None]], list[str]]:
    """Сложить повторы одного товара. [(ID, кол-во, цена)] -> (объединённые, ID с разной ценой).

    В заказе один товар — одна строка (формула «Пришло» считает по паре заказ+ID).
    Если цена у повторов разная, товар попадает во второй список (это ошибка ввода).
    """
    merged: dict[str, list] = {}
    conflicts: list[str] = []
    for pid, qty, price in lines:
        if pid in merged:
            cur = merged[pid]
            if price is not None and cur[2] is not None and abs(price - cur[2]) > 1e-9:
                if pid not in conflicts:
                    conflicts.append(pid)
                continue
            cur[1] += qty
            if cur[2] is None:
                cur[2] = price
        else:
            merged[pid] = [pid, qty, price]
    return [tuple(v) for v in merged.values()], conflicts


# ---------- заказы поставщикам ----------

def order_number(n: int) -> str:
    return f"П-{n}"


def order_index(number) -> int | None:
    """'П-12' -> 12; не номер -> None."""
    m = _ORDER_RE.match(str(number or ""))
    return int(m.group(1)) if m else None


def next_order_number(rows: list[dict]) -> str:
    """П-<наибольший существующий + 1>; пустой лист -> П-1."""
    nums = [order_index(r.get(H_NUMBER)) for r in rows]
    return order_number(max([n for n in nums if n is not None], default=0) + 1)


def build_order_rows(number: str, date: dt.date, supplier: str,
                     lines: list[tuple[str, float, float | None]], comment: str = "") -> list[dict]:
    """Строки для листа «Заказы поставщикам» (только столбцы ввода)."""
    out = []
    for pid, qty, price in lines:
        row = {
            H_NUMBER: number,
            H_DATE: date.strftime("%d.%m.%Y"),
            H_SUPPLIER: supplier,
            H_ID: pid,
            H_ORDERED: _plain(qty),
            H_PRICE: _plain(price or 0),
        }
        if comment:
            row[H_COMMENT] = comment
        out.append(row)
    return out


@dataclass
class OrderLine:
    row: int
    product_id: str
    name: str
    ordered: float
    price: float
    received: float

    @property
    def missing(self) -> float:
        return max(0.0, self.ordered - self.received)


@dataclass
class Order:
    number: str
    date: dt.date | None
    supplier: str
    closed: bool
    lines: list[OrderLine] = field(default_factory=list)

    @property
    def index(self) -> int:
        return order_index(self.number) or 0

    @property
    def missing(self) -> float:
        return sum(l.missing for l in self.lines)

    @property
    def missing_sum(self) -> float:
        return sum(l.missing * l.price for l in self.lines)

    @property
    def is_open(self) -> bool:
        return not self.closed and self.missing > 0

    def line(self, product_id: str) -> OrderLine | None:
        pid = product_id.strip().lower()
        for l in self.lines:
            if l.product_id.lower() == pid:
                return l
        return None


def _is_closed(value) -> bool:
    return str(value or "").strip().lower() in ("да", "yes", "true", "1")


def group_orders(rows: list[dict]) -> list[Order]:
    """Строки листа -> заказы (в порядке появления). Строки без номера или ID пропускаются.

    «Пришло» берётся из формулы листа; «Не пришло» считаем сами как заказано − пришло
    (не меньше нуля), чтобы не зависеть от формата ячеек.
    Заказ закрыт, если «Закрыт = Да» хотя бы в одной его строке.
    """
    orders: dict[str, Order] = {}
    for r in rows:
        number = str(r.get(H_NUMBER) or "").strip()
        pid = str(r.get(H_ID) or "").strip()
        if not number or not pid:
            continue
        o = orders.get(number)
        if o is None:
            o = orders[number] = Order(number, sheet_date(r.get(H_DATE)),
                                       str(r.get(H_SUPPLIER) or "").strip(), False)
        if _is_closed(r.get(H_CLOSED)):
            o.closed = True
        o.lines.append(OrderLine(
            row=int(r.get("_row") or 0),
            product_id=pid,
            name=str(r.get(H_NAME) or "").strip(),
            ordered=to_number(r.get(H_ORDERED)),
            price=to_number(r.get(H_PRICE)),
            received=to_number(r.get(H_RECEIVED)),
        ))
    return list(orders.values())


def open_orders(rows: list[dict]) -> list[Order]:
    """Незакрытые заказы, по которым ещё что-то ждём, — от новых к старым."""
    return sorted((o for o in group_orders(rows) if o.is_open), key=lambda o: -o.index)


def find_order(rows: list[dict], number: str) -> Order | None:
    """Заказ по номеру; «п-12», «П-12» и «P-12» считаются одним номером."""
    want = order_index(number)
    for o in group_orders(rows):
        if o.number == number or (want is not None and order_index(o.number) == want):
            return o
    return None


@dataclass
class Shortages:
    orders: list[Order]          # только строки с недопоставкой
    units: float
    total: float                 # по цене закупа


def shortages(rows: list[dict]) -> Shortages:
    """Недопоставки: строки «Не пришло» > 0 в незакрытых заказах, по заказам (старые первыми)."""
    result: list[Order] = []
    for o in sorted(group_orders(rows), key=lambda o: o.index):
        if o.closed:
            continue
        lines = [l for l in o.lines if l.missing > 0]
        if lines:
            result.append(Order(o.number, o.date, o.supplier, o.closed, lines))
    units = sum(o.missing for o in result)
    total = sum(o.missing_sum for o in result)
    return Shortages(result, units, total)


def close_updates(order: Order) -> list[tuple[int, str, object]]:
    """Ячейки для закрытия заказа: «Закрыт» = Да во всех его строках."""
    return [(l.row, H_CLOSED, CLOSED_MARK) for l in order.lines if l.row]


# ---------- приход ----------

@dataclass
class ReceiptLine:
    product_id: str
    name: str
    qty: float          # пришло сейчас
    missing_before: float
    price: float

    @property
    def over(self) -> float:
        """Сколько пришло сверх ожидаемого."""
        return max(0.0, self.qty - self.missing_before)

    @property
    def missing_after(self) -> float:
        return max(0.0, self.missing_before - self.qty)


def plan_full_receipt(order: Order) -> dict[str, float]:
    """«Всё пришло»: принять всё, чего не хватает."""
    return {l.product_id: l.missing for l in order.lines if l.missing > 0}


def plan_receipt(order: Order, received: dict[str, float]) -> list[ReceiptLine]:
    """Что принимаем по заказу. Товары не из заказа и нулевые количества отбрасываются."""
    out = []
    for pid, qty in received.items():
        line = order.line(pid)
        if line is None or qty <= 0:
            continue
        out.append(ReceiptLine(line.product_id, line.name, qty, line.missing, line.price))
    return out


def still_missing(order: Order, receipt: list[ReceiptLine]) -> list[tuple[OrderLine, float]]:
    """Чего не хватает после этой приёмки: [(строка заказа, сколько ещё ждём)]."""
    got = {r.product_id: r.qty for r in receipt}
    out = []
    for l in order.lines:
        left = max(0.0, l.missing - got.get(l.product_id, 0.0))
        if left > 0:
            out.append((l, left))
    return out


def receipt_comment(order: Order) -> str:
    return f"Поставка {order.number}, {order.supplier}" if order.supplier else f"Поставка {order.number}"


def receipt_movements(order: Order, receipt: list[ReceiptLine], date: dt.date) -> list[Movement]:
    comment = receipt_comment(order)
    # Себестоимость прихода фиксируем по цене закупа из заказа (если она указана).
    return [Movement(date, "Приход", r.product_id, r.qty, comment=comment, supplier_order=order.number,
                     cost=r.price if r.price and r.price > 0 else None)
            for r in receipt if r.qty > 0]


def quick_movements(lines: list[tuple[str, float, float | None]], date: dt.date) -> list[Movement]:
    return [Movement(date, "Приход", pid, qty, comment=QUICK_COMMENT,
                     cost=price if price and price > 0 else None)
            for pid, qty, price in lines if qty > 0]


def plan_cost_updates(goods_rows: list[dict], prices: dict[str, float | None]
                      ) -> tuple[list[tuple[int, str, object]], list[str]]:
    """Обновить «Себестоимость, ₸» на листе «Товары» до цены закупа.

    Только цены > 0 и только если себестоимость отличается.
    Возвращает (ячейки для aupdate_cells, ID, которых нет на листе «Товары»).
    """
    rows_by_id = {str(r.get("ID") or "").strip().lower(): r for r in goods_rows}
    updates, missing = [], []
    for pid, price in prices.items():
        if price is None or price <= 0:
            continue
        r = rows_by_id.get(pid.strip().lower())
        if r is None:
            missing.append(pid)
            continue
        if abs(to_number(r.get(H_COST)) - price) < 1e-9:
            continue
        updates.append((int(r["_row"]), H_COST, _plain(price)))
    return updates, missing


def _plain(x: float):
    x = float(x)
    return int(x) if x.is_integer() else round(x, 2)


# ---------- ввод-вывод (тонкие обёртки) ----------

async def read_purchase_rows(sheet_id: str, key_file: str) -> list[dict]:
    return await aread_rows(sheet_id, key_file, PURCHASES)


async def save_order(sheet_id: str, key_file: str, supplier: str,
                     lines: list[tuple[str, float, float | None]], date: dt.date | None = None) -> str:
    """Записать новый заказ. Номер берётся заново прямо перед записью. Возвращает номер."""
    rows = await read_purchase_rows(sheet_id, key_file)
    number = next_order_number(rows)
    await aappend_rows(sheet_id, key_file, PURCHASES,
                       build_order_rows(number, date or dt.date.today(), supplier, lines))
    return number


async def close_order(sheet_id: str, key_file: str, order: Order) -> None:
    await aupdate_cells(sheet_id, key_file, PURCHASES, close_updates(order))


async def write_receipt(sheet_id: str, key_file: str, movements: list[Movement],
                        prices: dict[str, float | None]) -> list[str]:
    """Записать приход и обновить себестоимость. Возвращает ID, не найденные в «Товары».

    Сначала журнал (это главное), потом себестоимость.
    """
    if movements:
        await append_movements(sheet_id, key_file, movements)
    if not any(p and p > 0 for p in prices.values()):
        return []
    goods = await aread_rows(sheet_id, key_file, GOODS)
    updates, missing = plan_cost_updates(goods, prices)
    if updates:
        await aupdate_cells(sheet_id, key_file, GOODS, updates)
    return missing
