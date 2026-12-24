import datetime, logging, os, re
from dataclasses import dataclass

A4_WIDTH_PT = 595.275590551  # 210 mm
A4_HEIGHT_PT = 841.88976378  # 297 mm

PT_PER_MM = 72 / 25.4
THERMAL_75x120 = (75 * PT_PER_MM, 120 * PT_PER_MM)
THERMAL_100x150 = (100 * PT_PER_MM, 150 * PT_PER_MM)

ORDER_ID_REGEX = re.compile(r"(\d{8,})")

@dataclass
class Settings:
    bot_token: str
    kaspi_enable: bool = False
    kaspi_login: str | None = None
    kaspi_password: str | None = None
    monitor_url: str | None = None
    monitor_chat_id: str | None = None
    monitor_interval_seconds: int = 300
    monitor_down_interval_seconds: int = 1200
    monitor_ssl_warn_days: int = 14
    monitor_confirm_seconds: int = 300
    monitor_retry_seconds: int = 30
    inventory_sheet_id: str | None = None
    google_service_account_file: str = "service_account.json"
    owner_ids: frozenset[int] = frozenset()
    # Заказы Kaspi через Shop API (токен из кабинета продавца).
    kaspi_api_token: str | None = None
    kaspi_poll_seconds: int = 300
    kaspi_sync_from: datetime.datetime | None = None
    # Прайс-лист Kaspi на Google Диске (остатки и цены из таблицы -> Kaspi)
    kaspi_pricelist_file_id: str | None = None
    kaspi_merchant_id: str | None = None
    kaspi_company: str = ""
    kaspi_store_id: str = "PP1"
    kaspi_pricelist_seconds: int = 300

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            bot_token=os.getenv("BOT_TOKEN", ""),
            kaspi_enable=os.getenv("KASPI_ENABLE", "no").lower() in ("1","true","yes","y"),
            kaspi_login=os.getenv("KASPI_LOGIN") or None,
            kaspi_password=os.getenv("KASPI_PASSWORD") or None,
            monitor_url=os.getenv("MONITOR_URL") or None,
            monitor_chat_id=os.getenv("MONITOR_CHAT_ID") or None,
            monitor_interval_seconds=int(os.getenv("MONITOR_INTERVAL_SECONDS", "300")),
            monitor_down_interval_seconds=int(os.getenv("MONITOR_DOWN_INTERVAL_SECONDS", "1200")),
            monitor_ssl_warn_days=int(os.getenv("MONITOR_SSL_WARN_DAYS", "14")),
            monitor_confirm_seconds=int(os.getenv("MONITOR_CONFIRM_SECONDS", "300")),
            monitor_retry_seconds=int(os.getenv("MONITOR_RETRY_SECONDS", "30")),
            inventory_sheet_id=os.getenv("INVENTORY_SHEET_ID") or None,
            google_service_account_file=os.getenv("GOOGLE_SERVICE_ACCOUNT_FILE") or "service_account.json",
            owner_ids=frozenset(
                int(x) for x in os.getenv("OWNER_IDS", "").replace(" ", "").split(",") if x
            ),
            kaspi_api_token=os.getenv("KASPI_API_TOKEN", "").strip() or None,
            kaspi_poll_seconds=int(os.getenv("KASPI_POLL_SECONDS", "300")),
            kaspi_sync_from=_parse_date(os.getenv("KASPI_SYNC_FROM", "")),
            kaspi_pricelist_file_id=os.getenv("KASPI_PRICELIST_FILE_ID", "").strip() or None,
            kaspi_merchant_id=os.getenv("KASPI_MERCHANT_ID", "").strip() or None,
            kaspi_company=os.getenv("KASPI_COMPANY", "").strip(),
            kaspi_store_id=os.getenv("KASPI_STORE_ID", "").strip() or "PP1",
            kaspi_pricelist_seconds=int(os.getenv("KASPI_PRICELIST_SECONDS", "300")),
        )


def _parse_date(raw: str) -> datetime.datetime | None:
    """Дата в формате дд.мм.гггг; пустая или кривая строка — None."""
    raw = raw.strip()
    if not raw:
        return None
    try:
        return datetime.datetime.strptime(raw, "%d.%m.%Y")
    except ValueError:
        logging.getLogger(__name__).warning("KASPI_SYNC_FROM не в формате дд.мм.гггг: %r", raw)
        return None
