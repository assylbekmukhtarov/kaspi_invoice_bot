from __future__ import annotations
"""Заказы Kaspi в Telegram: фоновая проверка, уведомления владельцам,
привязка Kaspi SKU к ID товара и команды /kaspi, /uvedomleniya."""
import asyncio
import datetime
import datetime as dt
import hashlib
import html
import logging
import time
from typing import TYPE_CHECKING

from aiogram import Bot, F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .access import OWNER
from .config import Settings
from .inventory import format_money, format_qty
from .inventory_handlers import _role, get_access
from .sheet_journal import JOURNAL, aread_rows

if TYPE_CHECKING:
    from .kaspi_sync import CancelNote, KaspiSync, NewOrderNote, SyncReport, UnmappedNote

log = logging.getLogger(__name__)
router = Router()

# Момент запуска процесса: без KASPI_SYNC_FROM старые заказы не импортируются.
_PROCESS_STARTED = datetime.datetime.now()
# Не чаще раза в час напоминать владельцам об одной и той же ошибке.
ERROR_NOTIFY_EVERY = 3600
# Ограничение Telegram на callback_data.
CALLBACK_MAX_BYTES = 64

_sync: "KaspiSync | None" = None
# Одна проверка за раз: фоновый цикл, /kaspi и проверка после привязки SKU не пересекаются.
_sync_lock = asyncio.Lock()
# (номер заказа, Kaspi SKU), о которых уже сообщили в этом запуске.
_unmapped_seen: set[tuple[str, str]] = set()
# Длинные SKU, не влезающие в callback_data: короткий ключ → SKU.
_long_skus: dict[str, str] = {}
# Ссылки на фоновые задачи, чтобы их не собрал сборщик мусора.
_bg_tasks: set[asyncio.Task] = set()


def get_kaspi_sync(settings: Settings) -> "KaspiSync | None":
    global _sync
    if _sync is None and settings.kaspi_api_token and settings.inventory_sheet_id:
        from .kaspi_api import KaspiApi
        from .kaspi_sync import KaspiSync
        _sync = KaspiSync(
            KaspiApi(settings.kaspi_api_token),
            settings.inventory_sheet_id,
            settings.google_service_account_file,
            settings.kaspi_sync_from or _PROCESS_STARTED,
        )
    return _sync


def _not_configured_text(settings: Settings) -> str:
    if not settings.kaspi_api_token:
        return "Kaspi не подключён: не задан KASPI_API_TOKEN."
    return "Kaspi не подключён: не задан INVENTORY_SHEET_ID."


async def owner_ids(settings: Settings) -> set[int]:
    """Владельцы из .env и с листа «Доступ». Если таблица недоступна — только из .env."""
    result = set(settings.owner_ids)
    acc = get_access(settings)
    if acc is None:
        return result
    try:
        result |= {m.user_id for m in await acc.members() if m.role == OWNER}
    except Exception:
        log.exception("Не удалось прочитать лист «Доступ», уведомления только владельцам из .env")
    return result


# ---------- тексты уведомлений ----------

def _item(name: str, article: str) -> str:
    return f"{html.escape(name or 'без названия')} ({html.escape(article)})"


def format_new_order(note: "NewOrderNote") -> str:
    lines = [f"🛒 Новый заказ Kaspi №{html.escape(note.order.code)}"]
    for r in note.lines:
        q = r.line.quantity
        lines.append(f"{_item(r.name, r.article)} × {format_qty(q)} — {format_money(r.line.price * q)}")
    lines.append(f"Итого: {format_money(note.order.total)}")
    return "\n".join(lines)


def format_shortages(note: "NewOrderNote") -> str | None:
    if not note.shortages:
        return None
    code = html.escape(note.order.code)
    parts = [
        f"{_item(r.name, r.article)} заказано {format_qty(r.line.quantity)}, "
        f"а на остатке было {format_qty(r.stock_before)}."
        for r in note.shortages
    ]
    if len(parts) == 1:
        return f"⚠️ Заказ Kaspi №{code}: {parts[0]}"
    return f"⚠️ Заказ Kaspi №{code}:\n" + "\n".join(parts)


