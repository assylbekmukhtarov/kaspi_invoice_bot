"""Команды бота для прихода товара: заказы поставщикам, приёмка, недопоставки.

/prihod — меню, /nedopostavki — список недопоставок.
Логика и работа с таблицей — в purchases.py, здесь только диалоги.
Все текстовые обработчики привязаны к своим состояниям FSM, поэтому обычный
поиск остатка (текст без состояния) они не перехватывают.
"""
from __future__ import annotations

import datetime as dt
import html
import logging

from aiogram import F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from . import purchases as P
from .access import OWNER
from .config import Settings
from .inventory import Inventory, format_money, format_qty
from .inventory_handlers import _guard, _role, get_inventory

log = logging.getLogger(__name__)
router = Router()

ONLY_OWNER = "Это доступно только владельцу."
READ_ERROR = "Не получилось прочитать таблицу учёта. Попробуйте ещё раз через минуту."
WRITE_ERROR = "Не получилось записать в таблицу. Проверьте лист вручную и попробуйте ещё раз."
NOT_COMMAND = ~F.text.startswith("/")  # команды (в том числе /cancel) идут дальше


class PurOrder(StatesGroup):
    supplier = State()
    lines = State()


class PurReceive(StatesGroup):
    lines = State()
    confirm = State()


class PurQuick(StatesGroup):
    lines = State()
    confirm = State()


# ---------- общее ----------

def _menu_kb(is_owner: bool) -> types.InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    if is_owner:
        kb.button(text="📝 Заказ поставщику", callback_data="pur:new")
    kb.button(text="📦 Принять поставку", callback_data="pur:recv")
    kb.button(text="⚡ Быстрый приход", callback_data="pur:quick")
    if is_owner:
        kb.button(text="🔒 Закрыть заказ", callback_data="pur:close")
    kb.button(text="📉 Недопоставки", callback_data="pur:short")
    kb.adjust(1)
    return kb.as_markup()


def _cancel_kb(*extra: tuple[str, str]) -> types.InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    for text, data in extra:
        kb.button(text=text, callback_data=data)
    kb.button(text="Отмена", callback_data="pur:x")
    kb.adjust(1)
    return kb.as_markup()


async def _cb_access(cb: types.CallbackQuery, need_owner: bool = False) -> tuple[Settings, Inventory, str] | None:
    """Проверка доступа для кнопок. None — ответ уже отправлен."""
    settings = Settings.from_env()
    inv = get_inventory(settings)
    if inv is None:
        await cb.answer("Учёт не подключён: не задан INVENTORY_SHEET_ID.", show_alert=True)
        return None
    role = await _role(cb.from_user, settings)
    if role is None:
        await cb.answer(f"Нет доступа к учёту. Ваш Telegram ID: {cb.from_user.id}", show_alert=True)
        return None
    if need_owner and role != OWNER:
        await cb.answer(ONLY_OWNER, show_alert=True)
        return None
    return settings, inv, role


async def _msg_access(message: types.Message, need_owner: bool = False) -> tuple[Settings, Inventory, str] | None:
    g = await _guard(message, need_owner=need_owner)
    if g is None:
        return None
    return Settings.from_env(), g[0], g[1]


async def _drop_kb(cb: types.CallbackQuery) -> None:
    """Убрать кнопки у сообщения, чтобы не нажали второй раз."""
    try:
        await cb.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


async def _send(message: types.Message, text: str, kb: types.InlineKeyboardMarkup | None = None) -> None:
    """Отправить длинный текст частями (лимит Telegram 4096), кнопки — к последней части."""
    chunks, cur = [], ""
    for line in text.split("\n"):
        if cur and len(cur) + len(line) + 1 > 3800:
            chunks.append(cur)
            cur = ""
        cur = f"{cur}\n{line}" if cur else line
    chunks.append(cur)
    for i, chunk in enumerate(chunks):
        await message.answer(chunk, reply_markup=kb if i == len(chunks) - 1 else None)


def _q(x: float) -> str:
    return format_qty(x)


