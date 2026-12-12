"""Database layer for barber_bot (SQLite through aiosqlite).

All SQL lives here, so the bot logic in bot.py stays short and readable.
"""
import sqlite3
from pathlib import Path

import aiosqlite

# The database file is created next to this script on first start.
DB_PATH = Path(__file__).with_name("barber.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS bookings (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,                 -- Telegram id of the client
    service_id  INTEGER NOT NULL,
    day         TEXT    NOT NULL,                 -- YYYY-MM-DD
    time        TEXT    NOT NULL,                 -- HH:MM
    name        TEXT    NOT NULL,
    phone       TEXT    NOT NULL,
    barber      TEXT    NOT NULL DEFAULT 'Any',   -- chosen in the Mini App
    status      TEXT    NOT NULL DEFAULT 'active', -- active | cancelled
    created_at  TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- Only one ACTIVE booking per time slot: two clients can never take the same time,
-- even if they press the button at the same moment.
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_slot
    ON bookings(day, time) WHERE status = 'active';
"""


async def init_db() -> None:
    """Create tables if they do not exist yet."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        # Older databases were created without the barber column: add it once.
        cur = await db.execute("PRAGMA table_info(bookings)")
        if "barber" not in [row[1] for row in await cur.fetchall()]:
            await db.execute("ALTER TABLE bookings ADD COLUMN barber TEXT NOT NULL DEFAULT 'Any'")
        await db.commit()


async def busy_times(day: str) -> set[str]:
    """Return the set of already booked times ("HH:MM") for a day."""
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute(
            "SELECT time FROM bookings WHERE day = ? AND status = 'active'", (day,)
        )
        return {row[0] for row in await cur.fetchall()}


async def create_booking(
    user_id: int, service_id: int, day: str, time: str, name: str, phone: str, barber: str = "Any"
) -> int | None:
    """Save a booking. Returns its id, or None if the slot was taken meanwhile."""
    async with aiosqlite.connect(DB_PATH) as db:
        try:
            cur = await db.execute(
                "INSERT INTO bookings (user_id, service_id, day, time, name, phone, barber) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, service_id, day, time, name, phone, barber),
            )
            await db.commit()
            return cur.lastrowid
        except sqlite3.IntegrityError:
            return None


async def user_bookings(user_id: int, from_day: str) -> list[aiosqlite.Row]:
    """Active bookings of one client, starting from a given day."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM bookings WHERE user_id = ? AND status = 'active' AND day >= ? "
            "ORDER BY day, time",
            (user_id, from_day),
        )
        return list(await cur.fetchall())


async def cancel_booking(booking_id: int, user_id: int) -> aiosqlite.Row | None:
    """Cancel a client's own booking. Returns the booking, or None if not found."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM bookings WHERE id = ? AND user_id = ? AND status = 'active'",
            (booking_id, user_id),
        )
        row = await cur.fetchone()
        if row is None:
            return None
        await db.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking_id,))
        await db.commit()
        return row


async def schedule(from_day: str, to_day: str) -> list[aiosqlite.Row]:
    """All active bookings between two days (inclusive) — for the admin."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cur = await db.execute(
            "SELECT * FROM bookings WHERE status = 'active' AND day BETWEEN ? AND ? "
            "ORDER BY day, time",
            (from_day, to_day),
        )
        return list(await cur.fetchall())
