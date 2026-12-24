from __future__ import annotations
"""Команды бота для остатков из Google Таблицы и меню доступа владельца."""
import html
import logging
from aiogram import Router, F, types
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from .access import AccessStore, OWNER, SELLER, ROLES
from .config import Settings
from .inventory import Inventory, Item, format_money, format_qty

log = logging.getLogger(__name__)
router = Router()

_inventory: Inventory | None = None
_access: AccessStore | None = None


def get_inventory(settings: Settings) -> Inventory | None:
    global _inventory
    if _inventory is None and settings.inventory_sheet_id:
        _inventory = Inventory(settings.inventory_sheet_id, settings.google_service_account_file)
    return _inventory


def get_access(settings: Settings) -> AccessStore | None:
    global _access
    if _access is None and settings.inventory_sheet_id:
        _access = AccessStore(settings.inventory_sheet_id, settings.google_service_account_file,
                              settings.owner_ids)
    return _access


async def _role(user: types.User | None, settings: Settings) -> str | None:
    if user is None:
        return None
    acc = get_access(settings)
    if acc is None:
        return None
    try:
        return await acc.role_of(user.id)
    except Exception:
        log.exception("Не удалось прочитать лист «Доступ»")
        # Владельцы из .env работают, даже если таблица недоступна.
        return OWNER if user.id in settings.owner_ids else None


async def _guard(message: types.Message, need_owner: bool = False) -> tuple[Inventory, str] | None:
    """Проверить доступ. Возвращает (учёт, роль) или None, если ответ уже отправлен."""
    settings = Settings.from_env()
    inv = get_inventory(settings)
    if inv is None:
        await message.answer("Учёт не подключён: не задан INVENTORY_SHEET_ID.")
        return None
    role = await _role(message.from_user, settings)
    uid = message.from_user.id if message.from_user else "?"
    if role is None:
        await message.answer(
            f"Нет доступа к учёту.\nВаш Telegram ID: <code>{uid}</code>\n"
            "Передайте его владельцу магазина, чтобы он добавил вас."
        )
        return None
    if need_owner and role != OWNER:
        await message.answer("Это доступно только владельцу.")
        return None
    return inv, role


def _format_item(it: Item) -> str:
    title = html.escape(it.name or "без названия")
    line = f"<b>{html.escape(it.sku)}</b> · {title}"
    if it.attrs:
        line += f" ({html.escape(it.attrs)})"
    stock = f"<b>{format_qty(it.stock)} шт</b>"
    if it.stock <= 0:
        stock = "нет в наличии"
    elif it.status == "Мало":
        stock += " ⚠️ мало"
    details = [f"Остаток: {stock}"]
    if it.price:
        details.append(f"цена {format_money(it.price)}")
    if it.barcode:
        details.append(f"штрих-код {html.escape(it.barcode)}")
    return line + "\n" + " · ".join(details)


async def _reply_search(message: types.Message, inv: Inventory, query: str) -> None:
    try:
        items, total = await inv.search(query)
    except Exception:
        log.exception("Не удалось прочитать таблицу")
        await message.answer("Не получилось прочитать таблицу учёта. Попробуйте ещё раз через минуту.")
        return
    if not items:
        await message.answer(f"Ничего не нашёл по запросу «{html.escape(query)}».")
        return
    text = "\n\n".join(_format_item(it) for it in items)
    if total > len(items):
        text += f"\n\nПоказано {len(items)} из {total}. Уточните запрос."
    await message.answer(text)


# ---------- общие команды ----------

@router.message(Command("myid"))
async def cmd_myid(message: types.Message):
    uid = message.from_user.id if message.from_user else "?"
    await message.answer(f"Ваш Telegram ID: <code>{uid}</code>")


@router.message(Command("ostatok", "o"))
async def cmd_ostatok(message: types.Message, command: CommandObject):
    g = await _guard(message)
    if g is None:
        return
    if not command.args:
        await message.answer(
            "Напишите, что искать: <code>/ostatok esse</code>, ID (<code>/ostatok c28</code>) "
            "или штрих-код. Можно и без команды: просто отправьте название."
        )
        return
    await _reply_search(message, g[0], command.args)


