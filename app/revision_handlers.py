"""Команда /reviziya (ревизия за период) и ежедневная сводка владельцам."""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import logging

from aiogram import Bot, F, Router, types
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from . import sheet_journal as sj
from .access import OWNER
from .config import Settings
from .inventory_handlers import _guard, _role
from .kaspi_handlers import _broadcast
from .revision import (
    PRESETS, Period, build_report, fmt_date, format_report, kz_now, kz_today,
    parse_period, parse_summary_time, should_send, summary_enabled,
)

log = logging.getLogger(__name__)
router = Router()

REVISION_SHEET = "Ревизия"
CHECK_EVERY = 60            # секунд между проверками времени сводки
SETTINGS_TTL = 600          # как часто перечитывать «Настройки»!B7:B8, секунд


class RevisionStates(StatesGroup):
    waiting_period = State()


# ---------- данные ----------

async def load_report(settings: Settings, period: Period, title: str = "Ревизия") -> str:
    sid, key = settings.inventory_sheet_id, settings.google_service_account_file
    journal = await sj.aread_rows(sid, key, sj.JOURNAL)
    try:
        purchases = await sj.aread_rows(sid, key, sj.PURCHASES)
    except Exception:
        # Листа заказов может ещё не быть — отчёт по продажам всё равно нужен.
        log.warning("Не удалось прочитать лист «%s»", sj.PURCHASES, exc_info=True)
        purchases = []
    rep = build_report(journal, purchases, period.date_from, period.date_to)
    return format_report(rep, title)


def _write_period(sheet_id: str, key_file: str, period: Period) -> None:
    ws = sj._open(sheet_id, key_file).worksheet(REVISION_SHEET)
    ws.update([[fmt_date(period.date_from)], [fmt_date(period.date_to)]], "B3:B4",
              value_input_option="USER_ENTERED")


# ---------- клавиатуры ----------

def _periods_kb() -> types.InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="Сегодня", callback_data="rev:p:today")
    kb.button(text="Вчера", callback_data="rev:p:yesterday")
    kb.button(text="7 дней", callback_data="rev:p:7d")
    kb.button(text="Этот месяц", callback_data="rev:p:month")
    kb.button(text="Прошлый месяц", callback_data="rev:p:prev")
    kb.button(text="Свой период", callback_data="rev:custom")
    kb.adjust(3, 2, 1)
    return kb.as_markup()


def sheet_kb(period: Period) -> types.InlineKeyboardMarkup:
    kb = InlineKeyboardBuilder()
    kb.button(text="📊 Показать в таблице",
              callback_data=f"rev:sh:{period.date_from:%Y%m%d}:{period.date_to:%Y%m%d}")
    return kb.as_markup()


# ---------- команды ----------

async def _owner_cb(cb: types.CallbackQuery) -> Settings | None:
    settings = Settings.from_env()
    if not settings.inventory_sheet_id:
        await cb.answer("Учёт не подключён", show_alert=True)
        return None
    if await _role(cb.from_user, settings) != OWNER:
        await cb.answer("Только для владельца", show_alert=True)
        return None
    return settings


async def _send_report(message: types.Message, settings: Settings, period: Period) -> None:
    try:
        text = await load_report(settings, period)
    except Exception:
        log.exception("Не удалось собрать ревизию")
        await message.answer("Не получилось прочитать таблицу учёта. Попробуйте ещё раз через минуту.")
        return
    await message.answer(text, reply_markup=sheet_kb(period))


@router.message(Command("reviziya"))
async def cmd_reviziya(message: types.Message, state: FSMContext):
    if await _guard(message, need_owner=True) is None:
        return
    await state.clear()
    await message.answer("Ревизия за какой период?", reply_markup=_periods_kb())


@router.callback_query(F.data.startswith("rev:p:"))
async def rev_preset(cb: types.CallbackQuery, state: FSMContext):
    settings = await _owner_cb(cb)
    if settings is None:
        return
    fn = PRESETS.get(cb.data.split(":", 2)[2])
    if fn is None:
        await cb.answer("Неизвестный период", show_alert=True)
        return
    await state.clear()
    await cb.answer("Считаю…")
    await _send_report(cb.message, settings, fn(kz_today()))