def format_cancel(note: "CancelNote") -> str:
    return f"↩️ Заказ Kaspi №{html.escape(note.order_code)} отменён, товар вернулся на остаток."


def format_unmapped(note: "UnmappedNote") -> str:
    return (
        f"❓ Заказ Kaspi №{html.escape(note.order.code)} ждёт: товар "
        f"«{html.escape(note.line.name or 'без названия')}» (Kaspi SKU {html.escape(note.line.sku)}) "
        "не найден в «Товарах»."
    )


def _sku_callback(sku: str) -> str:
    data = f"kmap:{sku}"
    if len(data.encode("utf-8")) <= CALLBACK_MAX_BYTES:
        return data
    key = hashlib.sha1(sku.encode("utf-8")).hexdigest()[:16]
    _long_skus[key] = sku
    return f"kmap:#{key}"


def _sku_from_callback(data: str) -> str | None:
    raw = data.split(":", 1)[1]
    if raw.startswith("#"):
        return _long_skus.get(raw[1:])
    return raw


def unmapped_keyboard(sku: str) -> types.InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Указать ID товара", callback_data=_sku_callback(sku))
    return kb.as_markup()


def build_messages(report: "SyncReport") -> list[tuple[str, types.InlineKeyboardMarkup | None]]:
    """Что разослать владельцам по итогам проверки. Помечает неизвестные SKU как отправленные."""
    out: list[tuple[str, types.InlineKeyboardMarkup | None]] = []
    for note in report.new_orders:
        if report.notify_new:
            out.append((format_new_order(note), None))
        shortage = format_shortages(note)
        if shortage:
            out.append((shortage, None))  # о нехватке — всегда
    if report.notify_new:
        out += [(format_cancel(c), None) for c in report.cancelled]
    for u in report.unmapped:
        key = (u.order.code, u.line.sku)
        if key in _unmapped_seen:
            continue
        _unmapped_seen.add(key)
        out.append((format_unmapped(u), unmapped_keyboard(u.line.sku)))
    return out


async def _broadcast(bot: Bot, settings: Settings,
                     messages: list[tuple[str, types.InlineKeyboardMarkup | None]]) -> None:
    if not messages:
        return
    for uid in await owner_ids(settings):
        for text, kb in messages:
            try:
                await bot.send_message(uid, text, reply_markup=kb)
            except Exception:
                log.warning("Не удалось отправить уведомление Kaspi пользователю %s", uid, exc_info=True)


async def run_sync(bot: Bot, settings: Settings) -> "SyncReport":
    """Одна проверка заказов и рассылка уведомлений. Ошибки API пробрасываются."""
    sync = get_kaspi_sync(settings)
    if sync is None:
        raise RuntimeError(_not_configured_text(settings))
    async with _sync_lock:
        report = await sync.sync_once()
    await _broadcast(bot, settings, build_messages(report))
    return report


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


async def _sync_quietly(bot: Bot, settings: Settings) -> None:
    try:
        await run_sync(bot, settings)
    except Exception:
        log.exception("Проверка заказов Kaspi после привязки SKU не удалась")


async def kaspi_loop(bot: Bot, settings: Settings) -> None:
    """Фоновая проверка заказов каждые KASPI_POLL_SECONDS. Никогда не падает."""
    last_error: str | None = None
    last_error_notified = 0.0
    while True:
        try:
            await run_sync(bot, settings)
            last_error = None
        except asyncio.CancelledError:
            raise
        except Exception as e:
            err = str(e) or e.__class__.__name__
            log.exception("Проверка заказов Kaspi не удалась")
            # Разовый сбой сети не беспокоит; повторяющаяся ошибка (например, неверный токен) —
            # сообщаем владельцам, но не чаще раза в час.
            if err == last_error and time.monotonic() - last_error_notified >= ERROR_NOTIFY_EVERY:
                last_error_notified = time.monotonic()
                await _broadcast(bot, settings, [(
                    f"⚠️ Не получается проверить заказы Kaspi:\n{html.escape(err)}", None)])
            last_error = err
        await asyncio.sleep(max(30, settings.kaspi_poll_seconds))


# ---------- команды (только владелец) ----------

