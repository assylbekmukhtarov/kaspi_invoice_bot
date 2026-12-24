"""Ревизия за период: продажи по каналам, маржа, чистая прибыль, движения и недопоставки.

Только чистая логика без сети: на вход — строки листов «Движения» и
«Заказы поставщикам» (словари по заголовкам из `sheet_journal.read_rows`),
на выход — отчёт и готовый текст для Telegram (HTML).
"""
from __future__ import annotations

import calendar
import datetime as dt
import html
import re
from dataclasses import dataclass, field

from .inventory import format_money, format_qty
from .sheet_journal import sheet_date, to_number

# Казахстан — фиксированно UTC+5 (без zoneinfo: на Windows нет tzdata).
KZ_TZ = dt.timezone(dt.timedelta(hours=5))

SHOP = "Магазин"
KASPI = "Kaspi"
TOTAL = "Всего"
CHANNELS = (SHOP, KASPI, TOTAL)

SALE = "Продажа"
MOVE_TYPES = ("Приход", "Возврат", "Списание", "Корректировка")

OPEN_STATUSES = ("Ожидается", "Частично")
CLOSED_SHORT = "Закрыт, недопоставка"

DEFAULT_SUMMARY_TIME = (21, 0)


def kz_now() -> dt.datetime:
    return dt.datetime.now(KZ_TZ)


def kz_today() -> dt.date:
    return kz_now().date()


# ---------- отчёт ----------

@dataclass
class ChannelStats:
    rows: int = 0
    units: float = 0.0
    revenue: float = 0.0
    cost: float = 0.0
    tax: float = 0.0
    commission: float = 0.0
    delivery: float = 0.0
    net: float = 0.0

    @property
    def margin(self) -> float:
        return self.revenue - self.cost

    @property
    def margin_pct(self) -> float | None:
        return self.margin / self.revenue * 100 if self.revenue else None

    @property
    def net_pct(self) -> float | None:
        return self.net / self.revenue * 100 if self.revenue else None

    def add(self, other: "ChannelStats") -> None:
        for f in ("rows", "units", "revenue", "cost", "tax", "commission", "delivery", "net"):
            setattr(self, f, getattr(self, f) + getattr(other, f))


@dataclass
class MoveStats:
    rows: int = 0
    units: float = 0.0
    cost: float = 0.0


@dataclass
class ShortStats:
    orders: int = 0
    units: float = 0.0
    amount: float = 0.0


@dataclass
class Report:
    date_from: dt.date
    date_to: dt.date
    channels: dict[str, ChannelStats] = field(default_factory=lambda: {c: ChannelStats() for c in CHANNELS})
    top_categories: list[tuple[str, float]] = field(default_factory=list)
    zero_cost_sales: int = 0
    movements: dict[str, MoveStats] = field(default_factory=lambda: {t: MoveStats() for t in MOVE_TYPES})
    short_open: ShortStats = field(default_factory=ShortStats)
    short_closed: ShortStats = field(default_factory=ShortStats)


def _channel(value) -> str:
    """«Kaspi» в любом регистре -> Kaspi, всё остальное (в т.ч. пусто) -> Магазин."""
    return KASPI if "kaspi" in str(value or "").strip().lower() else SHOP


