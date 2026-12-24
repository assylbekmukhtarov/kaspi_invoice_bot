"""Команда /pricelist: прайс-лист Kaspi из таблицы — файл, ссылка и обновление на Диске."""
from __future__ import annotations

import asyncio
import html
import logging

from aiogram import Router, types
from aiogram.filters import Command
from aiogram.types import BufferedInputFile

from . import kaspi_pricelist as kp
from .config import Settings
from .inventory_handlers import _guard

log = logging.getLogger(__name__)
router = Router()


def pricelist_ready(settings: Settings) -> bool:
    return bool(settings.inventory_sheet_id and settings.kaspi_merchant_id)


@router.message(Command("pricelist"))
async def cmd_pricelist(message: types.Message):
    if await _guard(message, need_owner=True) is None:
        return
    settings = Settings.from_env()
    if not pricelist_ready(settings):
        await message.answer("Прайс-лист не настроен: не задан KASPI_MERCHANT_ID (ID партнёра из кабинета Kaspi).")
        return
    await message.chat.do("upload_document")
    try:
        res = await asyncio.to_thread(kp.build, settings.inventory_sheet_id, settings.google_service_account_file,
                                      settings.kaspi_company, settings.kaspi_merchant_id, settings.kaspi_store_id)
    except Exception:
        log.exception("Не удалось собрать прайс-лист")
        await message.answer("Не получилось собрать прайс-лист из таблицы. Попробуйте ещё раз через минуту.")
        return

    in_stock = sum(1 for o in res.offers if o.stock > 0)
    lines = [
        "<b>Прайс-лист Kaspi</b>",
        f"Товаров: {len(res.offers)} · в наличии: {in_stock} · нет в наличии: {len(res.offers) - in_stock}",
        f"Всего на складе {html.escape(settings.kaspi_store_id)}: {sum(o.stock for o in res.offers)} шт",
    ]
    if settings.kaspi_pricelist_file_id:
        try:
            await asyncio.to_thread(kp.upload_to_drive, settings.google_service_account_file,
                                    settings.kaspi_pricelist_file_id, res.xml)
            url = kp.public_url(settings.kaspi_pricelist_file_id)
            lines += ["", "Файл на Google Диске обновлён. Ссылка для автоматической загрузки в кабинете Kaspi "
                          "(Товары → Загрузить прайс-лист → Автоматическая загрузка):",
                      f"<code>{html.escape(url)}</code>"]
        except Exception:
            log.exception("Не удалось обновить прайс-лист на Диске")
            lines += ["", "⚠️ Не получилось обновить файл на Google Диске — загрузите файл ниже вручную."]
    if res.skipped:
        lines += ["", f"⚠️ Не попали в прайс-лист ({len(res.skipped)}) — Kaspi снимет их с продажи:"]
        lines += [f"• {html.escape(pid)}: {html.escape(reason)}" for pid, reason in res.skipped[:15]]
    lines += ["", "Kaspi снимает с продажи товары, которых нет в прайс-листе. "
                  "Цены и остатки в файле — из таблицы, ручные правки в кабинете будут перезаписаны."]
    await message.answer("\n".join(lines))
    await message.answer_document(BufferedInputFile(res.xml.encode("utf-8"), filename="kaspi_pricelist.xml"),
                                  caption="Файл для ручной загрузки: кабинет Kaspi → Товары → Загрузить прайс-лист")