@router.message(Command("itogo"))
async def cmd_itogo(message: types.Message):
    g = await _guard(message, need_owner=True)
    if g is None:
        return
    try:
        t = await g[0].totals()
    except Exception:
        log.exception("Не удалось прочитать таблицу")
        await message.answer("Не получилось прочитать таблицу учёта.")
        return
    await message.answer(
        f"На остатке: <b>{html.escape(t.units)} шт</b>\n"
        f"По себестоимости: <b>{html.escape(t.cost)}</b>\n"
        f"Позиций нет в наличии: {html.escape(t.out_of_stock)}"
    )


@router.message(Command("malo"))
async def cmd_malo(message: types.Message):
    g = await _guard(message)
    if g is None:
        return
    items = await g[0].low_stock()
    if not items:
        await message.answer("Товаров ниже минимального остатка нет. "
                             "Минимум задаётся в столбце «Мин. остаток» на листе «Товары».")
        return
    await message.answer("Заканчиваются:\n\n" + "\n\n".join(_format_item(it) for it in items[:30]))


# ---------- меню доступа (только владелец) ----------

class AddMember(StatesGroup):
    waiting_id = State()
    waiting_role = State()


def _menu_kb():
    kb = InlineKeyboardBuilder()
    kb.button(text="➕ Добавить", callback_data="acc:add")
    kb.button(text="📋 Список", callback_data="acc:list")
    return kb.as_markup()


async def _owner_cb(cb: types.CallbackQuery) -> AccessStore | None:
    settings = Settings.from_env()
    if await _role(cb.from_user, settings) != OWNER:
        await cb.answer("Только для владельца", show_alert=True)
        return None
    return get_access(settings)


@router.message(Command("dostup"))
async def cmd_dostup(message: types.Message, state: FSMContext):
    if await _guard(message, need_owner=True) is None:
        return
    await state.clear()
    await message.answer(
        "Доступ к учёту.\n\n"
        f"<b>{OWNER}</b> видит всё, включая себестоимость и итоги, и управляет доступом.\n"
        f"<b>{SELLER}</b> видит остатки и цены продажи.",
        reply_markup=_menu_kb(),
    )


@router.callback_query(F.data == "acc:add")
async def acc_add(cb: types.CallbackQuery, state: FSMContext):
    if await _owner_cb(cb) is None:
        return
    await state.set_state(AddMember.waiting_id)
    await cb.message.answer(
        "Пришлите Telegram ID человека (только цифры).\n"
        "Он может узнать его, написав этому боту /myid.\n\nОтмена: /cancel"
    )
    await cb.answer()


@router.message(Command("cancel"))
async def cmd_cancel(message: types.Message, state: FSMContext):
    await state.clear()
    await message.answer("Отменено.")


@router.message(AddMember.waiting_id, F.text)
async def acc_got_id(message: types.Message, state: FSMContext):
    raw = (message.text or "").strip().replace(" ", "")
    if not raw.isdigit():
        await message.answer("Нужен числовой ID, например <code>123456789</code>. Отмена: /cancel")
        return
    await state.update_data(user_id=int(raw))
    await state.set_state(AddMember.waiting_role)
    kb = InlineKeyboardBuilder()
    for r in ROLES:
        kb.button(text=r, callback_data=f"acc:role:{r}")
    await message.answer(f"Какая роль у <code>{raw}</code>?", reply_markup=kb.as_markup())


