"""Инвентаризация (пересчёт товара): модель сессии, разбор строк ввода, итог и
запись корректировок в журнал «Движения».

Логика здесь чистая (без Telegram и без сети), кроме двух асинхронных помощников
внизу: `load_costs` (чтение себестоимости) и `apply_session` (запись).

Расхождение считается как «факт − учёт на момент подсчёта», поэтому продажи,
прошедшие во время пересчёта, не искажают результат. Непосчитанные товары не
трогаются вовсе.
"""
from __future__ import annotations

import datetime as dt
import html
import re
from dataclasses import dataclass, field

from .inventory import format_money, format_qty
from .sheet_journal import GOODS, Movement, aread_rows, append_movements, to_number

MOVEMENT_TYPE = "Корректировка"
COST_HEADER = "Себестоимость, ₸"
# Больше этого — почти наверняка случайно отсканированный штрих-код, а не количество.
MAX_QTY = 100_000
# Сколько строк расхождений показывать в итоге каждого знака (ограничение длины сообщения).
SUMMARY_MAX_LINES = 30

_QTY_RE = re.compile(r"^\d+(?:[.,]\d+)?$")
# «<товар> <число>», допускаются разделители «:», «=», «*», «×» и хвост «шт».
_LINE_RE = re.compile(
    r"^(?P<token>.+?)[\s:=*×]+(?P<qty>\d+(?:[.,]\d+)?)\s*(?:шт\.?)?$", re.IGNORECASE)


# ---------- разбор ввода ----------

def parse_qty(text: str) -> float | None:
    """'5', '5,0', '2.5', '5 шт' -> число; иначе None. Отрицательные не принимаются."""
    t = (text or "").strip().lower()
    t = re.sub(r"\s*шт\.?$", "", t).strip()
    if not _QTY_RE.match(t):
        return None
    return float(t.replace(",", "."))


def parse_line(line: str) -> tuple[str, float | None] | None:
    """Строка ввода -> (товар, количество или None). Пустая строка -> None.

    Строка только из цифр — это товар (штрих-код со сканера или ID), а не
    количество. «<товар> <число>» — товар и количество.
    """
    text = " ".join((line or "").split())
    if not text:
        return None
    m = _LINE_RE.match(text)
    if m and m.group("token").strip():
        return m.group("token").strip(), float(m.group("qty").replace(",", "."))
    return text, None


def parse_lines(text: str) -> list[tuple[str, float | None]]:
    return [p for p in (parse_line(x) for x in (text or "").splitlines()) if p is not None]


# ---------- сессия ----------

@dataclass
class Count:
    product_id: str
    name: str
    book: float      # остаток по учёту в момент подсчёта
    fact: float      # посчитано фактически

    @property
    def diff(self) -> float:
        return self.fact - self.book


@dataclass
class CountResult:
    count: Count
    previous: Count | None = None   # прошлый подсчёт, если он был заменён или к нему прибавили
    added: bool = False             # True — прибавили к прошлому, False — заменили/новый


@dataclass
class Session:
    """Одна инвентаризация одного пользователя. Живёт в памяти процесса."""
    user_id: int
    started: dt.date = field(default_factory=dt.date.today)
    counts: dict[str, Count] = field(default_factory=dict)
    # Растёт при каждом изменении: по нему видно, что после отправки владельцу что-то досчитали.
    version: int = 0
    # Для кнопки «➕ Прибавить»: товар -> подсчёт, который заменили последним вводом.
    replaced: dict[str, Count] = field(default_factory=dict)
    # Ожидание ответа: товар без количества или выбор из нескольких.
    pending_id: str | None = None
    pending_name: str = ""
    pending_book: float = 0.0
    pending_qty: float | None = None
    # True — показан выбор из нескольких товаров (pending_qty — количество из той строки, если было).
    choosing: bool = False

    def set_count(self, product_id: str, name: str, book: float, qty: float,
                  add: bool = False) -> CountResult:
        """Записать подсчёт. Повторный подсчёт заменяет прошлый; add=True — прибавляет.

        При замене учёт берётся текущий (это новый пересчёт). При прибавлении
        остаётся учёт первого подсчёта: товар просто нашли ещё в одном месте.
        """
        prev = self.counts.get(product_id)
        self.version += 1
        if add and prev is not None:
            cur = Count(product_id, name or prev.name, prev.book, prev.fact + qty)
            self.counts[product_id] = cur
            self.replaced.pop(product_id, None)
            return CountResult(cur, prev, added=True)
        cur = Count(product_id, name, book, qty)
        self.counts[product_id] = cur
        if prev is not None:
            self.replaced[product_id] = prev
        else:
            self.replaced.pop(product_id, None)
        return CountResult(cur, prev, added=False)

    def convert_to_add(self, product_id: str) -> CountResult | None:
        """Кнопка «➕ Прибавить»: последний ввод не заменяет прошлый подсчёт, а прибавляется к нему.

        None, если прибавлять не к чему (подсчёт не заменялся или уже прибавлен).
        """
        prev = self.replaced.pop(product_id, None)
        cur = self.counts.get(product_id)
        if prev is None or cur is None:
            return None
        self.version += 1
        merged = Count(product_id, cur.name, prev.book, prev.fact + cur.fact)
        self.counts[product_id] = merged
        return CountResult(merged, prev, added=True)

    def clear_pending(self) -> None:
        self.pending_id, self.pending_name, self.pending_book, self.pending_qty = None, "", 0.0, None
        self.choosing = False


# ---------- итог ----------

