"""Database layer for shop_bot (SQLite through aiosqlite).

Prices are stored in cents (integers) to avoid rounding errors.
"""
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

DB_PATH = Path(__file__).with_name("shop.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    id    INTEGER PRIMARY KEY,
    title TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS products (
    id          INTEGER PRIMARY KEY,
    category_id INTEGER NOT NULL REFERENCES categories(id),
    name        TEXT    NOT NULL,
    description TEXT    NOT NULL,
    price_cents INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cart (
    user_id    INTEGER NOT NULL,
    product_id INTEGER NOT NULL REFERENCES products(id),
    qty        INTEGER NOT NULL,
    PRIMARY KEY (user_id, product_id)
);
CREATE TABLE IF NOT EXISTS orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL,
    name        TEXT    NOT NULL,
    phone       TEXT    NOT NULL,
    address     TEXT    NOT NULL,
    total_cents INTEGER NOT NULL,
    status      TEXT    NOT NULL DEFAULT 'new',  -- new | confirmed | shipped | cancelled
    created_at  TEXT    NOT NULL DEFAULT CURRENT_TIMESTAMP
);
-- Items are copied into the order, so later price changes don't affect old orders.
CREATE TABLE IF NOT EXISTS order_items (
    order_id     INTEGER NOT NULL REFERENCES orders(id),
    product_name TEXT    NOT NULL,
    price_cents  INTEGER NOT NULL,
    qty          INTEGER NOT NULL
);
"""

# Demo catalog — filled in automatically on the first start.
DEMO_CATEGORIES = [(1, "👕 Clothing"), (2, "👟 Shoes"), (3, "🎒 Accessories")]
DEMO_PRODUCTS = [
    (1, 1, "Classic T-Shirt", "100% cotton, regular fit. Colors: white, black, navy.", 1900),
    (2, 1, "Everyday Hoodie", "Warm fleece hoodie with a kangaroo pocket.", 4500),
    (3, 1, "Denim Jacket", "Timeless denim jacket, stonewashed blue.", 6900),
    (4, 2, "Running Sneakers", "Lightweight mesh sneakers with a soft sole.", 7900),
    (5, 2, "Canvas Shoes", "Casual low-top canvas shoes for every day.", 3900),
    (6, 3, "City Backpack", "20 L backpack with a padded laptop pocket.", 3500),
    (7, 3, "Baseball Cap", "Adjustable cotton cap, one size.", 1500),
    (8, 3, "Sunglasses", "Polarized lenses, UV400 protection.", 2500),
]


@asynccontextmanager
async def _connect():
    """Open the database; rows can be read by column name, e.g. row["name"]."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        yield db


async def init_db() -> None:
    """Create tables and fill the demo catalog if it is empty."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.executescript(SCHEMA)
        cur = await db.execute("SELECT COUNT(*) FROM categories")
        if (await cur.fetchone())[0] == 0:
            await db.executemany("INSERT INTO categories VALUES (?, ?)", DEMO_CATEGORIES)
            await db.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?)", DEMO_PRODUCTS)
        await db.commit()


# --- Catalog ---------------------------------------------------------------
async def categories() -> list[aiosqlite.Row]:
    async with _connect() as db:
        cur = await db.execute("SELECT * FROM categories ORDER BY id")
        return list(await cur.fetchall())


async def products_in(category_id: int) -> list[aiosqlite.Row]:
    async with _connect() as db:
        cur = await db.execute("SELECT * FROM products WHERE category_id = ? ORDER BY id", (category_id,))
        return list(await cur.fetchall())


async def product(product_id: int) -> aiosqlite.Row | None:
    async with _connect() as db:
        cur = await db.execute("SELECT * FROM products WHERE id = ?", (product_id,))
        return await cur.fetchone()


# --- Cart ------------------------------------------------------------------
async def cart_items(user_id: int) -> list[aiosqlite.Row]:
    async with _connect() as db:
        cur = await db.execute(
            "SELECT p.id, p.name, p.price_cents, c.qty FROM cart c "
            "JOIN products p ON p.id = c.product_id WHERE c.user_id = ? ORDER BY p.id",
            (user_id,),
        )
        return list(await cur.fetchall())


async def cart_change(user_id: int, product_id: int, delta: int) -> int:
    """Add delta (+1 / -1) to an item's quantity. Returns the new quantity (0 = removed)."""
    async with _connect() as db:
        cur = await db.execute(
            "SELECT qty FROM cart WHERE user_id = ? AND product_id = ?", (user_id, product_id)
        )
        row = await cur.fetchone()
        qty = (row["qty"] if row else 0) + delta
        if qty <= 0:
            await db.execute("DELETE FROM cart WHERE user_id = ? AND product_id = ?", (user_id, product_id))
            qty = 0
        else:
            await db.execute(
                "INSERT INTO cart (user_id, product_id, qty) VALUES (?, ?, ?) "
                "ON CONFLICT(user_id, product_id) DO UPDATE SET qty = excluded.qty",
                (user_id, product_id, qty),
            )
        await db.commit()
        return qty


async def cart_clear(user_id: int) -> None:
    async with _connect() as db:
        await db.execute("DELETE FROM cart WHERE user_id = ?", (user_id,))
        await db.commit()


# --- Orders ----------------------------------------------------------------
async def create_order(user_id: int, name: str, phone: str, address: str) -> int | None:
    """Turn the cart into an order (one transaction). Returns order id, or None if cart is empty."""
    async with _connect() as db:
        cur = await db.execute(
            "SELECT p.name, p.price_cents, c.qty FROM cart c "
            "JOIN products p ON p.id = c.product_id WHERE c.user_id = ?",
            (user_id,),
        )
        items = await cur.fetchall()
        if not items:
            return None
        total = sum(i["price_cents"] * i["qty"] for i in items)
        cur = await db.execute(
            "INSERT INTO orders (user_id, name, phone, address, total_cents) VALUES (?, ?, ?, ?, ?)",
            (user_id, name, phone, address, total),
        )
        order_id = cur.lastrowid
        await db.executemany(
            "INSERT INTO order_items VALUES (?, ?, ?, ?)",
            [(order_id, i["name"], i["price_cents"], i["qty"]) for i in items],
        )
        await db.execute("DELETE FROM cart WHERE user_id = ?", (user_id,))
        await db.commit()
        return order_id


async def create_order_from_items(
    user_id: int, items: list[tuple[int, int]], name: str, phone: str, address: str,
    free_shipping_from: int = 10000, shipping_fee: int = 500,
) -> int | None:
    """Create an order from (product_id, qty) pairs sent by the Mini App.
    Prices are always taken from the database, never from the client. Returns None if nothing valid."""
    async with _connect() as db:
        rows = []
        for product_id, qty in items:
            cur = await db.execute("SELECT name, price_cents FROM products WHERE id = ?", (product_id,))
            p = await cur.fetchone()
            if p is not None and 1 <= qty <= 99:
                rows.append((p["name"], p["price_cents"], qty))
        if not rows:
            return None
        subtotal = sum(price * qty for _, price, qty in rows)
        shipping_cents = 0 if subtotal >= free_shipping_from else shipping_fee
        total = subtotal + shipping_cents
        cur = await db.execute(
            "INSERT INTO orders (user_id, name, phone, address, total_cents) VALUES (?, ?, ?, ?, ?)",
            (user_id, name, phone, address, total),
        )
        order_id = cur.lastrowid
        await db.executemany(
            "INSERT INTO order_items VALUES (?, ?, ?, ?)",
            [(order_id, n, price, qty) for n, price, qty in rows],
        )
        if shipping_cents:
            await db.execute("INSERT INTO order_items VALUES (?, ?, ?, ?)", (order_id, "Delivery", shipping_cents, 1))
        await db.commit()
        return order_id


async def order(order_id: int) -> aiosqlite.Row | None:
    async with _connect() as db:
        cur = await db.execute("SELECT * FROM orders WHERE id = ?", (order_id,))
        return await cur.fetchone()


async def order_items(order_id: int) -> list[aiosqlite.Row]:
    async with _connect() as db:
        cur = await db.execute("SELECT * FROM order_items WHERE order_id = ?", (order_id,))
        return list(await cur.fetchall())


async def user_orders(user_id: int, limit: int = 10) -> list[aiosqlite.Row]:
    async with _connect() as db:
        cur = await db.execute(
            "SELECT * FROM orders WHERE user_id = ? ORDER BY id DESC LIMIT ?", (user_id, limit)
        )
        return list(await cur.fetchall())


async def set_status(order_id: int, status: str) -> None:
    async with _connect() as db:
        await db.execute("UPDATE orders SET status = ? WHERE id = ?", (status, order_id))
        await db.commit()