async def _owner_message(message: types.Message, settings: Settings) -> "KaspiSync | None":
    sync = get_kaspi_sync(settings)
    if sync is None:
        await message.answer(_not_configured_text(settings))
        return None
    if await _role(message.from_user, settings) != OWNER:
        await message.answer("Это доступно только владельцу.")
        return None
    return sync


async def _owner_cb(cb: types.CallbackQuery, settings: Settings) -> "KaspiSync | None":
    sync = get_kaspi_sync(settings)
    if sync is None:
        await cb.answer(_not_configured_text(settings), show_alert=True)
        return None
    if await _role(cb.from_user, settings) != OWNER:
        await cb.answer("Только для владельца", show_alert=True)
        return None
    return sync


STATE_LABELS = {
    "NEW": "новый", "SIGN_REQUIRED": "на подписании", "PICKUP": "самовывоз",
    "DELIVERY": "своя доставка", "KASPI_DELIVERY": "Kaspi Доставка", "ARCHIVE": "архив",
}


def order_bucket(o) -> str:
    """new — ждёт принятия, work — принят (упаковка/доставка), done — выдан, cancel — отменён/возврат."""
    if o.cancelled:
        return "cancel"
    if o.status == "COMPLETED":
        return "done"
    if o.state == "NEW" or o.status == "APPROVED_BY_BANK":
        return "new"
    return "work"


def format_today(orders: list, recorded: set[str], report: "SyncReport", limit: int = 15) -> str:
    """Сводка по заказам Kaspi за сегодня для /kaspi."""
    groups: dict[str, list] = {"new": [], "work": [], "done": [], "cancel": []}
    for o in orders:
        groups[order_bucket(o)].append(o)
    total = sum(o.total for o in orders if not o.cancelled)
    lines = [
        f"<b>Заказы Kaspi за сегодня: {len(orders)}</b> · {format_money(total)}",
        f"🆕 Новые (ждут принятия): {len(groups['new'])}",
        f"📦 В работе (упаковка, доставка): {len(groups['work'])}",
        f"✅ Выданы: {len(groups['done'])}",
        f"↩️ Отменены / возвраты: {len(groups['cancel'])}",
    ]
    active = groups["new"] + groups["work"]
    if active:
        lines += ["", "<b>Активные заказы:</b>"]
        for o in active[:limit]:
            items = ", ".join(f"{html.escape(l.name or l.sku)} × {l.quantity}" for l in o.lines) or "…"
            mark = "" if o.code in recorded else " · ⚠️ нет в таблице"
            lines.append(f"№{html.escape(o.code)} {o.created:%H:%M} · {STATE_LABELS.get(o.state, o.state)} · "
                         f"{format_money(o.total)}\n   {items}{mark}")
        if len(active) > limit:
            lines.append(f"…и ещё {len(active) - limit}")
    missing = [o for o in orders if not o.cancelled and o.code not in recorded]
    if missing:
        lines += ["", f"⚠️ Не в таблице: {len(missing)} — это заказы, созданные до запуска бота "
                      "(бот переносит только новые, чтобы не задвоить уже учтённое)."]
    lines += ["", f"С прошлой проверки: новых {len(report.new_orders)}, отмен {len(report.cancelled)}, "
                  f"ждут привязки SKU {len(report.unmapped)}."]
    return "\n".join(lines)


@router.message(Command("kaspi"))
async def cmd_kaspi(message: types.Message):
    settings = Settings.from_env()
    sync = await _owner_message(message, settings)
    if sync is None:
        return
    await message.answer("Проверяю заказы Kaspi…")
    try:
        report = await run_sync(message.bot, settings)
        start = dt.datetime.combine(dt.date.today(), dt.time())
        orders = await sync.api.recent_orders(since=start)
        active = [o for o in orders if order_bucket(o) in ("new", "work")][:15]
        if active:
            await sync.api.fill_lines(active)
        journal = await aread_rows(settings.inventory_sheet_id, settings.google_service_account_file, JOURNAL)
        recorded = {str(r.get("Номер заказа Kaspi", "")).strip().lstrip("'") for r in journal}
    except Exception as e:
        log.exception("Ручная проверка заказов Kaspi не удалась")
        await message.answer(f"Не получилось проверить заказы Kaspi:\n{html.escape(str(e) or e.__class__.__name__)}")
        return
    await message.answer(format_today(orders, recorded, report))