@router.callback_query(AddMember.waiting_role, F.data.startswith("acc:role:"))
async def acc_got_role(cb: types.CallbackQuery, state: FSMContext):
    acc = await _owner_cb(cb)
    if acc is None:
        return
    role = cb.data.split(":", 2)[2]
    data = await state.get_data()
    user_id = data.get("user_id")
    await state.clear()
    if role not in ROLES or not user_id:
        await cb.answer("Что-то пошло не так, начните заново: /dostup", show_alert=True)
        return
    # Имя подтянется, только если человек уже писал боту; иначе останется пустым.
    name = ""
    try:
        chat = await cb.bot.get_chat(user_id)
        name = " ".join(x for x in (chat.first_name, chat.last_name) if x) or (chat.username or "")
    except Exception:
        pass
    try:
        await acc.add(user_id, name, role, cb.from_user.id)
    except Exception:
        log.exception("Не удалось записать на лист «Доступ»")
        await cb.message.answer("Не получилось записать в таблицу. Попробуйте ещё раз.")
        await cb.answer()
        return
    who = f"{html.escape(name)} (<code>{user_id}</code>)" if name else f"<code>{user_id}</code>"
    await cb.message.edit_text(f"Готово: {who} — {role}.")
    await cb.answer()
    try:
        await cb.bot.send_message(user_id, f"Вам открыт доступ к учёту магазина. Роль: {role}.\n"
                                           "Напишите название товара, чтобы узнать остаток.")
    except Exception:
        # Человек ещё не запускал бота — сообщение придёт, только когда он нажмёт /start.
        await cb.message.answer("Человек ещё не писал боту, поэтому уведомление не отправлено. "
                                "Доступ уже работает: пусть откроет бота и нажмёт /start.")


@router.callback_query(F.data == "acc:list")
async def acc_list(cb: types.CallbackQuery):
    acc = await _owner_cb(cb)
    if acc is None:
        return
    members = await acc.members()
    settings = Settings.from_env()
    lines = [f"<code>{oid}</code> — {OWNER} (из настроек бота)" for oid in sorted(settings.owner_ids)]
    kb = InlineKeyboardBuilder()
    for m in members:
        label = html.escape(m.name) if m.name else "без имени"
        lines.append(f"<code>{m.user_id}</code> — {m.role}, {label}")
        kb.button(text=f"❌ {m.name or m.user_id}", callback_data=f"acc:del:{m.user_id}")
    kb.adjust(1)
    text = "Доступ есть у:\n\n" + ("\n".join(lines) if lines else "никого")
    if members:
        text += "\n\nНажмите на человека, чтобы убрать доступ."
    await cb.message.answer(text, reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("acc:del:"))
async def acc_del_ask(cb: types.CallbackQuery):
    if await _owner_cb(cb) is None:
        return
    uid = cb.data.split(":", 2)[2]
    kb = InlineKeyboardBuilder()
    kb.button(text="Да, убрать", callback_data=f"acc:delok:{uid}")
    kb.button(text="Нет", callback_data="acc:delno")
    await cb.message.answer(f"Убрать доступ у <code>{uid}</code>?", reply_markup=kb.as_markup())
    await cb.answer()


@router.callback_query(F.data.startswith("acc:delok:"))
async def acc_del_ok(cb: types.CallbackQuery):
    acc = await _owner_cb(cb)
    if acc is None:
        return
    uid = int(cb.data.split(":", 2)[2])
    ok = await acc.remove(uid)
    await cb.message.edit_text(f"Доступ у <code>{uid}</code> убран." if ok else "Этого человека уже нет в списке.")
    await cb.answer()


@router.callback_query(F.data == "acc:delno")
async def acc_del_no(cb: types.CallbackQuery):
    await cb.message.edit_text("Оставили как есть.")
    await cb.answer()


# ---------- текстовый поиск (последним) ----------

@router.message(StateFilter(None), F.text & ~F.text.startswith("/"))
async def on_text_search(message: types.Message):
    """Любой текст без команды — поиск остатка (название, ID или штрих-код со сканера)."""
    settings = Settings.from_env()
    if not settings.inventory_sheet_id:
        await message.answer("Пришлите ZIP или PDF с накладными.")
        return
    g = await _guard(message)
    if g is None:
        return
    await _reply_search(message, g[0], message.text or "")