def build_report(journal_rows: list[dict], purchase_rows: list[dict],
                 date_from: dt.date, date_to: dt.date, top_n: int = 5) -> Report:
    """Собрать ревизию за период [date_from; date_to] включительно.

    Продажами считаются только строки «Продажа» (строки «Отмена» игнорируются).
    Денежные столбцы с формулами берутся из таблицы как есть.
    Недопоставки — по всем заказам поставщикам, без привязки к периоду.
    """
    rep = Report(date_from, date_to)
    categories: dict[str, float] = {}

    for r in journal_rows:
        d = sheet_date(r.get("Дата"))
        if d is None or not (date_from <= d <= date_to):
            continue
        typ = str(r.get("Тип", "")).strip()
        qty = to_number(r.get("Кол-во, шт"))
        cost = to_number(r.get("Себестоимость, ₸"))
        if typ == SALE:
            s = rep.channels[_channel(r.get("Канал"))]
            s.rows += 1
            s.units += qty
            s.revenue += to_number(r.get("Итого продажа, ₸"))
            s.cost += cost
            s.tax += to_number(r.get("Налог, ₸"))
            s.commission += to_number(r.get("Комиссия Kaspi, ₸"))
            s.delivery += to_number(r.get("Доставка Kaspi, ₸"))
            net = to_number(r.get("Чистыми, ₸"))
            s.net += net
            if cost == 0:
                rep.zero_cost_sales += 1
            cat = str(r.get("Категория", "")).strip() or "без категории"
            categories[cat] = categories.get(cat, 0.0) + net
        elif typ in rep.movements:
            m = rep.movements[typ]
            m.rows += 1
            m.units += qty
            m.cost += cost

    total = rep.channels[TOTAL]
    total.add(rep.channels[SHOP])
    total.add(rep.channels[KASPI])

    rep.top_categories = sorted(categories.items(), key=lambda kv: (-kv[1], kv[0]))[:top_n]

    open_orders: set[str] = set()
    closed_orders: set[str] = set()
    for r in purchase_rows:
        status = str(r.get("Статус", "")).strip()
        missing = to_number(r.get("Не пришло, шт"))
        if missing <= 0:
            continue
        amount = missing * to_number(r.get("Цена закупа за шт, ₸"))
        order = str(r.get("Номер заказа", "")).strip()
        if status in OPEN_STATUSES:
            target, orders = rep.short_open, open_orders
        elif status == CLOSED_SHORT:
            target, orders = rep.short_closed, closed_orders
        else:
            continue
        target.units += missing
        target.amount += amount
        orders.add(order)
    rep.short_open.orders = len(open_orders)
    rep.short_closed.orders = len(closed_orders)
    return rep


# ---------- периоды ----------

@dataclass(frozen=True)
class Period:
    date_from: dt.date
    date_to: dt.date

    @property
    def label(self) -> str:
        a, b = fmt_date(self.date_from), fmt_date(self.date_to)
        return a if a == b else f"{a} — {b}"


def fmt_date(d: dt.date) -> str:
    return d.strftime("%d.%m.%Y")


def period_today(today: dt.date) -> Period:
    return Period(today, today)


def period_yesterday(today: dt.date) -> Period:
    y = today - dt.timedelta(days=1)
    return Period(y, y)


def period_last_7_days(today: dt.date) -> Period:
    return Period(today - dt.timedelta(days=6), today)


def period_this_month(today: dt.date) -> Period:
    return Period(today.replace(day=1), today)


def period_prev_month(today: dt.date) -> Period:
    last = today.replace(day=1) - dt.timedelta(days=1)
    return Period(last.replace(day=1), last)


def period_month(year: int, month: int) -> Period:
    return Period(dt.date(year, month, 1), dt.date(year, month, calendar.monthrange(year, month)[1]))


PRESETS = {
    "today": period_today,
    "yesterday": period_yesterday,
    "7d": period_last_7_days,
    "month": period_this_month,
    "prev": period_prev_month,
}

_DATE_RE = re.compile(r"^(\d{1,2})\.(\d{1,2})(?:\.(\d{2}|\d{4}))?$")


def _parse_date(text: str, today: dt.date) -> dt.date:
    m = _DATE_RE.match(text.strip())
    if not m:
        raise ValueError(f"Не понял дату «{text.strip()}»")
    day, month, year = int(m.group(1)), int(m.group(2)), m.group(3)
    if year is None:
        y = today.year
    elif len(year) == 2:
        y = 2000 + int(year)
    else:
        y = int(year)
    try:
        return dt.date(y, month, day)
    except ValueError:
        raise ValueError(f"Такой даты нет: «{text.strip()}»") from None


def parse_period(text: str, today: dt.date) -> Period:
    """'дд.мм.гггг-дд.мм.гггг', 'дд.мм-дд.мм' (текущий год) или одна дата.

    Разделитель — дефис, тире или «по»; пробелы вокруг допускаются.
    Ошибка ввода -> ValueError с понятным текстом.
    """
    raw = (text or "").strip()
    if not raw:
        raise ValueError("Пустой период")
    parts = [p for p in re.split(r"\s*[-–—]\s*|\s+по\s+", raw) if p.strip()]
    if len(parts) == 1:
        d = _parse_date(parts[0], today)
        return Period(d, d)
    if len(parts) != 2:
        raise ValueError(f"Не понял период «{raw}»")
    a, b = _parse_date(parts[0], today), _parse_date(parts[1], today)
    if a > b:
        raise ValueError("Начало периода позже конца")
    return Period(a, b)


# ---------- настройки сводки ----------

