"""Прайс-лист Kaspi (XML) из Google Таблицы учёта.

Kaspi забирает файл по постоянной ссылке раз в час и выставляет на продажу ровно
то, что в нём есть: цену и остаток на складе (PP1). Товар, которого нет в файле,
Kaspi снимает с продажи, поэтому в файл попадают ВСЕ товары с заполненным
«Артикулом» (SKU Kaspi), а закончившиеся — с available="no", а не исключаются.

Формат — по гиду Kaspi «Как настроить автоматическую загрузку прайс-листа»
(guide.kaspi.kz/partner/ru/shop/goods/price_list/q3251).
"""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import logging
import re
from dataclasses import dataclass
from xml.sax.saxutils import escape, quoteattr

from .sheet_journal import GOODS, STOCK, read_rows, to_number

log = logging.getLogger(__name__)

SKU_RE = re.compile(r"^[0-9A-Za-z_\-]{1,20}$")   # Kaspi: цифры и латиница, до 20 символов


@dataclass
class Offer:
    sku: str
    model: str
    brand: str
    price: int
    stock: int


@dataclass
class BuildResult:
    xml: str
    offers: list[Offer]
    skipped: list[tuple[str, str]]   # (ID товара, причина)


def collect_offers(goods_rows: list[dict], stock_rows: list[dict]) -> tuple[list[Offer], list[tuple[str, str]]]:
    """Товары с «Артикулом» -> предложения Kaspi. Возвращает (предложения, пропущенные с причиной)."""
    stock = {str(r.get("ID", "")).strip(): to_number(r.get("Остаток всего, шт", 0)) for r in stock_rows}
    offers: list[Offer] = []
    skipped: list[tuple[str, str]] = []
    seen: set[str] = set()
    for g in goods_rows:
        pid = str(g.get("ID", "")).strip()
        raw = str(g.get("Артикул", "")).strip()
        if not pid or not raw:
            continue                      # не продаётся на Kaspi (например, сигареты)
        # В ячейке может быть несколько SKU через запятую — берём первый, остальные — старые привязки.
        sku = re.split(r"[;,]", raw)[0].strip()
        name = str(g.get("Название", "")).strip()
        price = round(to_number(g.get("Цена продажи, ₸", 0)))
        if not SKU_RE.match(sku):
            skipped.append((pid, f"артикул «{sku}» не подходит Kaspi (латиница/цифры, до 20 символов)"))
            continue
        if sku in seen:
            skipped.append((pid, f"артикул {sku} повторяется"))
            continue
        if not name:
            skipped.append((pid, "нет названия"))
            continue
        if price <= 0:
            skipped.append((pid, "нет цены продажи"))
            continue
        seen.add(sku)
        qty = max(0, int(stock.get(pid, 0)))
        brand = str(g.get("Другие характеристики", "")).strip()
        offers.append(Offer(sku, name, brand, price, qty))
    return offers, skipped


def render_xml(offers: list[Offer], company: str, merchant_id: str, store_id: str = "PP1",
               now: dt.datetime | None = None) -> str:
    now = now or dt.datetime.now()
    out = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<kaspi_catalog date={quoteattr(now.strftime("%Y-%m-%d %H:%M"))} xmlns="kaspiShopping" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        'xsi:schemaLocation="kaspiShopping http://kaspi.kz/kaspishopping.xsd">',
        f"  <company>{escape(company)}</company>",
        f"  <merchantid>{escape(merchant_id)}</merchantid>",
        "  <offers>",
    ]
    for o in offers:
        available = "yes" if o.stock > 0 else "no"
        out.append(f"    <offer sku={quoteattr(o.sku)}>")
        out.append(f"      <model>{escape(o.model)}</model>")
        if o.brand:
            out.append(f"      <brand>{escape(o.brand)}</brand>")
        out.append("      <availabilities>")
        out.append(f'        <availability available="{available}" storeId={quoteattr(store_id)} '
                   f'stockCount="{o.stock}"/>')
        out.append("      </availabilities>")
        out.append(f"      <price>{o.price}</price>")
        out.append("    </offer>")
    out += ["  </offers>", "</kaspi_catalog>", ""]
    return "\n".join(out)


def content_hash(offers: list[Offer]) -> str:
    """Хеш содержимого без даты — чтобы не перезаливать файл, если ничего не изменилось."""
    h = hashlib.sha256()
    for o in offers:
        h.update(f"{o.sku}|{o.model}|{o.brand}|{o.price}|{o.stock}\n".encode())
    return h.hexdigest()


def build(sheet_id: str, key_file: str, company: str, merchant_id: str, store_id: str = "PP1") -> BuildResult:
    goods = read_rows(sheet_id, key_file, GOODS)
    stock = read_rows(sheet_id, key_file, STOCK)
    offers, skipped = collect_offers(goods, stock)
    return BuildResult(render_xml(offers, company, merchant_id, store_id), offers, skipped)


# ---------- публикация на Google Диске ----------

def upload_to_drive(key_file: str, file_id: str, xml: str) -> None:
    """Заменить содержимое файла на Google Диске (ссылка остаётся прежней).

    Файл принадлежит владельцу таблицы и расшарен сервисному аккаунту как редактору:
    у сервисного аккаунта нет своего места на Диске, поэтому бот только обновляет
    существующий файл, а не создаёт новый.
    """
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials

    creds = Credentials.from_service_account_file(
        key_file, scopes=["https://www.googleapis.com/auth/drive"])
    session = AuthorizedSession(creds)
    url = f"https://www.googleapis.com/upload/drive/v3/files/{file_id}?uploadType=media&supportsAllDrives=true"
    resp = session.patch(url, data=xml.encode("utf-8"),
                         headers={"Content-Type": "application/xml; charset=utf-8"}, timeout=60)
    if resp.status_code >= 400:
        raise RuntimeError(f"Google Диск отклонил обновление прайс-листа ({resp.status_code}): {resp.text[:200]}")


def public_url(file_id: str) -> str:
    """Прямая ссылка на скачивание файла (её вставляют в кабинет Kaspi).

    Обычная ссылка drive.google.com/uc для XML отдаёт страницу «проверка на вирусы»,
    а эта сразу отдаёт сам файл (проверено curl: 200, без редиректов).
    """
    return f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"


async def pricelist_loop(sheet_id: str, key_file: str, file_id: str, company: str,
                         merchant_id: str, store_id: str = "PP1", interval: int = 300) -> None:
    """Фоном пересобирает прайс-лист и заливает на Диск, когда меняются цены или остатки."""
    last = None
    while True:
        try:
            res = await asyncio.to_thread(build, sheet_id, key_file, company, merchant_id, store_id)
            h = content_hash(res.offers)
            if h != last:
                await asyncio.to_thread(upload_to_drive, key_file, file_id, res.xml)
                last = h
                log.info("Прайс-лист Kaspi обновлён: %d товаров, в наличии %d, пропущено %d",
                         len(res.offers), sum(1 for o in res.offers if o.stock > 0), len(res.skipped))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Не удалось обновить прайс-лист Kaspi")
        await asyncio.sleep(interval)