@dataclass
class Summary:
    counted: int
    matched: int
    shortages: list[Count]          # факт < учёта, самые большие недостачи первыми
    surpluses: list[Count]          # факт > учёта, самые большие излишки первыми
    shortage_units: float
    surplus_units: float
    shortage_value: float           # по себестоимости, только по товарам с известной себестоимостью
    surplus_value: float
    unknown_cost: list[str]         # ID товаров с расхождением, но без себестоимости


def summarize(session: Session, costs: dict[str, float | None] | None = None) -> Summary:
    costs = costs or {}
    counts = list(session.counts.values())
    shortages = sorted((c for c in counts if c.diff < 0), key=lambda c: c.diff)
    surpluses = sorted((c for c in counts if c.diff > 0), key=lambda c: -c.diff)
    s_val = p_val = 0.0
    unknown = []
    for c in shortages + surpluses:
        cost = costs.get(c.product_id)
        if cost is None:
            unknown.append(c.product_id)
            continue
        if c.diff < 0:
            s_val += -c.diff * cost
        else:
            p_val += c.diff * cost
    return Summary(
        counted=len(counts),
        matched=len(counts) - len(shortages) - len(surpluses),
        shortages=shortages,
        surpluses=surpluses,
        shortage_units=sum(-c.diff for c in shortages),
        surplus_units=sum(c.diff for c in surpluses),
        shortage_value=s_val,
        surplus_value=p_val,
        unknown_cost=unknown,
    )


def format_diff(x: float) -> str:
    if x > 0:
        return f"+{format_qty(x)}"
    if x < 0:
        return f"−{format_qty(-x)}"
    return "0"


def format_count(c: Count) -> str:
    """«c28 · ESSE BLUE: по учёту 1, факт 5 → +4» (HTML)."""
    tail = format_diff(c.diff) if c.diff else "сходится ✓"
    return (f"<b>{html.escape(c.product_id)}</b> · {html.escape(c.name or 'без названия')}: "
            f"по учёту {format_qty(c.book)}, факт {format_qty(c.fact)} → {tail}")


def _money_note(rows: list[Count], value: float, unknown: set[str]) -> str:
    """« на 4 572 ₸» с пометкой, если у части товаров нет себестоимости."""
    if not rows:
        return ""
    missing = sum(1 for c in rows if c.product_id in unknown)
    if missing == len(rows):
        return " (сумма неизвестна: нет себестоимости)"
    note = f" на {format_money(value)}"
    if missing:
        note += f" (без {missing} тов. без себестоимости)"
    return note


def format_summary(s: Summary, show_money: bool = True) -> str:
    """Текст итога (HTML). Без show_money суммы по себестоимости не показываются (для продавца)."""
    lines = [f"📋 Посчитано товаров: <b>{s.counted}</b>, сходится: {s.matched}."]
    for title, rows in (("Недостача", s.shortages), ("Излишек", s.surpluses)):
        if not rows:
            continue
        lines.append(f"\n<b>{title}:</b>")
        for c in rows[:SUMMARY_MAX_LINES]:
            lines.append(f"{html.escape(c.product_id)} · {html.escape(c.name or 'без названия')}: "
                         f"{format_qty(c.book)} → {format_qty(c.fact)} ({format_diff(c.diff)})")
        if len(rows) > SUMMARY_MAX_LINES:
            lines.append(f"… и ещё {len(rows) - SUMMARY_MAX_LINES}")
    if not s.shortages and not s.surpluses and s.counted:
        lines.append("Расхождений нет.")
    lines.append("")
    short = f"Недостача: <b>{format_qty(s.shortage_units)} шт</b>"
    surplus = f"Излишек: <b>{format_qty(s.surplus_units)} шт</b>"
    if show_money:
        unknown = set(s.unknown_cost)
        short += _money_note(s.shortages, s.shortage_value, unknown)
        surplus += _money_note(s.surpluses, s.surplus_value, unknown)
    lines += [short, surplus]
    if show_money and s.unknown_cost:
        ids = ", ".join(html.escape(x) for x in s.unknown_cost[:15])
        more = f" и ещё {len(s.unknown_cost) - 15}" if len(s.unknown_cost) > 15 else ""
        lines.append(f"Без себестоимости (в суммы не вошли): {ids}{more}")
    lines.append("\nНепосчитанные товары не меняются.")
    return "\n".join(lines)


def corrections(session: Session, date: dt.date) -> list[Movement]:
    """Строки «Корректировка» для журнала: по одной на товар с ненулевым расхождением."""
    comment = f"Инвентаризация {date.strftime('%d.%m.%Y')}"
    return [Movement(date, MOVEMENT_TYPE, c.product_id, c.diff, comment=comment)
            for c in session.counts.values() if c.diff != 0]


def parse_costs(rows: list[dict]) -> dict[str, float | None]:
    """Строки листа «Товары» -> {ID: себестоимость или None, если не заполнена}."""
    out: dict[str, float | None] = {}
    for r in rows:
        pid = str(r.get("ID", "")).strip()
        if not pid:
            continue
        raw = r.get(COST_HEADER, "")
        out[pid] = None if raw in ("", None) or (isinstance(raw, str) and not raw.strip()) \
            else to_number(raw)
    return out


# ---------- ввод-вывод ----------

async def load_costs(sheet_id: str, key_file: str) -> dict[str, float | None]:
    return parse_costs(await aread_rows(sheet_id, key_file, GOODS))


async def apply_session(sheet_id: str, key_file: str, session: Session,
                        date: dt.date | None = None) -> int:
    """Записать корректировки в «Движения». Возвращает число записанных строк."""
    rows = corrections(session, date or dt.date.today())
    if not rows:
        return 0
    return len(await append_movements(sheet_id, key_file, rows))