def _date(d: dt.date | None) -> str:
    return d.strftime("%d.%m.%Y") if d else "без даты"


def _errors_text(errors: list[str]) -> str:
    return "Не понял строки:\n" + "\n".join(errors)


def _line_err(e: P.LineError) -> str:
    return f"{e.lineno}) <code>{html.escape(e.raw)}</code> — {e.reason}"


async def _resolve(inv: Inventory, lines: list[P.ParsedLine]) -> tuple[list[tuple[str, float, float | None, str]], list[str]]:
    """Найти товары по точному ID / артикулу / штрих-коду. -> ([(ID, кол-во, цена, название)], ошибки)."""
    ok, errors = [], []
    for ln in lines:
        items, _ = await inv.search(ln.token, limit=50)
        found = P.match_exact(ln.token, items)
        where = f"{ln.lineno}) <code>{html.escape(ln.raw)}</code>"
        if not found:
            errors.append(f"{where} — товар «{html.escape(ln.token)}» не найден (нужен точный ID, артикул или штрих-код)")
        elif len(found) > 1:
            ids = ", ".join(html.escape(it.sku) for it in found[:5])
            errors.append(f"{where} — под «{html.escape(ln.token)}» несколько товаров ({ids}), укажите ID")
        else:
            ok.append((found[0].sku, ln.qty, ln.price, found[0].name))
    return ok, errors


async def _names(inv: Inventory, ids: list[str]) -> dict[str, str]:
    out = {}
    for pid in ids:
        try:
            items, _ = await inv.search(pid, limit=50)
        except Exception:
            items = []
        found = [it for it in items if it.sku.lower() == pid.lower()]
        out[pid] = found[0].name if found else ""
    return out


def _item_label(pid: str, name: str) -> str:
    return f"<b>{html.escape(pid)}</b>" + (f" · {html.escape(name)}" if name else "")


async def _read_rows(settings: Settings) -> list[dict]:
    return await P.read_purchase_rows(settings.inventory_sheet_id, settings.google_service_account_file)


async def _notify_owners(bot, settings: Settings, actor: types.User | None, text: str) -> None:
    """Сообщить владельцам о приходе, если его провёл продавец."""
    from .kaspi_handlers import _broadcast  # поздний импорт: модуль Kaspi тянет много зависимостей
    who = html.escape(actor.full_name) if actor else "Сотрудник"
    try:
        await _broadcast(bot, settings, [(f"👤 {who} провёл приход.\n\n{text}", None)])
    except Exception:
        log.warning("Не удалось уведомить владельцев о приходе", exc_info=True)


# ---------- меню ----------

@router.message(Command("prihod"))
async def cmd_prihod(message: types.Message, state: FSMContext):
    a = await _msg_access(message)
    if a is None:
        return
    await state.clear()
    await message.answer("Приход товара. Что делаем?", reply_markup=_menu_kb(a[2] == OWNER))