def parse_summary_time(value) -> tuple[int, int]:
    """Время из «Настройки»!B8: '21:00', доля суток (0.875) или пусто -> (ч, м)."""
    if value in (None, ""):
        return DEFAULT_SUMMARY_TIME
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minutes = round((float(value) % 1) * 24 * 60)
        if minutes >= 24 * 60:
            minutes = 0
        return divmod(minutes, 60)
    m = re.match(r"^\s*(\d{1,2})[:.](\d{2})", str(value))
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return int(m.group(1)), int(m.group(2))
    return DEFAULT_SUMMARY_TIME


def summary_enabled(value) -> bool:
    """B7: всё, кроме «Нет», считается включённым."""
    return str(value or "").strip().lower() != "нет"


def should_send(now: dt.datetime, target: tuple[int, int], last_sent: dt.date | None,
                window_minutes: int = 60) -> bool:
    """Пора ли отправить сводку: время наступило (не позже чем через час) и сегодня ещё не слали."""
    today = now.date()
    if last_sent == today:
        return False
    start = now.replace(hour=target[0], minute=target[1], second=0, microsecond=0)
    return start <= now < start + dt.timedelta(minutes=window_minutes)


# ---------- текст ----------

def format_pct(value: float | None) -> str:
    if value is None:
        return "—"
    return f"{value:.1f}".replace(".", ",") + "%"


def _signed_money(value: float) -> str:
    return ("−" + format_money(-value)) if value < 0 else format_money(value)


def _signed_qty(value: float) -> str:
    return ("−" + format_qty(-value)) if value < 0 else ("+" + format_qty(value) if value else "0")


def _channel_block(name: str, s: ChannelStats) -> list[str]:
    lines = [
        f"<b>{name}</b>: {format_qty(s.units)} шт · выручка {format_money(s.revenue)}",
        f"Себестоимость {format_money(s.cost)} · маржа {_signed_money(s.margin)} ({format_pct(s.margin_pct)})",
    ]
    costs = f"Налог {format_money(s.tax)}"
    # У магазина без Kaspi-расходов строку комиссии не показываем.
    if s.commission or s.delivery or name != SHOP:
        costs += f" · комиссия Kaspi {format_money(s.commission)} · доставка {format_money(s.delivery)}"
    lines.append(costs)
    lines.append(f"Чистыми: <b>{_signed_money(s.net)}</b> ({format_pct(s.net_pct)})")
    return lines


def format_report(rep: Report, title: str = "Ревизия") -> str:
    period = Period(rep.date_from, rep.date_to).label
    out = [f"📊 <b>{html.escape(title)}: {period}</b>"]

    total = rep.channels[TOTAL]
    if total.rows == 0:
        out.append("\nПродаж за период нет.")
    else:
        used = [c for c in (SHOP, KASPI) if rep.channels[c].rows]
        blocks = [(c, rep.channels[c]) for c in used]
        if len(used) > 1:
            blocks.append((TOTAL, total))
        for name, s in blocks:
            out.append("")
            out.extend(_channel_block(name, s))
        if rep.zero_cost_sales:
            out.append(f"\n⚠️ {rep.zero_cost_sales} продаж без себестоимости — „чистыми“ завышено")
        if rep.top_categories:
            out.append("\n<b>Категории по чистой прибыли:</b>")
            for i, (cat, net) in enumerate(rep.top_categories, start=1):
                out.append(f"{i}. {html.escape(cat)} — {_signed_money(net)}")

    moves = []
    m = rep.movements
    if m["Приход"].rows:
        moves.append(f"приход {format_qty(m['Приход'].units)} шт на {format_money(m['Приход'].cost)}")
    if m["Возврат"].rows:
        moves.append(f"возвраты {format_qty(m['Возврат'].units)} шт на {format_money(m['Возврат'].cost)}")
    if m["Списание"].rows:
        moves.append(f"списания {format_qty(m['Списание'].units)} шт на {format_money(m['Списание'].cost)}")
    if m["Корректировка"].rows:
        c = m["Корректировка"]
        moves.append(f"корректировки {_signed_qty(c.units)} шт ({_signed_money(c.cost)})")
    if moves:
        out.append("\n<b>Движения:</b> " + " · ".join(moves))

    shorts = []
    if rep.short_open.units:
        o = rep.short_open
        shorts.append(f"ждём {format_qty(o.units)} шт на {format_money(o.amount)} (заказов: {o.orders})")
    if rep.short_closed.units:
        c = rep.short_closed
        shorts.append(f"закрыто с недопоставкой {format_qty(c.units)} шт на {format_money(c.amount)}")
    if shorts:
        out.append("\n<b>Недопоставки:</b> " + " · ".join(shorts))
    return "\n".join(out)
