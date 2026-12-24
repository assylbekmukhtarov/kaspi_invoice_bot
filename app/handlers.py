from __future__ import annotations
import asyncio
import datetime
from aiogram import Router, F, types
from aiogram.filters import Command
from aiogram.types import FSInputFile
from pathlib import Path
from .storage import temp_workspace
from .processor import collect_input_files, process_layout
from .config import Settings

router = Router()

# Формат печати для всех накладных
PRINT_MODE = "THERMAL_75x120"

@router.message(Command("start"))
async def cmd_start(message: types.Message):
    text = "Привет! Пришлите ZIP или PDF с накладными Kaspi — верну PDF для термопринтера 75×120 мм."
    if Settings.from_env().inventory_sheet_id:
        text += ("\n\nОстатки: напишите название товара, ID (c28) или отсканируйте штрих-код. "
                 "Команды: /ostatok, /itogo, /malo.")
    await message.answer(
        text,
        # убираем старую клавиатуру выбора у тех, кто пользовался ботом раньше
        reply_markup=types.ReplyKeyboardRemove()
    )

async def _download_doc(bot, doc: types.Document, dest: Path):
    file = await bot.get_file(doc.file_id)
    await bot.download_file(file.file_path, destination=dest)

@router.message(F.document)
async def on_files(message: types.Message):
    settings = Settings.from_env()
    await message.chat.do("upload_document")

    with temp_workspace() as workdir:
        # Скачать все вложенные документы
        in_paths: list[Path] = []
        if message.document:
            dest = workdir / (message.document.file_name or "file.pdf")
            await _download_doc(message.bot, message.document, dest)
            in_paths.append(dest)

        # Распаковать ZIP и собрать PDF
        inputs = collect_input_files(in_paths, workdir)
        if not inputs:
            await message.answer("Внутри не найдено PDF.")
            return

        # Генерим имя исходя из текущей даты/времени
        now = datetime.datetime.now().strftime("%d%m%y%H%M")
        out_filename = f"result_{now}.pdf"
        out_pdf = workdir / out_filename

        # Обработка компоновки
        try:
            process_layout(PRINT_MODE, inputs, out_pdf)
        except Exception as e:
            await message.answer(f"Ошибка при обработке: {e}")
            return

        # Отправляем файл с именем result_ддммггЧЧММ.pdf
        await message.answer_document(
            FSInputFile(out_pdf), 
            caption=f"Готово! Файл: {out_filename}"
        )

@router.message()
async def fallback(message: types.Message):
    await message.answer(
        "Пришлите ZIP или PDF с накладными.",
        reply_markup=types.ReplyKeyboardRemove()
    )