@router.callback_query(F.data == "rev:custom")
async def rev_custom(cb: types.CallbackQuery, state: FSMContext):
    if await _owner_cb(cb) is None:
        return
    await state.set_state(RevisionStates.waiting_period)
    await cb.message.answer(
        "Напишите период:\n"
        "<code>01.12.2026-24.12.2026</code>\n"
        "<code>01.12-15.12</code> (текущий год)\n"
        "или одну дату: <code>24.12.2026</code>\n\nОтмена: /cancel"
    )
    await cb.answer()


@router.message(RevisionStates.waiting_period, F.text & ~F.text.startswith("/"))
async def rev_got_period(message: types.Message, state: FSMContext):
    g = await _guard(message, need_owner=True)
    if g is None:
        await state.clear()
        return
    try:
        period = parse_period(message.text or "", kz_today())
    except ValueError as e:
        await message.answer(f"{html.escape(str(e))}.\nПример: <code>01.12.2026-24.12.2026</code>. "
                             "Отмена: /cancel")
        return
    await state.clear()
    await _send_report(message, Settings.from_env(), period)


@router.callback_query(F.data.startswith("rev:sh:"))
async def rev_show_in_sheet(cb: types.CallbackQuery):
    settings = await _owner_cb(cb)
    if settings is None:
        return
    try:
        _, _, a, b = cb.data.split(":")
        period = Period(dt.datetime.strptime(a, "%Y%m%d").date(), dt.datetime.strptime(b, "%Y%m%d").date())
    except ValueError:
        await cb.answer("Не понял период", show_alert=True)
        return
    try:
        await asyncio.to_thread(_write_period, settings.inventory_sheet_id,
                                settings.google_service_account_file, period)
    except Exception:
        log.exception("Не удалось записать период на лист «%s»", REVISION_SHEET)
        await cb.answer("Не получилось записать в таблицу", show_alert=True)
        return
    await cb.answer()
    await cb.message.answer(f"Лист «{REVISION_SHEET}» теперь показывает период {period.label}.")


# ---------- ежедневная сводка ----------

async def _read_summary_settings(settings: Settings) -> tuple[bool, tuple[int, int]]:
    cells = await asyncio.to_thread(sj.read_cells, settings.inventory_sheet_id,
                                    settings.google_service_account_file, sj.SETTINGS, "B7:B8")
    b7 = cells[0][0] if len(cells) > 0 and cells[0] else ""
    b8 = cells[1][0] if len(cells) > 1 and cells[1] else ""
    return summary_enabled(b7), parse_summary_time(b8)


async def daily_summary_loop(bot: Bot, settings: Settings) -> None:
    """Раз в день в заданное время (B8, по умолчанию 21:00, UTC+5) шлёт владельцам
    ревизию за сегодня, если в B7 не «Нет». Никогда не падает."""
    if not settings.inventory_sheet_id:
        return
    enabled, target = True, parse_summary_time("")
    loaded_at = None
    try:
        enabled, target = await _read_summary_settings(settings)
        loaded_at = kz_now()
    except Exception:
        log.warning("Не удалось прочитать настройки сводки, беру 21:00", exc_info=True)

    now = kz_now()
    # Бот запущен уже после времени сводки — за сегодня не шлём.
    start = now.replace(hour=target[0], minute=target[1], second=0, microsecond=0)
    last_sent: dt.date | None = now.date() if now >= start else None

    while True:
        try:
            now = kz_now()
            if loaded_at is None or (now - loaded_at).total_seconds() >= SETTINGS_TTL:
                try:
                    enabled, target = await _read_summary_settings(settings)
                    loaded_at = now
                except Exception:
                    log.warning("Не удалось прочитать настройки сводки", exc_info=True)
            if should_send(now, target, last_sent):
                if enabled:
                    period = Period(now.date(), now.date())
                    # Если таблица не прочиталась — исключение, last_sent не меняется,
                    # и через минуту будет новая попытка (в пределах часа после времени сводки).
                    text = await load_report(settings, period, title="Сводка за день")
                    await _broadcast(bot, settings, [(text, sheet_kb(period))])
                last_sent = now.date()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ежедневная сводка не удалась")
        await asyncio.sleep(CHECK_EVERY)