@router.callback_query(F.data == "pur:x")
async def pur_cancel(cb: types.CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await cb.message.edit_text("Отменено.")
    except Exception:
        await cb.message.answer("Отменено.")
    await cb.answer()


# ---------- 1. заказ поставщику ----------

@router.callback_query(F.data == "pur:new")
async def pur_new(cb: types.CallbackQuery, state: FSMContext):
    if await _cb_access(cb, need_owner=True) is None:
        return
    await state.clear()
    await state.set_state(PurOrder.supplier)
    await cb.message.answer("Новый заказ поставщику.\nКак называется поставщик?\n\nОтмена: /cancel")
    await cb.answer()


@router.message(PurOrder.supplier, F.text, NOT_COMMAND)
async def pur_got_supplier(message: types.Message, state: FSMContext):
    if await _msg_access(message, need_owner=True) is None:
        return
    supplier = " ".join((message.text or "").split())[:100]
    if not supplier:
        await message.answer("Напишите название поставщика.")
        return
    await state.update_data(supplier=supplier, lines=[])
    await state.set_state(PurOrder.lines)
    await message.answer(
        f"Поставщик: <b>{html.escape(supplier)}</b>\n\n"
        "Пришлите товары, по одному в строке:\n"
        "<code>товар количество цена_закупа</code>\n"
        "Товар — ID (c28), артикул или штрих-код. Например:\n"
        "<code>c28 10 1143\nc5 4 1 260</code>\n\n"
        "Можно несколькими сообщениями. Когда всё — нажмите «Готово».",
        reply_markup=_cancel_kb(("✅ Готово", "pur:o:done")),
    )


@router.message(PurOrder.lines, F.text, NOT_COMMAND)
async def pur_order_lines(message: types.Message, state: FSMContext):
    a = await _msg_access(message, need_owner=True)
    if a is None:
        return
    parsed, errs = P.parse_lines(message.text or "", price="required")
    errors = [_line_err(e) for e in errs]
    try:
        resolved, rerr = await _resolve(a[1], parsed)
    except Exception:
        log.exception("Не удалось прочитать таблицу")
        await message.answer(READ_ERROR)
        return
    errors += rerr
    data = await state.get_data()
    current = [tuple(x) for x in data.get("lines", [])]
    merged, conflicts = P.merge_lines(current + [(pid, qty, price) for pid, qty, price, _ in resolved])
    for pid in conflicts:
        errors.append(f"<b>{html.escape(pid)}</b> — уже есть в заказе с другой ценой, строка не добавлена")
    await state.update_data(lines=[list(x) for x in merged])
    parts = []
    if resolved:
        parts.append(f"Принято строк: {len(resolved) - len(conflicts)}. Всего товаров в заказе: {len(merged)}.")
    if errors:
        parts.append(_errors_text(errors) + "\n\nПришлите эти строки заново исправленными.")
    if not parts:
        parts.append("Не нашёл ни одной строки. Формат: <code>товар количество цена</code>")
    await _send(message, "\n\n".join(parts), _cancel_kb(("✅ Готово", "pur:o:done")))


def _order_summary(supplier: str, lines: list[tuple[str, float, float | None]], names: dict[str, str]) -> str:
    out = [f"Заказ поставщику <b>{html.escape(supplier)}</b>:\n"]
    total = 0.0
    for i, (pid, qty, price) in enumerate(lines, start=1):
        s = qty * (price or 0)
        total += s
        out.append(f"{i}. {_item_label(pid, names.get(pid, ''))} — {_q(qty)} шт × "
                   f"{format_money(price or 0)} = {format_money(s)}")
    out.append(f"\nИтого: <b>{_q(sum(l[1] for l in lines))} шт</b> на <b>{format_money(total)}</b>")
    return "\n".join(out)


@router.callback_query(PurOrder.lines, F.data == "pur:o:done")
async def pur_order_done(cb: types.CallbackQuery, state: FSMContext):
    a = await _cb_access(cb, need_owner=True)
    if a is None:
        return
    data = await state.get_data()
    lines = [tuple(x) for x in data.get("lines", [])]
    if not lines:
        await cb.answer("В заказе пока нет товаров.", show_alert=True)
        return
    names = await _names(a[1], [l[0] for l in lines])
    await _send(cb.message, _order_summary(data.get("supplier", ""), lines, names),
                _cancel_kb(("💾 Сохранить", "pur:o:save")))
    await cb.answer()


@router.callback_query(F.data == "pur:o:save")
async def pur_order_save(cb: types.CallbackQuery, state: FSMContext):
    a = await _cb_access(cb, need_owner=True)
    if a is None:
        return
    settings = a[0]
    data = await state.get_data()
    lines = [tuple(x) for x in data.get("lines", [])]
    supplier = data.get("supplier", "")
    if await state.get_state() != PurOrder.lines.state or not lines:
        await cb.answer("Этот заказ уже сохранён или отменён.", show_alert=True)
        return
    await state.clear()  # до записи: повторное нажатие не создаст второй заказ
    await _drop_kb(cb)
    await cb.answer()
    try:
        number = await P.save_order(settings.inventory_sheet_id, settings.google_service_account_file,
                                    supplier, lines)
    except Exception:
        log.exception("Не удалось записать заказ поставщику")
        await cb.message.answer(WRITE_ERROR)
        return
    total = sum(q * (p or 0) for _, q, p in lines)
    await cb.message.answer(
        f"Заказ <b>{html.escape(number)}</b> сохранён: {html.escape(supplier)}, "
        f"{len(lines)} поз., {format_money(total)}.\n"
        "Когда товар приедет: /prihod → «📦 Принять поставку»."
    )


# ---------- 2. приём поставки ----------

def _order_button(o: P.Order) -> str:
    d = o.date.strftime("%d.%m") if o.date else ""
    return f"{o.number} · {o.supplier or '—'} · {d} · ждём {_q(o.missing)} шт"[:60]


def _order_lines_text(o: P.Order) -> str:
    out = [f"Заказ <b>{html.escape(o.number)}</b> · {html.escape(o.supplier or '—')} · {_date(o.date)}\n"]
    for i, l in enumerate(o.lines, start=1):
        out.append(f"{i}. {_item_label(l.product_id, l.name)}\n"
                   f"    заказано {_q(l.ordered)} · пришло {_q(l.received)} · не пришло <b>{_q(l.missing)}</b>")
    out.append(f"\nЖдём ещё: <b>{_q(o.missing)} шт</b>")
    return "\n".join(out)


@router.callback_query(F.data == "pur:recv")
async def pur_recv(cb: types.CallbackQuery, state: FSMContext):
    a = await _cb_access(cb)
    if a is None:
        return
    await state.clear()
    try:
        orders = P.open_orders(await _read_rows(a[0]))
    except Exception:
        log.exception("Не удалось прочитать заказы поставщикам")
        await cb.answer(READ_ERROR, show_alert=True)
        return
    await cb.answer()
    if not orders:
        await cb.message.answer("Открытых заказов нет. Для прихода без заказа — «⚡ Быстрый приход».")
        return
    kb = InlineKeyboardBuilder()
    for o in orders[:40]:
        kb.button(text=_order_button(o), callback_data=f"pur:r:{o.index}")
    kb.button(text="Отмена", callback_data="pur:x")
    kb.adjust(1)
    await cb.message.answer("Какой заказ принимаем?", reply_markup=kb.as_markup())


async def _load_order(cb: types.CallbackQuery, settings: Settings, idx: str) -> P.Order | None:
    try:
        order = P.find_order(await _read_rows(settings), P.order_number(int(idx)))
    except ValueError:
        order = None
    except Exception:
        log.exception("Не удалось прочитать заказы поставщикам")
        await cb.answer(READ_ERROR, show_alert=True)
        return None
    if order is None:
        await cb.answer("Заказ не найден в таблице.", show_alert=True)
    return order


@router.callback_query(F.data.startswith("pur:r:"))
async def pur_recv_order(cb: types.CallbackQuery, state: FSMContext):
    a = await _cb_access(cb)
    if a is None:
        return
    idx = cb.data.split(":")[2]
    order = await _load_order(cb, a[0], idx)
    if order is None:
        return
    await state.clear()
    await cb.answer()
    text = _order_lines_text(order)
    if order.closed:
        text += "\n\n⚠️ Заказ уже закрыт, но приход по нему всё равно можно записать."
    kb = InlineKeyboardBuilder()
    if order.missing > 0:
        kb.button(text="✅ Всё пришло", callback_data=f"pur:ra:{idx}")
    kb.button(text="✏️ Ввести вручную", callback_data=f"pur:rm:{idx}")
    kb.button(text="Отмена", callback_data="pur:x")
    kb.adjust(1)
    await _send(cb.message, text, kb.as_markup())


def _receipt_confirm_text(order: P.Order, receipt: list[P.ReceiptLine]) -> str:
    out = [f"Принимаем по заказу <b>{html.escape(order.number)}</b> ({html.escape(order.supplier or '—')}):\n"]
    for r in receipt:
        line = f"• {_item_label(r.product_id, r.name)} — <b>{_q(r.qty)} шт</b>"
        if r.over > 0:
            line += f" ⚠️ больше, чем ждали (ждали {_q(r.missing_before)})"
        out.append(line)
    left = P.still_missing(order, receipt)
    if left:
        out.append("\nПосле этого не придёт ещё:")
        out += [f"• {_item_label(l.product_id, l.name)} — {_q(n)} шт" for l, n in left]
    out.append("\nЗаписать приход?")
    return "\n".join(out)


async def _ask_receipt_confirm(message: types.Message, state: FSMContext, order: P.Order,
                               received: dict[str, float]) -> None:
    receipt = P.plan_receipt(order, received)
    if not receipt:
        await message.answer("Нечего принимать.")
        return
    await state.set_state(PurReceive.confirm)
    await state.update_data(order=order.index, recv={r.product_id: r.qty for r in receipt})
    await _send(message, _receipt_confirm_text(order, receipt), _cancel_kb(("✅ Записать приход", "pur:rok")))


@router.callback_query(F.data.startswith("pur:ra:"))
async def pur_recv_all(cb: types.CallbackQuery, state: FSMContext):
    a = await _cb_access(cb)
    if a is None:
        return
    order = await _load_order(cb, a[0], cb.data.split(":")[2])
    if order is None:
        return
    await cb.answer()
    await _ask_receipt_confirm(cb.message, state, order, P.plan_full_receipt(order))


@router.callback_query(F.data.startswith("pur:rm:"))
async def pur_recv_manual(cb: types.CallbackQuery, state: FSMContext):
    a = await _cb_access(cb)
    if a is None:
        return
    idx = cb.data.split(":")[2]
    order = await _load_order(cb, a[0], idx)
    if order is None:
        return
    await state.clear()
    await state.set_state(PurReceive.lines)
    await state.update_data(order=order.index)
    await cb.answer()
    await cb.message.answer(
        f"Что пришло по заказу <b>{html.escape(order.number)}</b>? По одному товару в строке:\n"
        "<code>товар количество</code>\nНапример:\n<code>c28 8\nc5 4</code>\n\nОтмена: /cancel"
    )


@router.message(PurReceive.lines, F.text, NOT_COMMAND)
async def pur_recv_lines(message: types.Message, state: FSMContext):
    a = await _msg_access(message)
    if a is None:
        return
    settings, inv, _ = a
    data = await state.get_data()
    try:
        order = P.find_order(await _read_rows(settings), P.order_number(int(data.get("order", 0))))
    except Exception:
        log.exception("Не удалось прочитать заказы поставщикам")
        await message.answer(READ_ERROR)
        return
    if order is None:
        await state.clear()
        await message.answer("Заказ не найден в таблице. Начните заново: /prihod")
        return
    parsed, errs = P.parse_lines(message.text or "", price="none")
    errors = [_line_err(e) for e in errs]
    received: dict[str, float] = {}
    for ln in parsed:
        where = f"{ln.lineno}) <code>{html.escape(ln.raw)}</code>"
        line = order.line(ln.token)
        if line is None:
            try:
                items, _ = await inv.search(ln.token, limit=50)
            except Exception:
                log.exception("Не удалось прочитать таблицу")
                await message.answer(READ_ERROR)
                return
            cands = [order.line(it.sku) for it in P.match_exact(ln.token, items)]
            cands = [c for c in cands if c is not None]
            if len(cands) == 1:
                line = cands[0]
            elif not cands:
                errors.append(f"{where} — этого товара нет в заказе {html.escape(order.number)}")
                continue
            else:
                errors.append(f"{where} — неоднозначно, укажите ID товара")
                continue
        received[line.product_id] = received.get(line.product_id, 0.0) + ln.qty
    if errors or not received:
        text = _errors_text(errors) if errors else "Не нашёл ни одной строки."
        await _send(message, text + "\n\nПришлите весь список заново. Формат: <code>товар количество</code>")
        return
    await _ask_receipt_confirm(message, state, order, received)


def _receipt_done_text(order: P.Order, receipt: list[P.ReceiptLine]) -> tuple[str, bool]:
    out = [f"✅ Приход по заказу <b>{html.escape(order.number)}</b> ({html.escape(order.supplier or '—')}) записан:"]
    out += [f"• {_item_label(r.product_id, r.name)} — {_q(r.qty)} шт" for r in receipt]
    left = P.still_missing(order, receipt)
    if left:
        out.append(f"\n📉 Недопоставка — ещё не пришло {_q(sum(n for _, n in left))} шт:")
        out += [f"• {_item_label(l.product_id, l.name)} — {_q(n)} шт" for l, n in left]
        out.append("\nЕсли остатка не будет — закройте заказ.")
    else:
        out.append("\nЗаказ получен полностью.")
    return "\n".join(out), bool(left)


@router.callback_query(PurReceive.confirm, F.data == "pur:rok")
async def pur_recv_ok(cb: types.CallbackQuery, state: FSMContext):
    a = await _cb_access(cb)
    if a is None:
        return
    settings, _, role = a
    data = await state.get_data()
    await state.clear()  # до записи: повторное нажатие не задвоит приход
    await _drop_kb(cb)
    await cb.answer()
    try:
        order = P.find_order(await _read_rows(settings), P.order_number(int(data.get("order", 0))))
    except Exception:
        log.exception("Не удалось прочитать заказы поставщикам")
        await cb.message.answer(READ_ERROR + " Приход не записан.")
        return
    if order is None:
        await cb.message.answer("Заказ не найден в таблице. Приход не записан.")
        return
    receipt = P.plan_receipt(order, {k: float(v) for k, v in (data.get("recv") or {}).items()})
    if not receipt:
        await cb.message.answer("Нечего записывать.")
        return
    movements = P.receipt_movements(order, receipt, dt.date.today())
    prices = {r.product_id: r.price for r in receipt}
    try:
        not_found = await P.write_receipt(settings.inventory_sheet_id, settings.google_service_account_file,
                                          movements, prices)
    except Exception:
        log.exception("Не удалось записать приход по заказу %s", order.number)
        await cb.message.answer(WRITE_ERROR)
        return
    text, has_left = _receipt_done_text(order, receipt)
    note = ""
    if not_found:
        note = ("\n\n⚠️ Себестоимость не обновлена — нет на листе «Товары»: "
                + ", ".join(html.escape(x) for x in not_found))
    kb = None
    if has_left:
        b = InlineKeyboardBuilder()
        b.button(text="🔒 Закрыть заказ", callback_data=f"pur:c:{order.index}")
        kb = b.as_markup()
    await _send(cb.message, text + note, kb)
    if role != OWNER:
        await _notify_owners(cb.bot, settings, cb.from_user, text)


# ---------- 3. быстрый приход ----------

@router.callback_query(F.data == "pur:quick")
async def pur_quick(cb: types.CallbackQuery, state: FSMContext):
    if await _cb_access(cb) is None:
        return
    await state.clear()
    await state.set_state(PurQuick.lines)
    await cb.answer()
    await cb.message.answer(
        "Быстрый приход без заказа. По одному товару в строке:\n"
        "<code>товар количество [цена_закупа]</code>\n"
        "Цену можно не писать; если указана — обновлю себестоимость. Например:\n"
        "<code>c28 10 1143\nc5 4</code>\n\nОтмена: /cancel"
    )


@router.message(PurQuick.lines, F.text, NOT_COMMAND)
async def pur_quick_lines(message: types.Message, state: FSMContext):
    a = await _msg_access(message)
    if a is None:
        return
    parsed, errs = P.parse_lines(message.text or "", price="optional")
    errors = [_line_err(e) for e in errs]
    try:
        resolved, rerr = await _resolve(a[1], parsed)
    except Exception:
        log.exception("Не удалось прочитать таблицу")
        await message.answer(READ_ERROR)
        return
    errors += rerr
    merged, conflicts = P.merge_lines([(pid, qty, price) for pid, qty, price, _ in resolved])
    errors += [f"<b>{html.escape(pid)}</b> — указан несколько раз с разной ценой" for pid in conflicts]
    if errors or not merged:
        text = _errors_text(errors) if errors else "Не нашёл ни одной строки."
        await _send(message, text + "\n\nПришлите весь список заново. Формат: <code>товар количество [цена]</code>")
        return
    names = {pid: name for pid, _, _, name in resolved}
    await state.set_state(PurQuick.confirm)
    await state.update_data(lines=[list(x) for x in merged])
    out = ["Быстрый приход:\n"]
    for pid, qty, price in merged:
        line = f"• {_item_label(pid, names.get(pid, ''))} — <b>{_q(qty)} шт</b>"
        if price:
            line += f", закуп {format_money(price)}"
        out.append(line)
    out.append("\nЗаписать приход?")
    await _send(message, "\n".join(out), _cancel_kb(("✅ Записать приход", "pur:qok")))


@router.callback_query(PurQuick.confirm, F.data == "pur:qok")
async def pur_quick_ok(cb: types.CallbackQuery, state: FSMContext):
    a = await _cb_access(cb)
    if a is None:
        return
    settings, inv, role = a
    data = await state.get_data()
    lines = [(str(p), float(q), (float(c) if c is not None else None)) for p, q, c in data.get("lines", [])]
    await state.clear()
    await _drop_kb(cb)
    await cb.answer()
    if not lines:
        await cb.message.answer("Нечего записывать.")
        return
    try:
        not_found = await P.write_receipt(settings.inventory_sheet_id, settings.google_service_account_file,
                                          P.quick_movements(lines, dt.date.today()),
                                          {pid: price for pid, _, price in lines})
    except Exception:
        log.exception("Не удалось записать быстрый приход")
        await cb.message.answer(WRITE_ERROR)
        return
    names = await _names(inv, [l[0] for l in lines])
    text = "✅ Приход записан:\n" + "\n".join(
        f"• {_item_label(pid, names.get(pid, ''))} — {_q(qty)} шт" for pid, qty, _ in lines)
    if any(price and price > 0 for _, _, price in lines):
        text += "\n\nСебестоимость обновлена по указанным ценам."
    if not_found:
        text += ("\n⚠️ Себестоимость не обновлена — нет на листе «Товары»: "
                 + ", ".join(html.escape(x) for x in not_found))
    await _send(cb.message, text)
    if role != OWNER:
        await _notify_owners(cb.bot, settings, cb.from_user, text)


# ---------- 4. закрыть заказ ----------

@router.callback_query(F.data == "pur:close")
async def pur_close(cb: types.CallbackQuery, state: FSMContext):
    a = await _cb_access(cb, need_owner=True)
    if a is None:
        return
    await state.clear()
    try:
        orders = P.open_orders(await _read_rows(a[0]))
    except Exception:
        log.exception("Не удалось прочитать заказы поставщикам")
        await cb.answer(READ_ERROR, show_alert=True)
        return
    await cb.answer()
    if not orders:
        await cb.message.answer("Открытых заказов нет — закрывать нечего.")
        return
    kb = InlineKeyboardBuilder()
    for o in orders[:40]:
        kb.button(text=_order_button(o), callback_data=f"pur:c:{o.index}")
    kb.button(text="Отмена", callback_data="pur:x")
    kb.adjust(1)
    await cb.message.answer("Какой заказ закрыть? Остаток по нему больше не ждём.", reply_markup=kb.as_markup())


@router.callback_query(F.data.startswith("pur:c:"))
async def pur_close_ask(cb: types.CallbackQuery):
    a = await _cb_access(cb, need_owner=True)
    if a is None:
        return
    idx = cb.data.split(":")[2]
    order = await _load_order(cb, a[0], idx)
    if order is None:
        return
    await cb.answer()
    if order.closed:
        await cb.message.answer(f"Заказ {html.escape(order.number)} уже закрыт.")
        return
    lines = [l for l in order.lines if l.missing > 0]
    text = (f"Закрыть заказ <b>{html.escape(order.number)}</b> ({html.escape(order.supplier or '—')})?\n"
            "Не придёт:\n"
            + "\n".join(f"• {_item_label(l.product_id, l.name)} — {_q(l.missing)} шт" for l in lines)
            + f"\n\nИтого недопоставка: <b>{_q(order.missing)} шт</b> на {format_money(order.missing_sum)}")
    kb = InlineKeyboardBuilder()
    kb.button(text="🔒 Да, закрыть", callback_data=f"pur:cok:{idx}")
    kb.button(text="Отмена", callback_data="pur:x")
    kb.adjust(1)
    await _send(cb.message, text, kb.as_markup())


@router.callback_query(F.data.startswith("pur:cok:"))
async def pur_close_ok(cb: types.CallbackQuery):
    a = await _cb_access(cb, need_owner=True)
    if a is None:
        return
    settings = a[0]
    order = await _load_order(cb, settings, cb.data.split(":")[2])
    if order is None:
        return
    await _drop_kb(cb)
    await cb.answer()
    if order.closed:
        await cb.message.answer(f"Заказ {html.escape(order.number)} уже закрыт.")
        return
    try:
        await P.close_order(settings.inventory_sheet_id, settings.google_service_account_file, order)
    except Exception:
        log.exception("Не удалось закрыть заказ %s", order.number)
        await cb.message.answer(WRITE_ERROR)
        return
    await cb.message.answer(
        f"🔒 Заказ <b>{html.escape(order.number)}</b> закрыт. "
        f"Недопоставка {_q(order.missing)} шт на {format_money(order.missing_sum)} — "
        "статус в таблице: «Закрыт, недопоставка»."
    )


# ---------- 5. недопоставки ----------

def _shortages_text(s: P.Shortages, show_money: bool) -> str:
    if not s.orders:
        return "Недопоставок нет: по открытым заказам всё пришло."
    out = ["📉 <b>Недопоставки</b> (открытые заказы)\n"]
    for o in s.orders:
        head = f"<b>{html.escape(o.number)}</b> · {html.escape(o.supplier or '—')} · {_date(o.date)}"
        if show_money:
            head += f" — {_q(o.missing)} шт, {format_money(o.missing_sum)}"
        else:
            head += f" — {_q(o.missing)} шт"
        out.append(head)
        for l in o.lines:
            line = f"• {_item_label(l.product_id, l.name)}: не пришло {_q(l.missing)} из {_q(l.ordered)}"
            if show_money and l.price:
                line += f" ({format_money(l.missing * l.price)})"
            out.append(line)
        out.append("")
    total = f"Итого не пришло: <b>{_q(s.units)} шт</b>"
    if show_money:
        total += f" на <b>{format_money(s.total)}</b> по цене закупа"
    out.append(total)
    return "\n".join(out)


async def _reply_shortages(message: types.Message, settings: Settings, role: str) -> None:
    try:
        s = P.shortages(await _read_rows(settings))
    except Exception:
        log.exception("Не удалось прочитать заказы поставщикам")
        await message.answer(READ_ERROR)
        return
    kb = None
    if s.orders and role == OWNER:
        b = InlineKeyboardBuilder()
        b.button(text="🔒 Закрыть заказ", callback_data="pur:close")
        kb = b.as_markup()
    # Цены закупа видит только владелец (продавец видит остатки и цены продажи).
    await _send(message, _shortages_text(s, show_money=role == OWNER), kb)


@router.message(Command("nedopostavki"))
async def cmd_nedopostavki(message: types.Message):
    a = await _msg_access(message)
    if a is None:
        return
    await _reply_shortages(message, a[0], a[2])


@router.callback_query(F.data == "pur:short")
async def pur_short(cb: types.CallbackQuery):
    a = await _cb_access(cb)
    if a is None:
        return
    await cb.answer()
    await _reply_shortages(cb.message, a[0], a[2])
