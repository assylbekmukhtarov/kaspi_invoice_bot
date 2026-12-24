from __future__ import annotations
import asyncio
from aiogram import Bot, Dispatcher, types
from aiogram.fsm.storage.memory import MemoryStorage
from .handlers import router
from .inventory_handlers import router as inventory_router
from .kaspi_handlers import router as kaspi_router, get_kaspi_sync, kaspi_loop
from .purchase_handlers import router as purchase_router
from .revision_handlers import router as revision_router, daily_summary_loop
from .stocktake_handlers import router as stocktake_router
from .sheet_journal import cost_freeze_loop
from .config import Settings
from .logging_conf import setup_logging
from dotenv import load_dotenv
from aiogram.client.default import DefaultBotProperties
load_dotenv()

def run():
    load_dotenv()
    setup_logging()
    settings = Settings.from_env()
    if not settings.bot_token:
        raise RuntimeError("BOT_TOKEN is missing in .env")
    bot = Bot(token=settings.bot_token,default=DefaultBotProperties(parse_mode='HTML'))
    dp = Dispatcher(storage=MemoryStorage())
    # Kaspi первым: его шаг «пришлите ID товара» должен сработать раньше текстового поиска учёта.
    dp.include_router(kaspi_router)
    # Приход, ревизия и инвентаризация: их текстовые шаги привязаны к своим состояниям диалога,
    # поэтому они должны стоять раньше общего текстового поиска учёта.
    dp.include_router(purchase_router)
    dp.include_router(revision_router)
    dp.include_router(stocktake_router)
    # Затем учёт: он ловит команды остатков и текстовый поиск, накладные (документы) идут дальше.
    dp.include_router(inventory_router)
    dp.include_router(router)

    async def _main():
        await bot.set_my_commands([
            types.BotCommand(command="start", description="Начать работу"),
            types.BotCommand(command="ostatok", description="Остаток товара: /ostatok название, ID или штрих-код"),
            types.BotCommand(command="itogo", description="Итого на складе"),
            types.BotCommand(command="malo", description="Что заканчивается"),
            types.BotCommand(command="prihod", description="Приход товара и заказы поставщикам"),
            types.BotCommand(command="nedopostavki", description="Недопоставки по заказам"),
            types.BotCommand(command="inventarizaciya", description="Инвентаризация: пересчёт товара"),
            types.BotCommand(command="reviziya", description="Ревизия за период (для владельца)"),
            types.BotCommand(command="dostup", description="Доступ сотрудников (для владельца)"),
            types.BotCommand(command="myid", description="Мой Telegram ID"),
            types.BotCommand(command="kaspi", description="Проверить заказы Kaspi сейчас"),
            types.BotCommand(command="uvedomleniya", description="Уведомления о заказах Kaspi"),
        ])
        kaspi_task = None  # ссылка держит задачу живой, пока работает бот
        if get_kaspi_sync(settings) is not None:
            kaspi_task = asyncio.create_task(kaspi_loop(bot, settings))
        summary_task = asyncio.create_task(daily_summary_loop(bot, settings))
        freeze_task = None
        if settings.inventory_sheet_id:
            # Фиксирует себестоимость в строках «Движений», внесённых вручную в таблице.
            freeze_task = asyncio.create_task(
                cost_freeze_loop(settings.inventory_sheet_id, settings.google_service_account_file))
        try:
            await dp.start_polling(bot)
        finally:
            summary_task.cancel()
            if freeze_task is not None:
                freeze_task.cancel()
            if kaspi_task is not None:
                kaspi_task.cancel()

    asyncio.run(_main())
