"""Инвентаризация в Telegram: /inventarizaciya.

Сессии пересчёта хранятся в памяти процесса (словарь по Telegram ID), отдельно
от FSM: /cancel сбрасывает только состояние диалога, а посчитанное остаётся и
предлагается продолжить при следующем /inventarizaciya. После перезапуска бота
незаписанные сессии теряются.

Кнопки (callback_data с префиксом «inv:st:»):
  sum            — итог
  apply          — применить (владелец — подтверждение; продавец — отправка владельцам)
  ok:<uid>       — владелец подтвердил запись сессии пользователя uid
  own:<uid>:<v>  — кнопка владельцу из уведомления продавца (v — версия сессии)
  cancel/cancelok/no — отмена сессии и «Нет»
  pick:<id>      — выбор товара из нескольких
  add:<id>       — прибавить к прошлому подсчёту вместо замены
  cont/new       — продолжить прошлую сессию или начать заново
"""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .access import OWNER
from .config import Settings
from .inventory import Inventory, Item, format_qty
from .inventory_handlers import _guard, _role, get_inventory
from .kaspi_handlers import _broadcast
from .stocktake import (
    MAX_QTY, Session, apply_session, format_count, format_summary, load_costs,
    parse_lines, parse_qty, summarize,
)

log = logging.getLogger(__name__)
router = Router()

P = "inv:st:"
MAX_CHOICES = 8

# Telegram ID -> сессия. Только в памяти: после перезапуска бота теряется.
_sessions: dict[int, Session] = {}
# Запись в журнал по одной за раз, чтобы двойное нажатие не записало сессию дважды.
_apply_lock = asyncio.Lock()


class Stocktake(StatesGroup):
    counting = State()


START_TEXT = (
    "📦 <b>Инвентаризация</b>\n\n"
    "Присылайте товар и посчитанное количество в одной строке:\n"
    "<code>c28 5</code> — по ID\n"
    "<code>4870204391510 3</code> — по штрих-коду (можно сканером)\n"
    "<code>esse blue 2</code> — по названию\n\n"
    "В одном сообщении можно несколько строк. Если количество не указать, я его спрошу. "
    "Повторный подсчёт того же товара заменяет прошлый; если товар лежит в нескольких "
    "местах, нажмите «➕ Прибавить».\n\n"
    "Непосчитанные товары не меняются. Запись в таблицу — кнопкой «✅ Применить» "
    "(подтверждает владелец)."
)


def _main_kb(extra: list[tuple[str, str]] | None = None) -> types.InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for text, data in extra or []:
        kb.button(text=text, callback_data=data)
    kb.button(text="📋 Итог", callback_data=P + "sum")
    kb.button(text="✅ Применить", callback_data=P + "apply")
    kb.button(text="❌ Отменить", callback_data=P + "cancel")
    kb.adjust(*([1] * len(extra or [])), 3)
    return kb.as_markup()


def _settings() -> Settings:
    return Settings.from_env()


async def _summary_text(session: Session, show_money: bool) -> str:
    settings = _settings()
    costs: dict[str, float | None] = {}
    if show_money:
        try:
            costs = await load_costs(settings.inventory_sheet_id, settings.google_service_account_file)
        except Exception:
            log.exception("Не удалось прочитать себестоимость с листа «Товары»")
    return format_summary(summarize(session, costs), show_money=show_money)


# ---------- старт ----------

@router.message(Command("inventarizaciya"))
async def cmd_stocktake(message: types.Message, state: FSMContext):
    g = await _guard(message)
    if g is None:
        return
    uid = message.from_user.id
    old = _sessions.get(uid)
    if old is not None and old.counts:
        kb = InlineKeyboardBuilder()
        kb.button(text="▶️ Продолжить", callback_data=P + "cont")
        kb.button(text="🔄 Начать заново", callback_data=P + "new")
        await message.answer(
            f"Есть незавершённая инвентаризация от {old.started.strftime('%d.%m.%Y')}: "
            f"посчитано товаров — {len(old.counts)}. Продолжить её?",
            reply_markup=kb.as_markup())
        return
    await _start(message, state, g[0], uid)


async def _start(message: types.Message, state: FSMContext, inv: Inventory, uid: int) -> None:
    try:
        # Свежие остатки по учёту: кэш Inventory живёт 60 секунд.
        await inv._ensure_loaded(force=True)
    except Exception:
        log.exception("Не удалось прочитать таблицу")
        await message.answer("Не получилось прочитать таблицу учёта. Попробуйте ещё раз через минуту.")
        return
    _sessions[uid] = Session(uid)
    await state.set_state(Stocktake.counting)
    await message.answer(START_TEXT, reply_markup=_main_kb())


