"""Кто может пользоваться учётом в боте и с какой ролью.

Первые владельцы задаются в .env (OWNER_IDS) и всегда имеют полный доступ.
Остальных владелец добавляет через меню /dostup; список хранится на листе
«Доступ» той же таблицы, поэтому его видно и можно поправить руками.
"""
from __future__ import annotations
import asyncio
import datetime
import time
from dataclasses import dataclass

OWNER = "Владелец"
SELLER = "Продавец"
ROLES = (OWNER, SELLER)
SHEET = "Доступ"
HEADER = ["Telegram ID", "Имя", "Роль", "Добавил (ID)", "Дата"]


@dataclass
class Member:
    user_id: int
    name: str
    role: str
    row: int  # номер строки на листе (1-based), нужен для удаления


class AccessStore:
    def __init__(self, sheet_id: str, key_file: str, env_owners: frozenset[int],
                 cache_seconds: int = 30):
        self.sheet_id = sheet_id
        self.key_file = key_file
        self.env_owners = env_owners
        self.cache_seconds = cache_seconds
        self._members: dict[int, Member] = {}
        self._loaded_at = 0.0
        self._lock = asyncio.Lock()

    def _ws(self):
        import gspread
        gc = gspread.service_account(filename=self.key_file)
        return gc.open_by_key(self.sheet_id).worksheet(SHEET)

    def _load_sync(self) -> dict[int, Member]:
        rows = self._ws().get_all_values()
        members: dict[int, Member] = {}
        for n, r in enumerate(rows[1:], start=2):
            r = r + [""] * (3 - len(r))
            raw_id, name, role = r[0].strip(), r[1].strip(), r[2].strip()
            if not raw_id.lstrip("-").isdigit() or role not in ROLES:
                continue
            members[int(raw_id)] = Member(int(raw_id), name, role, n)
        return members

    async def _refresh(self, force: bool = False) -> None:
        async with self._lock:
            if not force and time.monotonic() - self._loaded_at < self.cache_seconds:
                return
            self._members = await asyncio.to_thread(self._load_sync)
            self._loaded_at = time.monotonic()

    async def role_of(self, user_id: int) -> str | None:
        if user_id in self.env_owners:
            return OWNER
        await self._refresh()
        m = self._members.get(user_id)
        return m.role if m else None

    async def members(self) -> list[Member]:
        await self._refresh(force=True)
        return sorted(self._members.values(), key=lambda m: (m.role != OWNER, m.name.lower()))

    async def add(self, user_id: int, name: str, role: str, added_by: int) -> None:
        """Добавить или сменить роль, если человек уже в списке."""
        if role not in ROLES:
            raise ValueError(role)
        today = datetime.date.today().strftime("%d.%m.%Y")
        row = [str(user_id), name, role, str(added_by), today]

        def _write():
            ws = self._ws()
            existing = self._load_sync()
            if user_id in existing:
                n = existing[user_id].row
                ws.update(range_name=f"A{n}:E{n}", values=[row], value_input_option="RAW")
            else:
                ws.append_row(row, value_input_option="RAW", table_range="A1:E1")
        await asyncio.to_thread(_write)
        await self._refresh(force=True)

    async def remove(self, user_id: int) -> bool:
        def _delete() -> bool:
            existing = self._load_sync()
            m = existing.get(user_id)
            if not m:
                return False
            self._ws().delete_rows(m.row)
            return True
        ok = await asyncio.to_thread(_delete)
        await self._refresh(force=True)
        return ok
