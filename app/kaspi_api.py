"""Асинхронный клиент Kaspi Shop API (заказы продавца).

Документация Kaspi: https://kaspi.kz/merchantcabinet/support/display/Support/REST+API
Формат ответов — JSON:API. Клиент только читает заказы и ничего не меняет в Kaspi.
"""
from __future__ import annotations
import datetime as dt
import logging
from dataclasses import dataclass, field

import aiohttp

log = logging.getLogger(__name__)

BASE_URL = "https://kaspi.kz/shop/api/v2"
JSONAPI = "application/vnd.api+json"

# Состояния заказа, по которым опрашиваем API (фильтр обязателен).
STATES = ("NEW", "SIGN_REQUIRED", "PICKUP", "DELIVERY", "KASPI_DELIVERY", "ARCHIVE")
# Статусы, при которых заказ считается отменённым или возвращённым.
CANCEL_STATUSES = frozenset({
    "CANCELLED", "CANCELLING", "RETURNED",
    "KASPI_DELIVERY_RETURN_REQUESTED", "RETURN_ACCEPTED_BY_MERCHANT",
})


class KaspiApiError(RuntimeError):
    pass


@dataclass
class OrderLine:
    sku: str          # артикул продавца в Kaspi
    name: str
    quantity: int
    price: float      # цена за штуку
    category: str = ""  # категория Kaspi (от неё зависит % комиссии)


@dataclass
class Order:
    id: str
    code: str         # номер заказа, который видит продавец
    created: dt.datetime
    state: str
    status: str
    total: float
    delivery_cost: float
    lines: list[OrderLine] = field(default_factory=list)

    @property
    def cancelled(self) -> bool:
        return self.status in CANCEL_STATUSES


def _ms(t: dt.datetime) -> int:
    return int(t.timestamp() * 1000)


def parse_order(item: dict) -> Order:
    a = item.get("attributes", {})
    created_ms = a.get("creationDate") or 0
    return Order(
        id=str(item.get("id", "")),
        code=str(a.get("code", "")),
        created=dt.datetime.fromtimestamp(created_ms / 1000),
        state=str(a.get("state", "")),
        status=str(a.get("status", "")),
        total=float(a.get("totalPrice") or 0),
        delivery_cost=float(a.get("deliveryCostForSeller") or 0),
    )


def parse_entry(item: dict, included: dict[tuple[str, str], dict]) -> OrderLine:
    """Строка заказа. Артикул продавца лежит в attributes.offer.code, если API его отдаёт,
    иначе берём код товара из связанного product (included)."""
    a = item.get("attributes", {})
    offer = a.get("offer") or {}
    sku, name = str(offer.get("code") or ""), str(offer.get("name") or "")
    if not sku:
        rel = (item.get("relationships", {}).get("product", {}) or {}).get("data") or {}
        prod = included.get((rel.get("type", ""), rel.get("id", "")), {})
        pa = prod.get("attributes", {})
        sku = str(pa.get("code") or rel.get("id") or "")
        name = name or str(pa.get("name") or "")
    qty = int(a.get("quantity") or 0)
    price = float(a.get("basePrice") or 0)
    if not price and qty:
        price = float(a.get("totalPrice") or 0) / qty
    cat = a.get("category") or {}
    category = str(cat.get("title") or "") if isinstance(cat, dict) else str(cat)
    return OrderLine(sku=sku, name=name, quantity=qty, price=price, category=category)


class KaspiApi:
    def __init__(self, token: str, timeout: float = 30):
        self.token = token
        self.timeout = aiohttp.ClientTimeout(total=timeout)

    async def _get(self, session: aiohttp.ClientSession, path: str, params: dict | None = None) -> dict:
        headers = {
            "X-Auth-Token": self.token,
            "Accept": JSONAPI,
            "Content-Type": JSONAPI,
            "User-Agent": "kaspi-inventory-bot/1.0",
        }
        async with session.get(BASE_URL + path, params=params, headers=headers) as resp:
            if resp.status == 401:
                raise KaspiApiError("Kaspi отклонил токен API (401). Проверьте KASPI_API_TOKEN.")
            if resp.status >= 400:
                body = (await resp.text())[:300]
                raise KaspiApiError(f"Kaspi API {resp.status} на {path}: {body}")
            return await resp.json(content_type=None)

    async def _orders_in_state(self, session, state: str, since: dt.datetime, until: dt.datetime) -> list[Order]:
        orders: list[Order] = []
        page = 0
        while True:
            data = await self._get(session, "/orders", {
                "page[number]": str(page),
                "page[size]": "100",
                "filter[orders][state]": state,
                "filter[orders][creationDate][$ge]": str(_ms(since)),
                "filter[orders][creationDate][$le]": str(_ms(until)),
            })
            orders += [parse_order(x) for x in data.get("data", [])]
            pages = int((data.get("meta") or {}).get("pageCount") or 1)
            page += 1
            if page >= pages:
                return orders

    async def _entries(self, session, order: Order) -> list[OrderLine]:
        data = await self._get(session, f"/orders/{order.id}/entries", {"include": "product"})
        included = {(x.get("type", ""), x.get("id", "")): x for x in data.get("included", []) or []}
        lines = [parse_entry(x, included) for x in data.get("data", [])]
        missing = [l for l in lines if not l.sku]
        if missing:
            log.warning("Заказ %s: у %d строк нет артикула, ответ API: %s", order.code, len(missing), data)
        return lines

    async def recent_orders(self, since: dt.datetime, until: dt.datetime | None = None) -> list[Order]:
        """Заказы, созданные в окне [since, until], во всех состояниях. Без строк."""
        until = until or dt.datetime.now()
        # Kaspi ограничивает окно по дате создания (не больше 14 дней).
        since = max(since, until - dt.timedelta(days=14))
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            result: dict[str, Order] = {}
            for state in STATES:
                for o in await self._orders_in_state(session, state, since, until):
                    result[o.id] = o
            # Kaspi фильтрует по дате неточно (в ответ попадают и более ранние заказы),
            # поэтому окно дополнительно проверяем сами по времени создания.
            return sorted((o for o in result.values() if since <= o.created <= until),
                          key=lambda o: o.created)

    async def fill_lines(self, orders: list[Order]) -> None:
        async with aiohttp.ClientSession(timeout=self.timeout) as session:
            for o in orders:
                o.lines = await self._entries(session, o)