@router.callback_query(F.data.in_({P + "cont", P + "new"}))
async def cb_continue(cb: types.CallbackQuery, state: FSMContext):
    settings = _settings()
    if await _role(cb.from_user, settings) is None:
        await cb.answer("Нет доступа", show_alert=True)
        return
    inv = get_inventory(settings)
    if inv is None:
        await cb.answer("Учёт не подключён", show_alert=True)
        return
    await cb.answer()
    uid = cb.from_user.id
    if cb.data == P + "new" or uid not in _sessions:
        await _start(cb.message, state, inv, uid)
        return
    _sessions[uid].clear_pending()
    await state.set_state(Stocktake.counting)
    await cb.message.answer(
        f"Продолжаем. Посчитано товаров: {len(_sessions[uid].counts)}. Присылайте следующие.",
        reply_markup=_main_kb())


# ---------- ввод подсчёта ----------

def _record(session: Session, it_id: str, name: str, book: float, qty: float,
            out: list[str], add_buttons: list[tuple[str, str]]) -> None:
    res = session.set_count(it_id, name, book, qty)
    line = format_count(res.count)
    if res.previous is not None:
        line += f"\n  ↳ заменил прошлый подсчёт ({format_qty(res.previous.fact)})"
        data = f"{P}add:{it_id}"
        if len(data.encode()) <= 64:
            add_buttons.append((f"➕ Прибавить {it_id}: {format_qty(res.previous.fact)} + "
                                f"{format_qty(qty)}", data))
    out.append(line)


@router.message(Stocktake.counting, F.text & ~F.text.startswith("/"))
async def on_count_text(message: types.Message, state: FSMContext):
    uid = message.from_user.id
    session = _sessions.get(uid)
    settings = _settings()
    inv = get_inventory(settings)
    if session is None or inv is None:
        await state.clear()
        await message.answer("Инвентаризация не начата. Начните: /inventarizaciya")
        return
    text = message.text or ""

    # Ждём количество для выбранного товара: одно число — это ответ.
    if session.pending_id is not None and not session.choosing:
        qty = parse_qty(text)
        if qty is not None:
            if qty > MAX_QTY:
                await message.answer("Слишком большое количество — похоже на штрих-код. Пришлите число.")
                return
            out: list[str] = []
            adds: list[tuple[str, str]] = []
            _record(session, session.pending_id, session.pending_name, session.pending_book,
                    qty, out, adds)
            session.clear_pending()
            await message.answer("\n".join(out), reply_markup=_main_kb(adds))
            return
    # Иначе это новые строки: прошлый вопрос отменяется.
    session.clear_pending()

    out, adds, problems = [], [], []
    question: tuple[str, list[Item], float | None] | None = None   # (запрос, варианты, кол-во)
    ask_qty: Item | None = None
    try:
        for token, qty in parse_lines(text):
            if qty is not None and qty > MAX_QTY:
                problems.append(f"«{html.escape(token)}»: количество {format_qty(qty)} слишком большое")
                continue
            items, total = await inv.search(token, limit=MAX_CHOICES)
            if not items and qty is not None:
                # «esse 100» могло быть названием целиком, без количества.
                whole = f"{token} {format_qty(qty)}"
                items, total = await inv.search(whole, limit=MAX_CHOICES)
                if items:
                    token, qty = whole, None
            if not items:
                problems.append(f"«{html.escape(token)}»: не нашёл")
                continue
            if total > 1:
                if question is None and ask_qty is None:
                    question = (token, items, qty)
                else:
                    problems.append(f"«{html.escape(token)}»: подходит несколько товаров — уточните")
                continue
            it = items[0]
            if qty is None:
                if question is None and ask_qty is None:
                    ask_qty = it
                else:
                    problems.append(f"{html.escape(it.sku)}: не указано количество")
                continue
            _record(session, it.sku, it.name, it.stock, qty, out, adds)
    except Exception:
        log.exception("Не удалось прочитать таблицу")
        out.append("Не получилось прочитать таблицу учёта. Попробуйте ещё раз через минуту.")

    if problems:
        out.append("\n".join(["⚠️ " + p for p in problems]))
    if out:
        await message.answer("\n".join(out), reply_markup=_main_kb(adds))
    if question is not None:
        token, items, qty = question
        session.choosing, session.pending_qty = True, qty
        kb = InlineKeyboardBuilder()
        for it in items[:MAX_CHOICES]:
            label = f"{it.sku} · {it.name}"[:60] + f" ({format_qty(it.stock)})"
            kb.button(text=label, callback_data=f"{P}pick:{it.sku}"[:64])
        kb.adjust(1)
        await message.answer(f"По «{html.escape(token)}» несколько товаров. Какой?",
                             reply_markup=kb.as_markup())
    elif ask_qty is not None:
        it = ask_qty
        session.pending_id, session.pending_name, session.pending_book = it.sku, it.name, it.stock
        await message.answer(
            f"<b>{html.escape(it.sku)}</b> · {html.escape(it.name or 'без названия')} "
            f"(по учёту {format_qty(it.stock)}). Сколько посчитали?")
    elif not out:
        await message.answer("Пришлите товар и количество, например <code>c28 5</code>.",
                             reply_markup=_main_kb())