def _notif_kb() -> types.InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Включить", callback_data="knotif:on")
    kb.button(text="Выключить", callback_data="knotif:off")
    return kb.as_markup()


def _notif_text(enabled: bool) -> str:
    state = "включены" if enabled else "выключены"
    return (
        f"Уведомления о новых заказах и отменах Kaspi: <b>{state}</b>.\n"
        "О нехватке товара и о неизвестных SKU бот пишет всегда."
    )


@router.message(Command("uvedomleniya"))
async def cmd_uvedomleniya(message: types.Message):
    settings = Settings.from_env()
    sync = await _owner_message(message, settings)
    if sync is None:
        return
    try:
        enabled = await sync.notifications_enabled()
    except Exception:
        log.exception("Не удалось прочитать настройку уведомлений Kaspi")
        await message.answer("Не получилось прочитать настройку из таблицы. Попробуйте ещё раз.")
        return
    await message.answer(_notif_text(enabled), reply_markup=_notif_kb())


@router.callback_query(F.data.in_({"knotif:on", "knotif:off"}))
async def cb_notif(cb: types.CallbackQuery):
    settings = Settings.from_env()
    sync = await _owner_cb(cb, settings)
    if sync is None:
        return
    enabled = cb.data == "knotif:on"
    try:
        await sync.set_notifications(enabled)
    except Exception:
        log.exception("Не удалось сохранить настройку уведомлений Kaspi")
        await cb.answer("Не получилось записать в таблицу", show_alert=True)
        return
    await cb.message.edit_text(_notif_text(enabled), reply_markup=_notif_kb())
    await cb.answer("Сохранено")


# ---------- привязка Kaspi SKU к ID товара ----------

class KaspiMap(StatesGroup):
    waiting_article = State()


@router.callback_query(F.data.startswith("kmap:"))
async def cb_kmap(cb: types.CallbackQuery, state: FSMContext):
    settings = Settings.from_env()
    if await _owner_cb(cb, settings) is None:
        return
    sku = _sku_from_callback(cb.data)
    if not sku:
        # Длинный SKU из прошлого запуска бота: ключ потерян, кнопка придёт заново при проверке.
        await cb.answer("Кнопка устарела, нажмите /kaspi", show_alert=True)
        return
    await state.set_state(KaspiMap.waiting_article)
    await state.update_data(kaspi_sku=sku)
    await cb.message.answer(
        f"Kaspi SKU <code>{html.escape(sku)}</code>.\n"
        "Пришлите ID товара из листа «Товары» (например c28). Отмена: /cancel"
    )
    await cb.answer()


@router.message(KaspiMap.waiting_article, F.text & ~F.text.startswith("/"))
async def on_map_article(message: types.Message, state: FSMContext):
    settings = Settings.from_env()
    sync = await _owner_message(message, settings)
    if sync is None:
        await state.clear()
        return
    sku = (await state.get_data()).get("kaspi_sku")
    if not sku:
        await state.clear()
        await message.answer("Что-то пошло не так, нажмите кнопку «Указать ID товара» ещё раз.")
        return
    article = (message.text or "").strip()
    try:
        ok = await sync.map_kaspi_sku(sku, article)
    except Exception:
        log.exception("Не удалось привязать Kaspi SKU %s", sku)
        await message.answer("Не получилось записать в таблицу. Попробуйте ещё раз. Отмена: /cancel")
        return
    if not ok:
        await message.answer(
            f"ID «{html.escape(article)}» не найден в листе «Товары». "
            "Проверьте и пришлите ещё раз. Отмена: /cancel"
        )
        return
    await state.clear()
    await message.answer(
        f"Готово: Kaspi SKU <code>{html.escape(sku)}</code> → <b>{html.escape(article)}</b>. "
        "Заказ подтянется при следующей проверке."
    )
    # Сразу проверяем ещё раз, чтобы ждавший заказ появился без задержки.
    _spawn(_sync_quietly(message.bot, settings))