@router.callback_query(F.data.startswith(P + "pick:"))
async def cb_pick(cb: types.CallbackQuery, state: FSMContext):
    session = _sessions.get(cb.from_user.id)
    inv = get_inventory(_settings())
    if session is None or inv is None:
        await cb.answer("Инвентаризация не начата: /inventarizaciya", show_alert=True)
        return
    pid = cb.data[len(P + "pick:"):]
    items, _ = await inv.search(pid)
    it = next((x for x in items if x.sku == pid), None)
    if it is None:
        await cb.answer("Товар не найден", show_alert=True)
        return
    await cb.answer()
    await state.set_state(Stocktake.counting)
    qty = session.pending_qty if session.choosing else None
    session.clear_pending()
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    if qty is None:
        session.pending_id, session.pending_name, session.pending_book = it.sku, it.name, it.stock
        await cb.message.answer(
            f"<b>{html.escape(it.sku)}</b> · {html.escape(it.name or 'без названия')} "
            f"(по учёту {format_qty(it.stock)}). Сколько посчитали?")
        return
    out: list[str] = []
    adds: list[tuple[str, str]] = []
    _record(session, it.sku, it.name, it.stock, qty, out, adds)
    await cb.message.answer("\n".join(out), reply_markup=_main_kb(adds))


@router.callback_query(F.data.startswith(P + "add:"))
async def cb_add(cb: types.CallbackQuery):
    session = _sessions.get(cb.from_user.id)
    if session is None:
        await cb.answer("Инвентаризация не начата", show_alert=True)
        return
    res = session.convert_to_add(cb.data[len(P + "add:"):])
    if res is None:
        await cb.answer("Уже прибавлено или товар посчитан заново", show_alert=True)
        return
    await cb.answer("Прибавил")
    await cb.message.answer("➕ Прибавил к прошлому подсчёту:\n" + format_count(res.count),
                            reply_markup=_main_kb())


# ---------- итог, применение, отмена ----------

@router.callback_query(F.data == P + "sum")
async def cb_summary(cb: types.CallbackQuery):
    session = _sessions.get(cb.from_user.id)
    if session is None or not session.counts:
        await cb.answer("Пока ничего не посчитано", show_alert=True)
        return
    await cb.answer()
    is_owner = await _role(cb.from_user, _settings()) == OWNER
    await cb.message.answer(await _summary_text(session, show_money=is_owner),
                            reply_markup=_main_kb())


@router.callback_query(F.data == P + "apply")
async def cb_apply(cb: types.CallbackQuery):
    settings = _settings()
    uid = cb.from_user.id
    session = _sessions.get(uid)
    if session is None or not session.counts:
        await cb.answer("Пока ничего не посчитано", show_alert=True)
        return
    role = await _role(cb.from_user, settings)
    if role is None:
        await cb.answer("Нет доступа", show_alert=True)
        return
    await cb.answer()
    if role == OWNER:
        kb = InlineKeyboardBuilder()
        kb.button(text="Да, записать", callback_data=f"{P}ok:{uid}")
        kb.button(text="Нет", callback_data=P + "no")
        await cb.message.answer(
            await _summary_text(session, show_money=True)
            + "\n\nЗаписать корректировки в журнал «Движения»?",
            reply_markup=kb.as_markup())
        return
    # Продавец: отправляем владельцам на подтверждение.
    who = html.escape(cb.from_user.full_name or str(uid))
    kb = InlineKeyboardBuilder()
    kb.button(text="✅ Применить инвентаризацию", callback_data=f"{P}own:{uid}:{session.version}")
    text = (f"📦 Инвентаризация от {who} (<code>{uid}</code>)\n\n"
            + await _summary_text(session, show_money=True))
    await _broadcast(cb.bot, settings, [(text, kb.as_markup())])
    await cb.message.answer("Итог отправлен владельцу на подтверждение. "
                            "Можно продолжать считать — владелец увидит, если что-то изменится.",
                            reply_markup=_main_kb())


async def _owner_only(cb: types.CallbackQuery) -> bool:
    if await _role(cb.from_user, _settings()) != OWNER:
        await cb.answer("Только для владельца", show_alert=True)
        return False
    return True


@router.callback_query(F.data.startswith(P + "own:"))
async def cb_owner_from_seller(cb: types.CallbackQuery):
    if not await _owner_only(cb):
        return
    try:
        _, _, _, raw_uid, raw_ver = cb.data.split(":")
        uid, ver = int(raw_uid), int(raw_ver)
    except ValueError:
        await cb.answer("Кнопка устарела", show_alert=True)
        return
    session = _sessions.get(uid)
    if session is None or not session.counts:
        await cb.answer("Эта инвентаризация уже применена или отменена", show_alert=True)
        return
    if session.version != ver:
        # Продавец досчитал после отправки — показываем свежий итог на подтверждение.
        await cb.answer()
        kb = InlineKeyboardBuilder()
        kb.button(text="Да, записать", callback_data=f"{P}ok:{uid}")
        kb.button(text="Нет", callback_data=P + "no")
        await cb.message.answer(
            "После отправки продавец изменил подсчёт. Актуальный итог:\n\n"
            + await _summary_text(session, show_money=True)
            + "\n\nЗаписать корректировки в журнал «Движения»?",
            reply_markup=kb.as_markup())
        return
    await _do_apply(cb, uid)


@router.callback_query(F.data.startswith(P + "ok:"))
async def cb_apply_ok(cb: types.CallbackQuery):
    if not await _owner_only(cb):
        return
    try:
        uid = int(cb.data[len(P + "ok:"):])
    except ValueError:
        await cb.answer("Кнопка устарела", show_alert=True)
        return
    await _do_apply(cb, uid)


async def _do_apply(cb: types.CallbackQuery, uid: int) -> None:
    settings = _settings()
    async with _apply_lock:
        session = _sessions.get(uid)
        if session is None or not session.counts:
            await cb.answer("Эта инвентаризация уже применена или отменена", show_alert=True)
            return
        await cb.answer("Записываю…")
        try:
            n = await apply_session(settings.inventory_sheet_id,
                                    settings.google_service_account_file, session, dt.date.today())
        except Exception:
            log.exception("Не удалось записать инвентаризацию в «Движения»")
            await cb.message.answer("Не получилось записать в таблицу. Подсчёт сохранён, "
                                    "попробуйте «✅ Применить» ещё раз.")
            return
        counted = len(session.counts)
        _sessions.pop(uid, None)
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass
    await cb.message.answer(
        f"✅ Инвентаризация записана: строк «Корректировка» — {n} "
        f"(посчитано товаров {counted}, остальные сошлись). Непосчитанные товары не менялись.")
    if uid != cb.from_user.id:
        try:
            await cb.bot.send_message(uid, f"✅ Владелец применил вашу инвентаризацию: записано строк — {n}.")
        except Exception:
            log.warning("Не удалось уведомить продавца %s", uid, exc_info=True)


@router.callback_query(F.data == P + "cancel")
async def cb_cancel(cb: types.CallbackQuery):
    if cb.from_user.id not in _sessions:
        await cb.answer("Инвентаризация не начата", show_alert=True)
        return
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, отменить", callback_data=P + "cancelok")
    kb.button(text="Нет", callback_data=P + "no")
    await cb.message.answer("Отменить инвентаризацию? Всё посчитанное будет потеряно, "
                            "в таблицу ничего не запишется.", reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(F.data == P + "cancelok")
async def cb_cancel_ok(cb: types.CallbackQuery, state: FSMContext):
    _sessions.pop(cb.from_user.id, None)
    if await state.get_state() == Stocktake.counting.state:
        await state.clear()
    await cb.message.edit_text("Инвентаризация отменена, в таблицу ничего не записано.")
    await cb.answer()


@router.callback_query(F.data == P + "no")
async def cb_no(cb: types.CallbackQuery):
    await cb.message.edit_text("Хорошо, ничего не меняю.")
    await cb.answer()
